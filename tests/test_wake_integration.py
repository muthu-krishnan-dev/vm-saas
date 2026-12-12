#!/usr/bin/env python3
"""Auto-pause wake flow DB integration tests (disposable PostgreSQL only).

SAFE BY DEFAULT:
- Skipped unless INFRA_WAKE_INTEGRATION_TEST=1.
- Requires INFRA_WAKE_TEST_DATABASE_URL pointing at a LOCALHOST disposable
  PostgreSQL. Refuses non-local hosts so live Neon can never be targeted.
- Creates only disposable schemas (`infra_monitoring`, `infra_control` —
  the latter because scripts/lease.py hardcodes that schema name; safe
  only on a throwaway local DB) and drops them on cleanup.
No SSH, no VM contact, no Ansible, no real recovery actions.
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import psycopg  # noqa: E402

import fleet_monitor as monitor  # noqa: E402

ENV_VAR = "INFRA_WAKE_TEST_DATABASE_URL"
MON_SCHEMA = "infra_monitoring"
CTL_SCHEMA = "infra_control"
CFG = monitor.MonitorConfig()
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
    print(f"SKIP wake-integration: {msg}")
    return 0


def fail(msg: str) -> int:
    print(f"FAIL wake-integration: {msg}", file=sys.stderr)
    return 1


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print(f"PASS {msg}")


def node(node_id):
    return {
        "nodeId": node_id, "lifecycleState": "REGISTERED", "enabled": True,
        "schedulingEligible": True, "maintenanceMode": False, "deletedAt": None,
        "connection": {"ansibleConnection": "ssh", "ansibleHost": "h.example",
                       "ansiblePort": 22, "ansibleUser": "u"},
        "metadata": {"availability": {"idle_pause_possible": True}},
    }


class ScriptedProber:
    def __init__(self, category="timeout"):
        self.category = category
        self.calls = 0

    def probe(self):
        self.calls += 1
        return monitor.ProbeResult(self.category, "fake")

    def collect_os_text(self):
        return "0.42 0.30 0.20 1/100 1234\nMem: 8192 2048 6144\n/dev/sda1 20G 5G 15G 25% /\n"

    def collect_runtime(self):
        return "ok", "docker server responding", "29.8.2"


def apply_sql(conn, path: Path, schema: str) -> None:
    sql_text = path.read_text(encoding="utf-8").replace("{{schema}}", schema)
    with conn.cursor() as cur:
        cur.execute(sql_text)


def cycle(store, conn, node_id, prober, at_seconds, guard=None, **kw):
    prev_map = store.fetch_latest([node_id])
    row = monitor.evaluate_node(
        node(node_id), prober, provider_state=None, prev=prev_map.get(node_id),
        config=CFG, source="wake-itest", now=T0 + timedelta(seconds=at_seconds),
        wake_guard=guard, **kw)
    store.persist_batch([row], prev_map, CFG)
    conn.commit()
    return row


def latest(store, node_id):
    return store.fetch_latest([node_id]).get(node_id)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep-schema", action="store_true")
    args = parser.parse_args()

    if os.environ.get("INFRA_WAKE_INTEGRATION_TEST") != "1":
        return skip("set INFRA_WAKE_INTEGRATION_TEST=1 to run")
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
        print(f"wake-integration db={db_name} user={user} (disposable)")

        with conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {MON_SCHEMA} CASCADE")
            cur.execute(f"DROP SCHEMA IF EXISTS {CTL_SCHEMA} CASCADE")
            cur.execute(f"CREATE SCHEMA {MON_SCHEMA}")
            cur.execute(f"CREATE SCHEMA {CTL_SCHEMA}")
            cur.execute(LEASES_DDL)
        apply_sql(conn, ROOT / "db/monitoring_migrations/001_monitoring_core.sql", MON_SCHEMA)
        apply_sql(conn, ROOT / "db/monitoring_migrations/002_wake_states.sql", MON_SCHEMA)
        print("PASS disposable schema setup (migrations 001+002)")

        store = monitor.MonitoringStore(conn, MON_SCHEMA)
        guard_a = monitor.WakeLeaseGuard(owner="worker-a", db_url_env=ENV_VAR)
        prober = ScriptedProber("timeout")

        # 1. Paused -> wake -> available, persisted end to end.
        r1 = cycle(store, conn, "wake_vm", prober, 0, guard_a)
        check(r1["health_state"] == "SUSPECT", "cycle1 timeout -> SUSPECT")
        r2 = cycle(store, conn, "wake_vm", prober, 120, guard_a)
        check(r2["health_state"] == "SUSPECT", "cycle2 timeout -> SUSPECT")
        r3 = cycle(store, conn, "wake_vm", prober, 240, guard_a)
        check(r3["health_state"] == "AUTO_PAUSED" and r3["metrics"]["wake_attempts"] == 1,
              "cycle3 threshold -> AUTO_PAUSED attempt 1")
        r4 = cycle(store, conn, "wake_vm", prober, 285, guard_a)
        check(r4["health_state"] == "WAKE_PENDING" and r4["metrics"]["wake_attempts"] == 2,
              "cycle4 timeout -> WAKE_PENDING attempt 2")
        prober.category = "ok"
        r5 = cycle(store, conn, "wake_vm", prober, 330, guard_a, do_os=True, do_runtime=True)
        check(r5["health_state"] == "AVAILABLE" and r5["metrics"]["wake_outcome"] == "resumed"
              and r5["metrics"]["resume_duration_seconds"] == 90
              and r5["runtime_state"] == "ok",
              "cycle5 SSH ok -> AVAILABLE resumed in 90s (no failure state)")
        with conn.cursor() as cur:
            cur.execute(f"SELECT health_state FROM {MON_SCHEMA}.health_observations "
                        "WHERE node_id = 'wake_vm' ORDER BY observation_id")
            states = [row[0] for row in cur.fetchall()]
        check(states == ["SUSPECT", "AUTO_PAUSED", "WAKE_PENDING", "AVAILABLE"],
              f"persisted observation sequence {states}")
        with conn.cursor() as cur:
            cur.execute(f"SELECT state FROM {CTL_SCHEMA}.execution_leases WHERE scope = 'wake:wake_vm'")
            lease_state = cur.fetchone()[0]
        check(lease_state == "released", "wake lease released after successful resume")

        # 2. Concurrent wake prevention: worker-b blocked while worker-a holds the lease.
        prober.category = "timeout"
        for i, at in enumerate((400, 520, 640)):
            cycle(store, conn, "busy_vm", prober, at, guard_a)
        # busy_vm: SUSPECT, SUSPECT, AUTO_PAUSED (episode open, lease held by a)
        guard_b = monitor.WakeLeaseGuard(owner="worker-b", db_url_env=ENV_VAR)
        prober_b = ScriptedProber("timeout")
        prev_map = store.fetch_latest(["busy_vm"])
        blocked = monitor.evaluate_node(
            node("busy_vm"), prober_b, provider_state=None, prev=prev_map.get("busy_vm"),
            config=CFG, source="wake-itest", now=T0 + timedelta(seconds=685),
            wake_guard=guard_b)
        check(prober_b.calls == 0 and blocked["health_state"] == "AUTO_PAUSED"
              and blocked["metrics"]["wake_outcome"] == "blocked_concurrent",
              "worker-b wake probe blocked while worker-a holds wake lease (no SSH attempt)")
        check(guard_a.release("busy_vm"), "worker-a releases busy_vm wake lease")
        prev_map = store.fetch_latest(["busy_vm"])
        proceeded = monitor.evaluate_node(
            node("busy_vm"), prober_b, provider_state=None, prev=prev_map.get("busy_vm"),
            config=CFG, source="wake-itest", now=T0 + timedelta(seconds=685),
            wake_guard=guard_b)
        check(prober_b.calls == 1 and proceeded["health_state"] == "WAKE_PENDING",
              "worker-b wake probe proceeds after worker-a release")

        # 3. Provider-stopped never enters the retry loop (and persists: ssh CHECK widened).
        prober.category = "timeout"
        for i, at in enumerate((800, 920, 1040)):
            cycle(store, conn, "stopped_vm", prober, at, guard_a)
        prober.category = "provider_stopped"
        r_stop = cycle(store, conn, "stopped_vm", prober, 1085, guard_a)
        check(r_stop["health_state"] == "UNAVAILABLE" and r_stop["ssh_state"] == "provider_stopped"
              and r_stop["metrics"]["wake_outcome"] == "provider_stopped",
              "provider-stopped mid-episode -> UNAVAILABLE, episode aborted")
        with conn.cursor() as cur:
            cur.execute(f"SELECT state FROM {CTL_SCHEMA}.execution_leases WHERE scope = 'wake:stopped_vm'")
            check(cur.fetchone()[0] == "released", "wake lease released on provider-stopped (no retry loop)")
        prober.category = "timeout"
        r_next = cycle(store, conn, "stopped_vm", prober, 1130, guard_a)
        check(r_next["consecutive_timeouts"] == 1 and "wake_attempts" not in r_next["metrics"],
              "attempt counters reset after provider-stopped episode")

        # 4. Fencing: expired wake lease taken over at generation+1 fences the old holder.
        check(guard_a.acquire("fenced_vm", 300), "worker-a acquires wake lease for fenced_vm")
        with conn.cursor() as cur:
            cur.execute(f"UPDATE {CTL_SCHEMA}.execution_leases "
                        "SET expires_at = now() - interval '1 second' WHERE scope = 'wake:fenced_vm'")
        check(guard_b.acquire("fenced_vm", 300), "worker-b takes over expired wake lease")
        with conn.cursor() as cur:
            cur.execute(f"SELECT generation FROM {CTL_SCHEMA}.execution_leases WHERE scope = 'wake:fenced_vm'")
            check(cur.fetchone()[0] == 2, "wake lease generation incremented to 2 on takeover")
        check(not guard_a.acquire("fenced_vm", 300), "stale worker-a fenced out of wake lease")

        print("PASS all wake integration checks")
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
                        cur.execute(f"DROP SCHEMA IF EXISTS {MON_SCHEMA} CASCADE")
                        cur.execute(f"DROP SCHEMA IF EXISTS {CTL_SCHEMA} CASCADE")
                    print(f"cleanup: dropped disposable schemas {MON_SCHEMA}, {CTL_SCHEMA}")
            finally:
                conn.close()


if __name__ == "__main__":
    sys.exit(main())
