#!/usr/bin/env python3
"""Phase H executor integration tests against a disposable PostgreSQL schema.

SAFE BY DEFAULT:
- Skipped unless INFRA_RECOVERY_E2E_TEST=1.
- Only a random disposable control schema is created/dropped; live schemas
  are refused. No VMs, no SSH, no Ansible, no live Neon writes: point
  NEON_REGISTRY_DATABASE_URL at a disposable database (e.g. local docker
  PostgreSQL) — preset env wins over secrets files (setdefault loading).
"""
from __future__ import annotations

import argparse
import json
import os
import secrets as pysecrets
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import psycopg

import fleet_monitor as monitor
import infra_registry as registry
import recovery_executor
import recovery_jobs

LIVE_SCHEMAS = {"infra_registry", "infra_monitoring", "infra_control", "infra_secrets"}


def skip(msg: str) -> int:
    print(f"SKIP executor-e2e: {msg}")
    return 0


def fail(msg: str) -> int:
    print(f"FAIL executor-e2e: {msg}", file=sys.stderr)
    return 1


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print(f"PASS {msg}")


def evidence(now: datetime, **over) -> dict:
    ev = {"health_state": "UNAVAILABLE", "ssh_state": "timeout", "runtime_state": "unknown",
          "failure_category": "timeout", "failure_detail": "synthetic",
          "consecutive_failures": 3, "consecutive_timeouts": 3,
          "guest_evidence": "offline", "provider_state": "running",
          "observed_at": now.isoformat()}
    ev.update(over)
    return ev


def make_job(store, node_id: str, ev: dict) -> dict:
    created, existing = store.create_job_if_absent(
        {"node_id": node_id, "job_type": "NODE_RECOVERY", "priority": 100,
         "reason": f"e2e {node_id}", "evidence": ev})
    assert created, f"job creation failed for {node_id} (existing={existing})"
    return created


