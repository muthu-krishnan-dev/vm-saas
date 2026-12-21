#!/usr/bin/env python3
"""Leader-only bridge from durable deployment_requests to the existing controller's
deployment_operations queue. Does not deploy itself: it records the requested image
update in registry and enqueues a fenced DEPLOY operation for the coordinator.
"""
from __future__ import annotations
import argparse, json, os, signal, sys, time, uuid
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import infra_registry as registry  # noqa: E402
import leadership as leadership_mod  # noqa: E402
from app_platform import PlatformError, PlatformStore, utcnow  # noqa: E402
from orchestration_store import OrchestrationStore  # noqa: E402
from orchestration_registry import ApplicationRegistry  # noqa: E402
from app_builds import BuildConfig, BuildError, build_repo_image  # noqa: E402


def load_envs():
    for name in ("neon-registry.env", "neon-monitoring.env", "neon-lease.env"):
        p = ROOT / "secrets" / name
        if not p.exists():
            continue
        for line in p.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            k, v = line.split('=', 1)
            k = k.strip().removeprefix('export ').strip()
            os.environ.setdefault(k, v.strip().strip('"').strip("'"))


def pick_node(registry_conn, app_id: str) -> str | None:
    with registry_conn.cursor() as cur:
        cur.execute(
            """SELECT p.node_id FROM infra_registry.application_placements p
               JOIN infra_registry.infrastructure_nodes n ON n.node_id=p.node_id
               WHERE p.app_id=%s AND n.enabled=true AND n.deleted_at IS NULL
               ORDER BY CASE WHEN p.actual_state='RUNNING' THEN 0 ELSE 1 END, p.replica_index LIMIT 1""",
            (str(app_id),),
        )
        row = cur.fetchone()
    return str(row[0]) if row else None


OP_STATUS_TO_REQUEST = {
    "PENDING": "DEPLOYING",
    "CLAIMED": "DEPLOYING",
    "RUNNING": "DEPLOYING",
    "SUCCEEDED": "SUCCESS",
    "FAILED": "FAILED",
    "CANCELLED": "CANCELLED",
    "ROLLED_BACK": "ROLLED_BACK",
}


def sync_request_statuses(control_conn, worker_id: str, generation: int) -> dict:
    platform = PlatformStore(control_conn)
    ops = OrchestrationStore(control_conn)
    with control_conn.cursor() as cur:
        cur.execute(
            f"""SELECT request_id, payload FROM {platform.cs}.deployment_requests
                WHERE status IN ('BUILDING','DEPLOYING','STARTING','HEALTH_CHECKING','CLAIMED')
                ORDER BY updated_at ASC LIMIT 50"""
        )
        rows = [dict(zip([d[0] for d in cur.description], r)) for r in cur.fetchall()]
    out = {"checked": len(rows), "updated": 0}
    for row in rows:
        payload = row.get("payload") or {}
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except Exception:
                payload = {}
        op_id = payload.get("operationId")
        if not op_id:
            continue
        op = ops.get_operation(str(op_id))
        if not op:
            continue
        mapped = OP_STATUS_TO_REQUEST.get(str(op.get("status") or "").upper())
        if not mapped:
            continue
        try:
            platform.update_deployment_request_status(
                str(row["request_id"]), mapped,
                leader_generation=generation,
                error=(op.get("result") or {}).get("error") if mapped == "FAILED" else None,
            )
            out["updated"] += 1
        except PlatformError:
            pass
    return out


