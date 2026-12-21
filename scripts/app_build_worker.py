#!/usr/bin/env python3
"""Durable git build worker for deployment requests.

Leader-gated: claims PENDING build_jobs rows, runs git clone + docker build via
app_builds.build_repo_image, updates job and deployment request status. Opt-in via
APP_BUILD_ENABLED; no registry push unless APP_BUILD_PUSH=1 + APP_BUILD_REGISTRY.
Never runs a second leader election; uses leadership_status() only.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import leadership as leadership_mod  # noqa: E402
from app_builds import BuildConfig, BuildError, build_repo_image  # noqa: E402
from app_platform import PlatformStore, PlatformError  # noqa: E402
from orchestration_store import OrchestrationStore  # noqa: E402

TRUTHY = {"1", "true", "TRUE", "yes", "YES"}


def load_envs() -> None:
    for name in ("neon-registry.env", "neon-monitoring.env", "neon-lease.env"):
        path = ROOT / "secrets" / name
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip().removeprefix("export ").strip()
            os.environ.setdefault(key, value.strip().strip('"').strip("'"))


def claim_job(control_conn, worker_id: str, generation: int, claim_ttl_seconds: int = 900):
    platform = PlatformStore(control_conn)
    with control_conn.cursor() as cur:
        cur.execute(
            f"""UPDATE {platform.cs}.build_jobs SET status='CLAIMED', claimed_by=%s,
                 claim_expires_at=now() + (%s::text::interval), updated_at=now(), leader_generation=%s
                 WHERE job_id = (
                     SELECT job_id FROM {platform.cs}.build_jobs
                     WHERE status='PENDING' ORDER BY created_at ASC LIMIT 1 FOR UPDATE SKIP LOCKED
                 )
                 RETURNING job_id, request_id, app_id, environment_name, source_id, repo_url, ref,
                           commit_sha, image_ref, status, attempts, claimed_by, claim_expires_at,
                           leader_generation, payload, result, error, log_ref,
                           created_at, updated_at, started_at, finished_at""",
            (worker_id, f"{claim_ttl_seconds} seconds", generation),
        )
        row = cur.fetchone()
    if not row:
        return None
    columns = [d[0] for d in cur.description]
    control_conn.commit()
    return dict(zip(columns, row))


def finish_job(control_conn, job_id, status, image_ref=None, result=None, error=None):
    platform = PlatformStore(control_conn)
    with control_conn.cursor() as cur:
        cur.execute(
            f"""UPDATE {platform.cs}.build_jobs SET status=%s, image_ref=COALESCE(%s, image_ref),
                 result=%s::jsonb, error=%s, updated_at=now(), finished_at=now()
                 WHERE job_id=%s
                 RETURNING job_id, request_id, app_id, environment_name, source_id, repo_url, ref,
                           commit_sha, image_ref, status, attempts, claimed_by, claim_expires_at,
                           leader_generation, payload, result, error, log_ref,
                           created_at, updated_at, started_at, finished_at""",
            (status, image_ref, json.dumps(result or {}), error, str(job_id)),
        )
        row = cur.fetchone()
    control_conn.commit()
    if not row:
        return None
    columns = [d[0] for d in cur.description]
    return dict(zip(columns, row))


def update_deployment_request_from_build(control_conn, request_id, image_ref, commit_sha, build_info):
    platform = PlatformStore(control_conn)
    with control_conn.cursor() as cur:
        cur.execute(
            f"""UPDATE {platform.cs}.deployment_requests
                 SET image_ref=%s, commit_sha=COALESCE(%s, commit_sha),
                     payload = payload || %s::jsonb, updated_at=now()
                 WHERE request_id=%s""",
            (image_ref, commit_sha, json.dumps({"build": build_info, "image": image_ref, "imageRef": image_ref}), str(request_id)),
        )
    control_conn.commit()


def process_once(control_conn, registry_conn, worker_id: str, generation: int) -> dict:
    out = {"considered": 0, "claimed": 0, "built": 0, "failed": 0, "skipped": 0}
    job = claim_job(control_conn, worker_id, generation)
    if not job:
        return out
    out["considered"] += 1
    out["claimed"] += 1
    job_id = job["job_id"]
    request_id = str(job["request_id"])
    app_id = str(job["app_id"])
    repo_url = job["repo_url"]
    ref = job.get("ref")
    commit_sha = job.get("commit_sha")
    payload = job.get("payload") or {}
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except Exception:
            payload = {}
    try:
        platform = PlatformStore(control_conn)
        platform.update_deployment_request_status(request_id, "BUILDING", expected_status="CLAIMED", leader_generation=generation, claimed_by=worker_id)
        finish_job(control_conn, job_id, "BUILDING")
        cfg = BuildConfig(
            work_root=Path(os.environ.get("APP_BUILD_WORK_ROOT", str(ROOT / "state" / "app-builds"))),
            push=os.environ.get("APP_BUILD_PUSH", "") in TRUTHY,
            registry=os.environ.get("APP_BUILD_REGISTRY", ""),
        )
        build = build_repo_image(
            repo_url=repo_url,
            ref=ref,
            commit_sha=commit_sha,
            app_name=str((payload.get("app") or {}).get("name") or app_id),
            request_id=request_id,
            config=cfg,
        )
        image_ref = build["image"]
        with __import__("psycopg").connect(os.environ.get("NEON_REGISTRY_DATABASE_URL", "")) as rc:
            from orchestration_registry import ApplicationRegistry  # noqa: E402
            reg = ApplicationRegistry(rc)
            if reg.get(app_id) and reg.get(app_id).get("image") != image_ref:
                reg.update(app_id, {"image": image_ref})
        update_deployment_request_from_build(control_conn, request_id, image_ref, build.get("commitSha"), build)
        platform.update_deployment_request_status(request_id, "BUILT", expected_status="BUILDING", leader_generation=generation, claimed_by=worker_id)
        finish_job(control_conn, job_id, "BUILT", image_ref=image_ref, result={"image": image_ref, "commitSha": build.get("commitSha"), "pushed": build.get("pushed")})
        out["built"] += 1
    except BuildError as exc:
        platform.update_deployment_request_status(request_id, "FAILED", expected_status="CLAIMED", leader_generation=generation, error=f"build failed: {exc}")
        finish_job(control_conn, job_id, "FAILED", error=str(exc))
        out["failed"] += 1
    except PlatformError as exc:
        out["skipped"] += 1
        print(f"build-worker: request {request_id} skipped: {exc}", file=sys.stderr)
    except Exception as exc:
        try:
            finish_job(control_conn, job_id, "FAILED", error=str(exc))
        except Exception:
            pass
        out["failed"] += 1
        print(f"build-worker: request {request_id} failed: {exc}", file=sys.stderr)
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--poll-seconds", type=int, default=5)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--control-db-url-env", default=leadership_mod.DEFAULT_DB_URL_ENV)
    parser.add_argument("--registry-db-url-env", default="NEON_REGISTRY_DATABASE_URL")
    args = parser.parse_args(argv)
    load_envs()
    hostname = os.uname().nodename
    worker_id = f"build-worker-{hostname}"
    stop = False

    def _h(s, f):
        nonlocal stop
        stop = True
    signal.signal(signal.SIGTERM, _h)
    signal.signal(signal.SIGINT, _h)

    print(f"build-worker: start host={hostname} poll={args.poll_seconds}s", flush=True)
    while not stop:
        status = leadership_mod.leadership_status(db_url_env=args.control_db_url_env)
        holder = status.get("holder") if status.get("leader_active") else None
        generation = int(status.get("generation") or 0)
        if holder == hostname and generation > 0 and os.environ.get("APP_BUILD_ENABLED", "") in TRUTHY:
            try:
                import psycopg  # noqa: E402
                with psycopg.connect(os.environ.get(args.control_db_url_env, "")) as cc, psycopg.connect(os.environ.get(args.registry_db_url_env, "")) as rc:
                    out = process_once(cc, rc, worker_id, generation)
            except Exception as exc:
                print(f"build-worker: cycle error: {exc}", file=sys.stderr, flush=True)
                out = {"considered": 0, "claimed": 0, "built": 0, "failed": 0, "skipped": 0}
            if out["considered"] or out["claimed"] or out["built"] or out["failed"]:
                print(json.dumps(out), flush=True)
        if args.once:
            break
        time.sleep(max(1, args.poll_seconds))
    print("build-worker: stop", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
