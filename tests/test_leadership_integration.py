#!/usr/bin/env python3
"""Controller leadership DB integration tests (disposable PostgreSQL only).

SAFE BY DEFAULT:
- Skipped unless INFRA_LEADERSHIP_INTEGRATION_TEST=1.
- Requires INFRA_LEADERSHIP_TEST_DATABASE_URL pointing at a LOCALHOST
  disposable PostgreSQL (e.g. docker postgres:16-alpine on 127.0.0.1).
  Refuses non-local hosts so live Neon can never be targeted.
- scripts/lease.py hardcodes schema `infra_control`; that is safe here
  only because the target is a throwaway local database. The schema is
  dropped on cleanup (unless --keep-schema).
No SSH, no VM contact, no Ansible.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import psycopg

import leadership
import recovery_jobs

ENV_VAR = "INFRA_LEADERSHIP_TEST_DATABASE_URL"
SCHEMA = "infra_control"  # hardcoded by scripts/lease.py; disposable DB only

LEASES_DDL = """
CREATE TABLE IF NOT EXISTS infra_control.execution_leases (
    scope text PRIMARY KEY,
    job_id uuid NOT NULL,
    runner_id text NOT NULL,
    lease_owner text NOT NULL,
    generation integer NOT NULL,
    acquired_at timestamptz NOT NULL,
    renewed_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    state text NOT NULL,
    last_error text
);
CREATE TABLE IF NOT EXISTS infra_control.execution_audit (
    id bigserial PRIMARY KEY,
    scope text NOT NULL,
    job_id uuid NOT NULL,
    generation integer NOT NULL,
    runner_id text NOT NULL,
    event text NOT NULL,
    detail jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);