def process_once(control_conn, registry_conn, worker_id: str, generation: int) -> dict:
    platform = PlatformStore(control_conn)
    ops = OrchestrationStore(control_conn)
    reg = ApplicationRegistry(registry_conn)
    sync = sync_request_statuses(control_conn, worker_id, generation)
    with control_conn.cursor() as cur:
        cur.execute(
            f"""SELECT request_id, app_id, environment_name, source_type, source_ref, commit_sha, image_ref, payload
                FROM {platform.cs}.deployment_requests WHERE status='PENDING'
                ORDER BY created_at ASC LIMIT 20 FOR UPDATE SKIP LOCKED"""
        )
        requests = [dict(zip([d[0] for d in cur.description], r)) for r in cur.fetchall()]
    out = {"considered": len(requests), "created": 0, "failed": 0, "skipped": 0, "synced": sync.get("updated", 0)}
    for req in requests:
        rid = str(req["request_id"])
        app_id = str(req["app_id"])
        image_ref = req.get("image_ref")
        payload = req.get("payload") or {}
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except Exception:
                payload = {}
        if not image_ref:
            image_ref = payload.get("image") or payload.get("imageRef")
        try:
            platform.update_deployment_request_status(rid, "CLAIMED", expected_status="PENDING", leader_generation=generation, claimed_by=worker_id)
            app = reg.get(app_id)
            if not app:
                platform.update_deployment_request_status(rid, "FAILED", expected_status="CLAIMED", leader_generation=generation, error="application not found")
                out["failed"] += 1
                continue
            source_type = str(req.get("source_type") or "")
            if not image_ref and source_type in {"github_push", "git", "manual_git"} and os.environ.get("APP_BUILD_ENABLED", "") in {"1","true","TRUE","yes","YES"}:
                source = platform.get_preferred_git_source(app_id)
                repo_url = (source or {}).get("repo_url")
                if repo_url:
                    try:
                        cfg = BuildConfig(
                            work_root=Path(os.environ.get("APP_BUILD_WORK_ROOT", str(ROOT / "state" / "app-builds"))),
                            push=os.environ.get("APP_BUILD_PUSH", "") in {"1","true","TRUE","yes","YES"},
                            registry=os.environ.get("APP_BUILD_REGISTRY", ""),
                        )
                        build = build_repo_image(
                            repo_url=repo_url,
                            ref=req.get("source_ref") or (source or {}).get("branch"),
                            commit_sha=req.get("commit_sha"),
                            app_name=str(app.get("name") or "app"),
                            request_id=rid,
                            config=cfg,
                        )
                        image_ref = build["image"]
                        payload = dict(payload)
                        payload["build"] = build
                        with control_conn.cursor() as cur:
                            cur.execute(f"UPDATE {platform.cs}.deployment_requests SET image_ref=%s, commit_sha=COALESCE(%s, commit_sha), payload = payload || %s::jsonb, updated_at=now() WHERE request_id=%s",
                                        (image_ref, build.get("commitSha"), json.dumps({"build": build, "image": image_ref, "imageRef": image_ref}), rid))
                    except BuildError as exc:
                        platform.update_deployment_request_status(rid, "FAILED", expected_status="CLAIMED", leader_generation=generation, error=f"build failed: {exc}")
                        out["failed"] += 1
                        continue
            if not image_ref:
                # Manual redeploys may intentionally reuse the currently configured image.
                if source_type == "manual":
                    image_ref = app.get("image")
            if not image_ref:
                platform.update_deployment_request_status(
                    rid, "FAILED", expected_status="CLAIMED", leader_generation=generation,
                    error="no image reference resolved (provide imageRef or enable APP_BUILD_ENABLED with configured git source)")
                out["failed"] += 1
                continue
            if app.get("image") != image_ref:
                reg.update(app_id, {"image": image_ref})
            node_id = pick_node(registry_conn, app_id)
            if not node_id:
                platform.update_deployment_request_status(rid, "FAILED", expected_status="CLAIMED", leader_generation=generation, error="no eligible placement available")
                out["failed"] += 1
                continue
            idem = f"platform-request:{rid}"
            operation_id = str(uuid.uuid4())
            decision = {
                "operationId": operation_id,
                "appId": app_id,
                "replicaIndex": 0,
                "nodeId": node_id,
                "operationType": "DEPLOY",
                "priority": 100,
                "idempotencyKey": idem,
                "configHash": app.get("configHash") or str(image_ref),
                "payload": {"requestId": rid, "source": "deployment_request", "image": image_ref},
                "requestedBy": "deployment-processor",
            }
            op, existing = ops.create_operation_if_absent(decision)
            if op is None and existing is None:
                platform.update_deployment_request_status(rid, "FAILED", expected_status="CLAIMED", leader_generation=generation, error="failed to create deployment operation")
                out["failed"] += 1
                continue
            platform.update_deployment_request_status(rid, "BUILDING", expected_status="CLAIMED", leader_generation=generation)
            with control_conn.cursor() as cur:
                cur.execute(f"UPDATE {platform.cs}.deployment_requests SET payload = payload || %s::jsonb, updated_at=now() WHERE request_id=%s",
                            (json.dumps({"operationId": str(op.get("operationId") or operation_id), "nodeId": node_id}), str(rid)))
            out["created"] += 1
        except PlatformError as exc:
            out["skipped"] += 1
            print(f"deployment-processor: request {rid} skipped: {exc}", file=sys.stderr)
        except Exception as exc:
            out["failed"] += 1
            print(f"deployment-processor: request {rid} failed: {exc}", file=sys.stderr)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--poll-seconds", type=int, default=5)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--control-db-url-env", default=leadership_mod.DEFAULT_DB_URL_ENV)
    args = ap.parse_args(argv)
    load_envs()
    hostname = os.uname().nodename
    worker_id = f"deployment-processor-{hostname}"
    stop = False
    def _h(s, f):
        nonlocal stop
        stop = True
    signal.signal(signal.SIGTERM, _h)
    signal.signal(signal.SIGINT, _h)
    print(f"deployment-processor: start host={hostname}", flush=True)
    while not stop:
        status = leadership_mod.leadership_status(db_url_env=args.control_db_url_env)
        holder = status.get("holder") if status.get("leader_active") else None
        generation = int(status.get("generation") or 0)
        if holder == hostname and generation > 0:
            with registry.connect(url=os.environ.get(args.control_db_url_env, "")) as cc, registry.connect() as rc:
                out = process_once(cc, rc, worker_id, generation)
            if out["considered"] or out["created"] or out["failed"]:
                print(json.dumps(out), flush=True)
        if args.once:
            break
        time.sleep(args.poll_seconds)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
