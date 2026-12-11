#!/usr/bin/env python3
"""Phase E end-to-end DB integration tests (recovery flow).

SAFE BY DEFAULT:
- Skipped unless INFRA_RECOVERY_E2E_TEST=1.
- Uses only disposable schemas (`e2e_*_<random>`) created for this run and
  dropped on cleanup; refuses live schema names. Never touches fleet VMs,
  never SSHes, never executes jobs/Ansible.
- Claim leg runs at store level in the disposable control schema because
  scripts/lease.py hardcodes the live infra_control schema: generation
  validity is enforced by lease.acquire (CLI layer; covered by the lease
  suite), while this test verifies claim fencing fields, single-claim
  atomicity, and expired-claim recovery against disposable tables.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets as pysecrets
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import psycopg
from psycopg.rows import dict_row

import fleet_monitor as monitor
import infra_registry as registry
import recovery_jobs
import recovery_policy as policy

LIVE_SCHEMAS = {"infra_registry", "infra_monitoring", "infra_control", "infra_secrets"}


def skip(msg: str) -> int:
    print(f"SKIP recovery-e2e: {msg}")
    return 0


def fail(msg: str) -> int:
    print(f"FAIL recovery-e2e: {msg}", file=sys.stderr)
    return 1


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print(f"PASS {msg}")


def load_local_env() -> None:
    for name in ("neon-registry.env", "neon-monitoring.env", "neon-lease.env"):
        monitor.load_env_file(ROOT / "secrets" / name)


def apply_sql_file(conn, path: Path, schema: str) -> None:
    sql_text = path.read_text(encoding="utf-8").replace("{{schema}}", schema)
    with conn.cursor() as cur:
        cur.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
        cur.execute(sql_text)
    conn.commit()


def node_payload(node_id: str, **over) -> dict:
    node = {
        "nodeId": node_id,
        "displayName": node_id,
        "provider": "SSH",
        "environment": "PERSONAL",
        "enabled": True,
        "schedulingEligible": True,
        "maintenanceMode": False,
        "controllerEligible": False,
        "runtime": "DOCKER",
        "lifecycleState": "REGISTERED",
        "resources": {"cpuCores": 2, "memoryMb": 1024, "rootDiskGb": 10, "dataDiskGb": 5},
        "labels": {"role": "e2e"},
        "capabilities": ["ANSIBLE_MANAGED"],
        "connection": {
            "ansibleConnection": "ssh",
            "ansibleHost": "127.0.0.1",
            "ansiblePort": 2222,
            "ansibleUser": "e2e",
            "privateKeyRef": "secrets/ssh/automation_ed25519",
        },
        "metadata": {"source": "recovery-e2e-test"},
    }
    node.update(over)
    return node


def insert_latest(conn, schema: str, node_id: str, *, health: str, ssh_state: str,
                  category: str | None, failures: int, timeouts: int,
                  observed_at: datetime, metrics: dict) -> None:
    with conn.cursor() as cur:
        cur.execute(
            f"""
            INSERT INTO {schema}.node_health_latest
                (node_id, health_state, provider_state, ssh_state, runtime_state,
                 lifecycle_state, failure_category, failure_detail, source,
                 consecutive_failures, consecutive_timeouts, metrics, observed_at)
            VALUES (%s,%s,'running',%s,'unknown','REGISTERED',%s,%s,'e2e',%s,%s,%s::jsonb,%s)
            ON CONFLICT (node_id) DO UPDATE SET
                health_state=EXCLUDED.health_state, ssh_state=EXCLUDED.ssh_state,
                failure_category=EXCLUDED.failure_category,
                consecutive_failures=EXCLUDED.consecutive_failures,
                consecutive_timeouts=EXCLUDED.consecutive_timeouts,
                metrics=EXCLUDED.metrics, observed_at=EXCLUDED.observed_at
            """,
            (node_id, health, ssh_state, category, "synthetic e2e evidence",
             failures, timeouts, json.dumps(metrics), observed_at),
        )
    conn.commit()


def run_cli(args: list[str], env: dict) -> dict:
    proc = subprocess.run([sys.executable, "scripts/infra.py", *args], cwd=ROOT,
                          env=env, text=True, capture_output=True, timeout=120)
    if proc.returncode != 0:
        raise AssertionError(f"CLI {args[:2]} failed rc={proc.returncode}: {proc.stderr[-800:]}")
    return json.loads(proc.stdout)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep-schema", action="store_true")
    args = parser.parse_args()

    if os.environ.get("INFRA_RECOVERY_E2E_TEST") != "1":
        return skip("set INFRA_RECOVERY_E2E_TEST=1 to run")
    load_local_env()
    db_url = os.environ.get("NEON_REGISTRY_DATABASE_URL")
    if not db_url:
        return skip("missing NEON_REGISTRY_DATABASE_URL (disposable-schema E2E needs a migration-capable DB)")

    suffix = pysecrets.token_hex(4)
    reg_schema = registry.schema_name(f"e2e_reg_{suffix}")
    mon_schema = registry.schema_name(f"e2e_mon_{suffix}")
    ctl_schema = registry.schema_name(f"e2e_ctl_{suffix}")
    for s in (reg_schema, mon_schema, ctl_schema):
        if s in LIVE_SCHEMAS or not s.startswith("e2e_"):
            return fail(f"refusing unsafe test schema {s!r}")

    env = os.environ.copy()
    for var in ("NEON_REGISTRY_DATABASE_URL", "NEON_MONITORING_DATABASE_URL", "NEON_LEASE_DATABASE_URL"):
        env[var] = db_url

    conn = None
    try:
        conn = psycopg.connect(db_url, autocommit=False)
        with conn.cursor() as cur:
            cur.execute("SELECT current_database(), current_user")
            db_name, user = cur.fetchone()
            cur.execute("SELECT has_database_privilege(current_user, current_database(), 'CREATE')")
            can_create = cur.fetchone()[0]
        print(f"recovery-e2e db={db_name} user={user} schemas={reg_schema},{mon_schema},{ctl_schema}")
        if not can_create:
            return skip(f"DB role {user!r} cannot create disposable schemas")

        # Disposable schemas only.
        registry.apply_migrations(conn, reg_schema)
        apply_sql_file(conn, ROOT / "db/monitoring_migrations/001_monitoring_core.sql", mon_schema)
        apply_sql_file(conn, ROOT / "db/control_migrations/001_recovery_jobs.sql", ctl_schema)
        print("PASS disposable schema setup")

        now = datetime.now(timezone.utc)
        registry.register_node(conn, reg_schema, node_payload("e2e_eligible"))
        registry.register_node(conn, reg_schema, node_payload("e2e_alive"))
        registry.register_node(conn, reg_schema, node_payload("e2e_stale"))
        registry.register_node(conn, reg_schema, node_payload("e2e_disabled", enabled=False))
        registry.register_node(conn, reg_schema, node_payload("e2e_ineligible", schedulingEligible=False))
        conn.commit()
        print("PASS synthetic nodes registered")

        insert_latest(conn, mon_schema, "e2e_eligible", health="UNAVAILABLE", ssh_state="timeout",
                      category="timeout", failures=3, timeouts=3, observed_at=now,
                      metrics={"guest_evidence": "offline"})
        insert_latest(conn, mon_schema, "e2e_alive", health="SUSPECT", ssh_state="failed",
                      category="failed", failures=5, timeouts=0, observed_at=now,
                      metrics={"guest_evidence": "alive"})
        insert_latest(conn, mon_schema, "e2e_stale", health="UNAVAILABLE", ssh_state="timeout",
                      category="timeout", failures=5, timeouts=5,
                      observed_at=now - timedelta(seconds=3600), metrics={"guest_evidence": "offline"})
        insert_latest(conn, mon_schema, "e2e_disabled", health="UNAVAILABLE", ssh_state="timeout",
                      category="timeout", failures=5, timeouts=5, observed_at=now, metrics={})
        insert_latest(conn, mon_schema, "e2e_ineligible", health="UNAVAILABLE", ssh_state="timeout",
                      category="timeout", failures=5, timeouts=5, observed_at=now, metrics={})
        print("PASS synthetic monitoring evidence inserted")

        # Policy decisions over disposable DB state (pure, but fed by DB rows).
        store = recovery_jobs.RecoveryJobsStore(conn, ctl_schema)
        nodes = registry.list_nodes(conn, reg_schema, include_deleted=False)
        latest = monitor.MonitoringStore(conn, mon_schema).fetch_latest()
        decisions = {d["node_id"]: d for d in policy.evaluate_all(nodes, latest, policy.RecoveryPolicyConfig(), now)}
        check(decisions["e2e_eligible"]["action"] == "create", "eligible UNAVAILABLE+offline evidence -> create")
        check(decisions["e2e_alive"]["action"] == "skip", "guest_evidence=alive SSH failures -> skip (no job)")
        check(decisions["e2e_stale"]["action"] == "skip", "stale observation -> skip")
        check(decisions["e2e_disabled"]["action"] == "skip", "disabled node -> skip")
        check(decisions["e2e_ineligible"]["action"] == "skip", "ineligible node -> skip")

        # First creation via the real CLI pointed at disposable schemas.
        conn.commit()
        out = run_cli(["recovery", "evaluate", "--schema", reg_schema,
                       "--monitor-schema", mon_schema, "--control-schema", ctl_schema], env)
        check(out["created"] == 1 and out["created_jobs"][0]["node_id"] == "e2e_eligible",
              "CLI evaluate created exactly one NODE_RECOVERY job")
        job = out["created_jobs"][0]
        check(job["status"] == "PENDING" and job["job_type"] == "NODE_RECOVERY", "job persisted PENDING/NODE_RECOVERY")
        evidence = job["evidence"] if isinstance(job["evidence"], dict) else json.loads(job["evidence"])
        check(evidence.get("guest_evidence") == "offline", "job evidence carries guest_evidence=offline")
        check(evidence.get("consecutive_failures") == 3, "job evidence carries failure count")

        # Repeated evaluation: cooldown + active-job dedup -> still one job.
        out2 = run_cli(["recovery", "evaluate", "--schema", reg_schema,
                        "--monitor-schema", mon_schema, "--control-schema", ctl_schema], env)
        check(out2["created"] == 0, "repeated CLI evaluate created no duplicate")
        rows = store.list_jobs(node_id="e2e_eligible")
        check(len(rows) == 1, "exactly one job row for e2e_eligible after repeats")
        check(store.counts_by_status() == {"PENDING": 1}, "counts_by_status PENDING=1")

        # Claim with a valid lease generation (store-level fencing; see docstring).
        claimed = store.claim_next("e2e-worker-valid", 11, 900, now)
        check(claimed is not None and claimed["status"] == "CLAIMED", "valid-generation claim -> CLAIMED")
        check(claimed["claimed_by"] == "e2e-worker-valid" and claimed["lease_generation"] == 11,
              "claim records worker + lease generation")
        check(claimed["attempts"] == 1 and claimed["claim_expires_at"] is not None, "claim attempts/expiry recorded")

        # Stale/invalid claimant cannot steal a claimed job; empty queue -> None.
        stolen = store.claim_next("e2e-worker-stale", 12, 900, now)
        check(stolen is None, "second claim while CLAIMED returns None (no steal)")

        # Expired claim: expire in disposable table, next claim recovers then claims.
        with conn.cursor() as cur:
            cur.execute(f"UPDATE {ctl_schema}.recovery_jobs SET claim_expires_at = %s WHERE job_id = %s",
                        (now - timedelta(seconds=10), claimed["job_id"]))
        conn.commit()
        reclaimed = store.claim_next("e2e-worker-valid", 13, 900, now)
        check(reclaimed is not None and reclaimed["status"] == "CLAIMED", "expired claim recovered and re-claimed")
        check(reclaimed["lease_generation"] == 13 and reclaimed["attempts"] == 2,
              "re-claim records new generation, attempts=2")
        check(store.claim_next("e2e-worker-late", 14, 900, now) is None, "no PENDING left -> claim None")
        check(store.counts_by_status() == {"CLAIMED": 1}, "final state CLAIMED=1 (never executed)")

        # CLI jobs view against disposable schema sees the same transitions.
        jobs_out = run_cli(["recovery", "jobs", "--control-schema", ctl_schema, "--node", "e2e_eligible"], env)
        check(jobs_out["count"] == 1 and jobs_out["jobs"][0]["status"] == "CLAIMED",
              "CLI jobs reflects CLAIMED transition")

        print("PASS recovery E2E complete")
        return 0
    except Exception as exc:  # noqa: BLE001 - top-level integration reporting
        import traceback
        traceback.print_exc()
        return fail(str(exc))
    finally:
        if conn is not None:
            try:
                if not args.keep_schema:
                    with conn.cursor() as cur:
                        for s in (ctl_schema, mon_schema, reg_schema):
                            cur.execute(f"DROP SCHEMA IF EXISTS {s} CASCADE")
                    conn.commit()
                    print(f"PASS cleanup dropped {reg_schema},{mon_schema},{ctl_schema}")
                else:
                    print(f"KEEP schemas {reg_schema},{mon_schema},{ctl_schema}")
            except Exception as cleanup_exc:  # noqa: BLE001
                print(f"WARN cleanup failed: {cleanup_exc}", file=sys.stderr)
            finally:
                conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