"""


def skip(msg: str) -> int:
    print(f"SKIP leadership-integration: {msg}")
    return 0


def fail(msg: str) -> int:
    print(f"FAIL leadership-integration: {msg}", file=sys.stderr)
    return 1


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print(f"PASS {msg}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep-schema", action="store_true")
    args = parser.parse_args()

    if os.environ.get("INFRA_LEADERSHIP_INTEGRATION_TEST") != "1":
        return skip("set INFRA_LEADERSHIP_INTEGRATION_TEST=1 to run")
    db_url = os.environ.get(ENV_VAR)
    if not db_url:
        return skip(f"missing {ENV_VAR} (disposable localhost PostgreSQL required)")
    host = urlparse(db_url).hostname or ""
    if host not in ("localhost", "127.0.0.1", "::1"):
        return fail(f"refusing non-localhost test DB host {host!r}; disposable local PostgreSQL only")

    conn = None
    try:
        conn = psycopg.connect(db_url, autocommit=True)
        with conn.cursor() as cur:
            cur.execute("SELECT current_database(), current_user")
            db_name, user = cur.fetchone()
        print(f"leadership-integration db={db_name} user={user} (disposable)")

        with conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
            cur.execute(f"CREATE SCHEMA {SCHEMA}")
            cur.execute(LEASES_DDL)
            sql_text = (ROOT / "db/control_migrations/001_recovery_jobs.sql") \
                .read_text(encoding="utf-8").replace("{{schema}}", SCHEMA)
            cur.execute(sql_text)
        print("PASS disposable schema setup")

        kw = {"db_url_env": ENV_VAR, "ttl_seconds": 60}
        a = leadership.ControllerLeadership(owner="runner-a", **kw)
        b = leadership.ControllerLeadership(owner="runner-b", **kw)

        # 1. Single leader: A acquires generation 1; B refused while active.
        res = a.acquire()
        check(res.get("ok") and a.generation == 1, "runner-a acquires leadership generation 1")
        res_b = b.acquire()
        check(not res_b.get("ok") and res_b.get("reason") == "lease_held",
              "runner-b refused while runner-a lease active")
        st = leadership.leadership_status(db_url_env=ENV_VAR)
        check(st["leader_active"] and st["holder"] == "runner-a" and st["generation"] == 1,
              "status reports runner-a generation 1")

        # 2. Heartbeat renews under same generation.
        check(a.heartbeat().get("ok") and a.generation == 1,
              "runner-a heartbeat renews generation 1")

        # 3. Claim a job under generation 1 (short claim TTL), then expire
        #    A's leadership lease. NOTE on layering: the store fence matches
        #    (claimed_by, generation) on the job row, so expiry alone does
        #    not change it — the heartbeat gate above is what stops a zombie
        #    leader. The store fence bites after claim-expiry recovery and
        #    reclaim under the new generation (step 5).
        store = recovery_jobs.RecoveryJobsStore(conn, SCHEMA)
        created, _ = store.create_job_if_absent({
            "node_id": "leadership-e2e-node", "job_type": "NODE_RECOVERY",
            "priority": 100, "reason": "UNAVAILABLE evidence (disposable)",
            "evidence": {"health_state": "UNAVAILABLE"}})
        check(created is not None, "disposable recovery job created")
        job_id = created["job_id"]
        now = datetime.now(timezone.utc)
        claimed = store.claim_next("runner-a", a.fencing_generation, 60, now)
        check(claimed is not None and claimed["status"] == "CLAIMED"
              and int(claimed["lease_generation"]) == 1,
              "runner-a claims job under leadership generation 1")

        with conn.cursor() as cur:
            cur.execute(f"UPDATE {SCHEMA}.execution_leases "
                        "SET expires_at = now() - interval '1 second' WHERE scope = 'controller'")
        hb = a.heartbeat()
        check(not hb.get("ok") and hb.get("reason") == "lease_lost" and not a.is_leader,
              "expired runner-a heartbeat fails closed (lease_lost)")

        # 4. Takeover: B acquires generation 2.
        res_b2 = b.acquire()
        check(res_b2.get("ok") and b.generation == 2,
              "runner-b acquires leadership generation 2 after expiry")
        check(not a.heartbeat().get("ok"),
              "ex-leader runner-a remains fenced out after takeover")

        # 5. After the gen-1 claim expires, B's claim recovers and reclaims
        #    the job under generation 2; stale generation 1 is fenced out.
        later = now + timedelta(seconds=120)
        reclaimed = store.claim_next("runner-b", b.fencing_generation, 300, later)
        check(reclaimed is not None and str(reclaimed["job_id"]) == str(job_id)
              and reclaimed["status"] == "CLAIMED"
              and int(reclaimed["lease_generation"]) == 2,
              "runner-b recovers expired claim and reclaims job at generation 2")
        check(not store.mark_running(job_id, "runner-a", 1, later),
              "stale generation 1 cannot mark reclaimed job RUNNING (fenced)")

        # 6. ensure_leadership: B adopts own session (generation unchanged),
        #    a third identity is refused.
        adopted, ares, mode = leadership.ensure_leadership(
            owner="runner-b", ttl_seconds=60, db_url_env=ENV_VAR)
        check(mode == "adopted" and ares.get("ok") and adopted.generation == 2
              and adopted.job_id == b.job_id,
              "ensure_leadership adopts runner-b session at generation 2")
        refused, rres, rmode = leadership.ensure_leadership(
            owner="runner-c", ttl_seconds=60, db_url_env=ENV_VAR)
        check(rmode == "held_by_other" and refused is None
              and rres.get("reason") == "leadership_held",
              "ensure_leadership refuses third identity while runner-b leads")

        # 7. New leader can move the job under generation 2.
        check(store.mark_running(job_id, "runner-b", 2, now),
              "runner-b (generation 2) marks job RUNNING")
        check(store.finish_job(job_id, "runner-b", 2, now, "SUCCEEDED",
                               result={"simulated": True}),
              "runner-b finishes job SUCCEEDED under generation 2")

        # 8. Release + reacquire bumps generation again.
        check(b.release().get("ok"), "runner-b releases leadership")
        st = leadership.leadership_status(db_url_env=ENV_VAR)
        check(not st["leader_active"], "status shows no active leader after release")
        a2 = leadership.ControllerLeadership(owner="runner-a", **kw)
        check(a2.acquire().get("ok") and a2.generation == 3,
              "runner-a reacquires at generation 3")
        a2.release()

        print("PASS all leadership integration checks")
        return 0
    except AssertionError as exc:
        return fail(str(exc))
    except Exception as exc:  # noqa: BLE001
        return fail(f"{type(exc).__name__}: {exc}")
    finally:
        if conn is not None:
            try:
                if not args.keep_schema:
                    with conn.cursor() as cur:
                        cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
                    print(f"cleanup: dropped disposable schema {SCHEMA}")
            finally:
                conn.close()


if __name__ == "__main__":
    sys.exit(main())