def ok_verifier(job, action_result, now):
    return {"verified": True, "health_state": "AVAILABLE"}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep-schema", action="store_true")
    args = parser.parse_args()

    if os.environ.get("INFRA_RECOVERY_E2E_TEST") != "1":
        return skip("set INFRA_RECOVERY_E2E_TEST=1 to run")
    for name in ("neon-registry.env", "neon-monitoring.env", "neon-lease.env"):
        monitor.load_env_file(ROOT / "secrets" / name)
    db_url = os.environ.get("NEON_REGISTRY_DATABASE_URL")
    if not db_url:
        return skip("missing NEON_REGISTRY_DATABASE_URL")

    ctl_schema = registry.schema_name(f"e2e_hctl_{pysecrets.token_hex(4)}")
    if ctl_schema in LIVE_SCHEMAS or not ctl_schema.startswith("e2e_"):
        return fail(f"refusing unsafe schema {ctl_schema!r}")

    conn = None
    try:
        conn = psycopg.connect(db_url, autocommit=False)
        with conn.cursor() as cur:
            cur.execute("SELECT current_database(), current_user")
            db_name, user = cur.fetchone()
            cur.execute("SELECT has_database_privilege(current_user, current_database(), 'CREATE')")
            can_create = cur.fetchone()[0]
        print(f"executor-e2e db={db_name} user={user} schema={ctl_schema}")
        if not can_create:
            return skip(f"DB role {user!r} cannot create disposable schemas")

        sql_text = (ROOT / "db/control_migrations/001_recovery_jobs.sql") \
            .read_text(encoding="utf-8").replace("{{schema}}", ctl_schema)
        with conn.cursor() as cur:
            cur.execute(f"CREATE SCHEMA IF NOT EXISTS {ctl_schema}")
            cur.execute(sql_text)
        conn.commit()
        print("PASS disposable control schema setup")

        store = recovery_jobs.RecoveryJobsStore(conn, ctl_schema)
        now = datetime.now(timezone.utc)

        # 1. NOOP success with verification.
        job = make_job(store, "e2e_h_ok", evidence(now))
        ex = recovery_executor.RecoveryExecutor(store, verifier=ok_verifier)
        out = ex.execute_next("w1", 11, 900, now)
        check(out["outcome"] == "succeeded" and out["job_id"] == job["job_id"], "NOOP+verified -> succeeded")
        row = store.list_jobs(node_id="e2e_h_ok")[0]
        check(row["status"] == "SUCCEEDED" and row["attempts"] == 1, "SUCCEEDED persisted attempts=1")
        result = row["result"] if isinstance(row["result"], dict) else json.loads(row["result"])
        check(result["action"] == "NOOP" and result["verification"]["verified"], "result JSON persisted")
        check(row["started_at"] is not None and row["finished_at"] is not None, "timestamps persisted")
        check(row["last_error"] is None, "no error on success")

        # 2. Fencing: wrong generation cannot execute or move the job.
        calls = []
        job = make_job(store, "e2e_h_fence", evidence(now))
        ex = recovery_executor.RecoveryExecutor(
            store, actions={"NOOP": lambda j: calls.append(1) or {}}, verifier=ok_verifier)
        claimed = store.claim_next("w1", 21, 900, now)
        check(claimed["job_id"] == job["job_id"], "fence job claimed gen21")
        out = ex.execute_claimed(claimed, "w1", 99, now)
        check(out["outcome"] == "fencing_lost" and calls == [], "wrong generation -> fencing_lost, no action")
        row = store.list_jobs(node_id="e2e_h_fence")[0]
        check(row["status"] == "CLAIMED" and row["lease_generation"] == 21, "job still CLAIMED gen21")
        out = ex.execute_claimed(claimed, "w1", 21, now)
        check(out["outcome"] == "succeeded" and calls == [1], "correct generation executes once")

        # 3. Action failure: bounded retries then manual intervention.
        def boom(j):
            raise RuntimeError("simulated failure")
        job = make_job(store, "e2e_h_retry", evidence(now))
        ex = recovery_executor.RecoveryExecutor(store, actions={"NOOP": boom},
                                                verifier=ok_verifier, max_attempts=3)
        check(ex.execute_next("w1", 31, 900, now)["outcome"] == "retry_pending", "failure 1 -> retry PENDING")
        check(ex.execute_next("w1", 32, 900, now)["outcome"] == "retry_pending", "failure 2 -> retry PENDING")
        out = ex.execute_next("w1", 33, 900, now)
        check(out["outcome"] == "manual_intervention", "failure 3 -> manual intervention")
        row = store.list_jobs(node_id="e2e_h_retry")[0]
        check(row["status"] == "FAILED" and row["attempts"] == 3, "FAILED persisted attempts=3")
        result = row["result"] if isinstance(row["result"], dict) else json.loads(row["result"])
        check(result.get("manual_intervention") is True, "manual_intervention flag persisted")
        check("MANUAL_INTERVENTION_REQUIRED" in (row["last_error"] or ""), "manual error persisted")

        # 4. Action requiring manual intervention: terminal immediately.
        job = make_job(store, "e2e_h_manual", evidence(now))
        ex = recovery_executor.RecoveryExecutor(
            store, actions={"NOOP": lambda j: {"requires_manual_intervention": True,
                                               "detail": "dashboard start required"}},
            verifier=ok_verifier)
        out = ex.execute_next("w1", 41, 900, now)
        check(out["outcome"] == "manual_intervention" and out["status"] == "FAILED",
              "requires_manual -> FAILED terminal (no retry)")

        # 5. Verification failure retries; second attempt verifies.
        calls = {"n": 0}

        def flaky_verifier(j, a, n):
            calls["n"] += 1
            return {"verified": calls["n"] >= 2, "health_state": "UNAVAILABLE" if calls["n"] == 1 else "AVAILABLE"}
        job = make_job(store, "e2e_h_verify", evidence(now))
        ex = recovery_executor.RecoveryExecutor(store, verifier=flaky_verifier)
        check(ex.execute_next("w1", 51, 900, now)["outcome"] == "retry_pending", "unverified -> retry PENDING")
        check(ex.execute_next("w1", 52, 900, now)["outcome"] == "succeeded", "verified on retry -> SUCCEEDED")
        row = store.list_jobs(node_id="e2e_h_verify")[0]
        check(row["attempts"] == 2 and row["status"] == "SUCCEEDED", "verify-retry attempts=2 SUCCEEDED")

        # 6. Stale evidence revalidation: FAILED without action.
        job = make_job(store, "e2e_h_stale", evidence(now - timedelta(seconds=3600)))
        calls2 = []
        ex = recovery_executor.RecoveryExecutor(
            store, actions={"NOOP": lambda j: calls2.append(1) or {}}, verifier=ok_verifier)
        out = ex.execute_next("w1", 61, 900, now)
        check(out["outcome"] == "revalidation_failed" and calls2 == [], "stale evidence -> revalidation FAILED, no action")

        counts = store.counts_by_status()
        check(counts.get("SUCCEEDED") == 3 and counts.get("FAILED") == 3 and counts.get("PENDING", 0) == 0,
              f"final counts SUCCEEDED=3 FAILED=3 (got {counts})")
        print("PASS executor E2E complete")
        return 0
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        return fail(str(exc))
    finally:
        if conn is not None:
            try:
                if not args.keep_schema:
                    with conn.cursor() as cur:
                        cur.execute(f"DROP SCHEMA IF EXISTS {ctl_schema} CASCADE")
                    conn.commit()
                    print(f"PASS cleanup dropped {ctl_schema}")
                else:
                    print(f"KEEP schema {ctl_schema}")
            except Exception as cleanup_exc:  # noqa: BLE001
                print(f"WARN cleanup failed: {cleanup_exc}", file=sys.stderr)
            finally:
                conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
