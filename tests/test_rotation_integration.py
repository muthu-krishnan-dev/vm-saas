#!/usr/bin/env python3
"""Controller rotation DB integration tests (disposable PostgreSQL only).

SAFE BY DEFAULT:
- Skipped unless INFRA_ROTATION_INTEGRATION_TEST=1.
- Requires INFRA_ROTATION_TEST_DATABASE_URL at a LOCALHOST disposable DB;
  refuses non-local hosts so live Neon can never be targeted.
- Creates only the disposable `infra_control` schema (lease.py hardcodes
  that name) from the real control migrations and drops it on cleanup.
No SSH, no VM contact, no live data.
"""
from __future__ import annotations

import argparse
import os
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import psycopg  # noqa: E402

import leadership as leadership_mod  # noqa: E402
import rotation as rot  # noqa: E402

ENV_VAR = "INFRA_ROTATION_TEST_DATABASE_URL"
CTL_SCHEMA = "infra_control"
CFG = rot.RotationConfig()
T0 = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)

LEASES_DDL = """
CREATE TABLE IF NOT EXISTS infra_control.execution_leases (
    scope text PRIMARY KEY, job_id uuid NOT NULL, runner_id text NOT NULL,
    lease_owner text NOT NULL, generation integer NOT NULL,
    acquired_at timestamptz NOT NULL, renewed_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL, state text NOT NULL, last_error text);
CREATE TABLE IF NOT EXISTS infra_control.execution_audit (
    id bigserial PRIMARY KEY, scope text NOT NULL, job_id uuid NOT NULL,
    generation integer NOT NULL, runner_id text NOT NULL, event text NOT NULL,
    detail jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now());
"""


def skip(msg: str) -> int:
    print(f"SKIP rotation-integration: {msg}")
    return 0


def fail(msg: str) -> int:
    print(f"FAIL rotation-integration: {msg}", file=sys.stderr)
    return 1


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print(f"PASS {msg}")


def node(node_id, **over):
    base = {"nodeId": node_id, "lifecycleState": "REGISTERED", "enabled": True,
            "schedulingEligible": True, "maintenanceMode": False,
            "controllerEligible": True, "deletedAt": None,
            "capabilities": ["ANSIBLE_RUNNER"],
            "connection": {"ansibleConnection": "ssh", "ansibleHost": "h.example",
                           "ansiblePort": 2222, "ansibleUser": "u",
                           "privateKeyRef": "secrets/ssh/automation_ed25519"},
            "metadata": {}}
    base.update(over)
    return base


def latest(health="AVAILABLE", at=None):
    return {"health_state": health, "ssh_state": "ok" if health == "AVAILABLE" else "timeout",
            "provider_state": None, "observed_at": at or T0, "metrics": {}}


def apply_migrations(conn) -> None:
    with conn.cursor() as cur:
        cur.execute("CREATE SCHEMA IF NOT EXISTS infra_control")
        cur.execute(LEASES_DDL)
    for name in ("001_recovery_jobs.sql", "002_rotation.sql"):
        sql = (ROOT / "db" / "control_migrations" / name).read_text().replace("{{schema}}", CTL_SCHEMA)
        with conn.cursor() as cur:
            cur.execute(sql)


class SimOps(rot.LeaseLeadershipOps):
    """Real lease ops for host-a; on release, the simulated candidate host-b
    immediately acquires leadership (as its own rotation/monitor process would)."""

    def __init__(self, db_url):
        super().__init__(owner="host-a", runner_id="host-a",
                         db_url_env="NEON_LEASE_DATABASE_URL", poll_interval_seconds=0.01)
        self.db_url = db_url
        self.candidate_leader = None

    def release_current(self):
        result = super().release_current()
        cand = leadership_mod.ControllerLeadership(
            owner="host-b", runner_id="host-b", db_url_env="NEON_LEASE_DATABASE_URL")
        acquired = cand.acquire()
        check(acquired.get("ok"), "simulated candidate acquired leadership after release")
        self.candidate_leader = cand
        return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep-schema", action="store_true")
    args = parser.parse_args()

    if os.environ.get("INFRA_ROTATION_INTEGRATION_TEST") != "1":
        return skip("set INFRA_ROTATION_INTEGRATION_TEST=1 to run")
    db_url = os.environ.get(ENV_VAR)
    if not db_url:
        return skip(f"missing {ENV_VAR} (disposable localhost PostgreSQL required)")
    host = urlparse(db_url).hostname or ""
    if host not in ("localhost", "127.0.0.1", "::1"):
        return fail(f"refusing non-localhost test DB host {host!r}; disposable local PostgreSQL only")

    os.environ["NEON_LEASE_DATABASE_URL"] = db_url
    conn = None
    try:
        conn = psycopg.connect(db_url, autocommit=True)
        apply_migrations(conn)

        # 1) Schedule created once and persisted across store instances (restart).
        store = rot.RotationStore(conn, CTL_SCHEMA)
        state1, created1 = store.ensure_schedule(T0, random.Random(11), CFG,
                                                 current_controller="ctrl_a")
        check(created1 and state1["next_handover_at"] is not None, "schedule created once")
        store2 = rot.RotationStore(conn, CTL_SCHEMA)
        state2, created2 = store2.ensure_schedule(T0 + timedelta(hours=5), random.Random(99),
                                                  CFG, current_controller="someone_else")
        check(not created2, "second ensure_schedule does not create a new schedule")
        check(state2["next_handover_at"] == state1["next_handover_at"],
              "persisted next_handover_at survives restart/new store")

        # 2) Successful handover: generation increments, old leader fenced.
        store2.save_state({"next_handover_at": T0 - timedelta(minutes=1),
                           "current_controller": "ctrl_a", "state": "ACTIVE"})
        nodes = [node("cand_b"), node("cand_c"), node("vm_lin")]
        ops = SimOps(db_url)
        result = rot.execute_rotation(
            store2, nodes=nodes, latest_by_id={"cand_b": latest(), "cand_c": latest()},
            now=T0, config=CFG, current_controller_id="ctrl_a",
            leadership_ops=ops, dry_run=False, rng=random.Random(5))
        check(result["ok"] and result["outcome"] == "succeeded", f"handover succeeded ({result.get('outcome')})")
        check(result["generation_after"] == result["generation_before"] + 1,
              "leadership generation incremented exactly once")
        old_hb = ops._leader.heartbeat()
        check(not old_hb.get("ok"), "old leader fenced after takeover (heartbeat refused)")
        status = leadership_mod.leadership_status(db_url_env="NEON_LEASE_DATABASE_URL")
        check(status["leader_active"] and status["holder"] == "host-b",
              "exactly one valid leader (candidate) after handover")

        # 3) Duplicate controller prevented while candidate leads.
        third = leadership_mod.ControllerLeadership(
            owner="host-c", runner_id="host-c", db_url_env="NEON_LEASE_DATABASE_URL")
        check(not third.acquire().get("ok"), "third controller cannot acquire while leader active")

        # 4) Persistence: fresh store sees new controller + history.
        store3 = rot.RotationStore(conn, CTL_SCHEMA)
        state3 = store3.load_state()
        check(state3["current_controller"] == result["candidate_id"],
              "new current controller persisted")
        history = store3.list_history(10)
        check(history and history[0]["outcome"] == "succeeded", "handover history persisted")
        check(store3.counts_by_candidate().get(result["candidate_id"]) == 1,
              "candidate handover counts persisted")

        # 5) Candidate-not-ready failure preserves the sitting leader.
        store3.save_state({"next_handover_at": T0 - timedelta(minutes=1), "state": "ACTIVE"})
        ops_b = rot.LeaseLeadershipOps(owner="host-b", runner_id="host-b",
                                       db_url_env="NEON_LEASE_DATABASE_URL",
                                       poll_interval_seconds=0.01)
        # adopt the sitting candidate session the way a same-host CLI would
        leader_b, res_b, mode_b = leadership_mod.ensure_leadership(
            owner="host-b", runner_id="host-b", db_url_env="NEON_LEASE_DATABASE_URL")
        check(leader_b is not None and mode_b == "adopted", "sitting leader adopted for failure test")
        ops_b._leader = leader_b
        fail_result = rot.execute_rotation(
            store3, nodes=nodes, latest_by_id={"cand_b": latest("SLEEPING", T0),
                                               "cand_c": latest("SLEEPING", T0)},
            now=T0, config=CFG, current_controller_id=result["candidate_id"],
            leadership_ops=ops_b, dry_run=False, rng=random.Random(6))
        check(fail_result["outcome"] == "failed_not_ready", "not-ready candidate aborts (policy NONE)")
        status = leadership_mod.leadership_status(db_url_env="NEON_LEASE_DATABASE_URL")
        check(status["leader_active"] and status["holder"] == "host-b"
              and status["generation"] == result["generation_after"],
              "leader preserved unchanged after failed handover")

        # 6) Global wake mutex: one holder only.
        m1 = rot.RotationWakeMutex(owner="host-b", db_url_env="NEON_LEASE_DATABASE_URL")
        m2 = rot.RotationWakeMutex(owner="host-c", db_url_env="NEON_LEASE_DATABASE_URL")
        check(m1.acquire().get("ok"), "first rotation wake mutex acquired")
        check(not m2.acquire().get("ok"), "second rotation wake mutex refused (one concurrent wake)")
        m1.release()

        # 7) DB unavailability: store errors propagate, leader untouched.
        broken = psycopg.connect(db_url, autocommit=True)
        broken.close()
        broken_store = rot.RotationStore(broken, CTL_SCHEMA)
        raised = False
        try:
            rot.execute_rotation(broken_store, nodes=nodes, latest_by_id={}, now=T0,
                                 config=CFG, current_controller_id="x",
                                 leadership_ops=ops_b, dry_run=False)
        except Exception:
            raised = True
        check(raised, "database unavailability surfaces as error (fail closed, no silent writes)")
        status = leadership_mod.leadership_status(db_url_env="NEON_LEASE_DATABASE_URL")
        check(status["leader_active"] and status["holder"] == "host-b",
              "leader untouched by DB-failure attempt")

        print("PASS all rotation integration checks")
        return 0
    except Exception as exc:  # noqa: BLE001 - test harness reports any failure uniformly
        return fail(f"{type(exc).__name__}: {exc}")
    finally:
        if conn is not None:
            try:
                if not args.keep_schema:
                    with conn.cursor() as cur:
                        cur.execute("DROP SCHEMA IF EXISTS infra_control CASCADE")
                    print("cleanup: dropped disposable schema infra_control")
            except Exception:
                pass
            conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
