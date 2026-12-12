#!/usr/bin/env python3
"""Phase E recovery policy + job queue tests. Fakes only: no DB, no SSH."""
import copy
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import recovery_jobs
import recovery_policy as policy

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
CFG = policy.RecoveryPolicyConfig()


def node(node_id="n1", lifecycle="AVAILABLE", enabled=True, sched=True, maint=False, deleted=None):
    return {"nodeId": node_id, "lifecycleState": lifecycle, "enabled": enabled,
            "schedulingEligible": sched, "maintenanceMode": maint, "deletedAt": deleted}


def latest(health="UNAVAILABLE", failures=5, category="timeout", age_s=60, **kw):
    row = {"health_state": health, "ssh_state": "timeout", "runtime_state": "unknown",
           "failure_category": category, "failure_detail": "t", "consecutive_failures": failures,
           "consecutive_timeouts": failures, "observed_at": NOW - timedelta(seconds=age_s),
           "source": "scheduler"}
    row.update(kw)
    return row


class PolicyTests(unittest.TestCase):
    def decide(self, n=None, lat=None):
        return policy.evaluate_node(n or node(), lat if lat is not None else latest(), CFG, NOW)

    def test_trustworthy_unavailable_creates(self):
        d = self.decide()
        self.assertEqual(d["action"], "create")
        self.assertEqual(d["evidence"]["consecutive_failures"], 5)
        self.assertEqual(d["evidence"]["health_state"], "UNAVAILABLE")

    def test_wake_episode_states_never_create_jobs(self):
        # Auto-pause wake flow healths are explicitly not failures: even with
        # repeated failures they must skip (successful resume creates nothing).
        for health in ("AUTO_PAUSED", "WAKE_PENDING", "RESUMING"):
            with self.subTest(health=health):
                d = self.decide(lat=latest(health=health, failures=9, timeouts=9))
                self.assertEqual(d["action"], "skip")
                self.assertIn("not UNAVAILABLE", d["reason"])

    def test_insufficient_repeats_skip(self):
        d = self.decide(lat=latest(failures=2))
        self.assertEqual((d["action"], "consecutive" in d["reason"]), ("skip", True))

    def test_sleeping_and_probable_sleep_never_recovered(self):
        self.assertEqual(self.decide(lat=latest(health="SLEEPING"))["action"], "skip")
        d = self.decide(lat=latest(health="UNAVAILABLE", category="timeout_probable_sleep"))
        self.assertEqual(d["action"], "skip")
        self.assertIn("sleeping", d["reason"])

    def test_stale_and_unknown_ignored(self):
        self.assertEqual(self.decide(lat=latest(age_s=3600))["action"], "skip")
        self.assertEqual(self.decide(lat=latest(health="UNKNOWN"))["action"], "skip")
        self.assertEqual(self.decide(lat=latest(health="SUSPECT"))["action"], "skip")
        self.assertEqual(policy.evaluate_node(node(), None, CFG, NOW)["action"], "skip")

    def test_maintenance_disabled_deregistered_excluded(self):
        for n in [node(lifecycle="MAINTENANCE"), node(lifecycle="DRAINING"),
                  node(lifecycle="DISABLED"), node(lifecycle="DEREGISTERED"),
                  node(enabled=False), node(maint=True), node(sched=False),
                  node(deleted="2026-01-01"), node(lifecycle="SLEEPING")]:
            self.assertEqual(self.decide(n=n)["action"], "skip", n)

    def test_policy_does_not_mutate_inputs(self):
        n, lat = node(), latest()
        n0, l0 = copy.deepcopy(n), copy.deepcopy(lat)
        policy.evaluate_node(n, lat, CFG, NOW)
        self.assertEqual((n, lat), (n0, l0))

    def test_evaluate_all(self):
        nodes = [node("a"), node("b", lifecycle="DISABLED")]
        out = policy.evaluate_all(nodes, {"a": latest()}, CFG, NOW)
        self.assertEqual([d["action"] for d in out], ["create", "skip"])

    def test_ssh_only_failure_guest_alive_never_creates(self):
        # SSH blocked/sshd stopped with guest alive classifies SUSPECT with
        # many consecutive failures: policy must still skip (no job).
        lat = latest(health="SUSPECT", failures=9, category="failed",
                     metrics={"guest_evidence": "alive"})
        d = self.decide(lat=lat)
        self.assertEqual(d["action"], "skip")
        self.assertIn("not UNAVAILABLE", d["reason"])

    def test_genuine_unavailable_propagates_evidence(self):
        lat = latest(health="UNAVAILABLE", failures=3, category="timeout",
                     provider_state="running", metrics={"guest_evidence": "offline"})
        d = self.decide(lat=lat)
        self.assertEqual(d["action"], "create")
        self.assertEqual(d["evidence"]["guest_evidence"], "offline")
        self.assertEqual(d["evidence"]["provider_state"], "running")


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        text = str(sql)
        self.conn.queries.append((" ".join(text.split()), params))
        self.rowcount = 1
        if "INSERT INTO" in text and "recovery_jobs" in text:
            self.conn.next_row = ({"job_id": 7, "node_id": "n1", "status": "PENDING"}
                                  if self.conn.insert_ok else None)
        elif "FOR UPDATE SKIP LOCKED" in text:
            self.conn.next_row = {"job_id": 9} if self.conn.has_pending else None
        elif "UPDATE" in text and "RETURNING" in text:
            self.conn.next_row = {"job_id": 9, "status": "CLAIMED", "attempts": 2}
        elif "WHERE node_id = %s AND job_type = %s" in text:
            self.conn.next_row = {"job_id": 3, "status": "CLAIMED"}

    def fetchone(self):
        return self.conn.next_row


class FakeTransaction:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeConn:
    def __init__(self, insert_ok=True, has_pending=True):
        self.queries = []
        self.next_row = None
        self.insert_ok = insert_ok
        self.has_pending = has_pending
        self.rowcount = 0

    def cursor(self, **kw):
        return FakeCursor(self)

    def transaction(self):
        return FakeTransaction()


class StoreTests(unittest.TestCase):
    def decision(self):
        return {"node_id": "n1", "job_type": "NODE_RECOVERY", "priority": 100,
                "reason": "test", "evidence": {"health_state": "UNAVAILABLE"}}

    def test_create_job_inserts_with_conflict_guard(self):
        conn = FakeConn(insert_ok=True)
        store = recovery_jobs.RecoveryJobsStore(conn)
        created, existing = store.create_job_if_absent(self.decision())
        self.assertEqual(created["job_id"], 7)
        self.assertIsNone(existing)
        sql = conn.queries[0][0]
        self.assertIn("ON CONFLICT (node_id, job_type)", sql)
        self.assertIn("DO NOTHING", sql)

    def test_duplicate_active_job_returns_existing(self):
        conn = FakeConn(insert_ok=False)
        conn.next_row = {"job_id": 3, "status": "CLAIMED"}
        store = recovery_jobs.RecoveryJobsStore(conn)
        created, existing = store.create_job_if_absent(self.decision())
        self.assertIsNone(created)
        self.assertEqual(existing["job_id"], 3)

    def test_claim_uses_skip_locked_and_recovers_expired_first(self):
        conn = FakeConn(has_pending=True)
        store = recovery_jobs.RecoveryJobsStore(conn)
        job = store.claim_next("worker-a", 42, 900, NOW)
        self.assertEqual(job["status"], "CLAIMED")
        joined = " ".join(q for q, _ in conn.queries)
        self.assertLess(joined.index("claim expired"), joined.index("FOR UPDATE SKIP LOCKED"))
        self.assertIn("FOR UPDATE SKIP LOCKED", joined)
        self.assertIn("ORDER BY priority ASC, created_at ASC", joined)
        claim_params = [p for q, p in conn.queries if "attempts = attempts + 1" in q][0]
        self.assertEqual(claim_params[0], "worker-a")
        self.assertEqual(claim_params[2], 42)  # lease generation recorded

    def test_claim_none_when_no_pending(self):
        conn = FakeConn(has_pending=False)
        store = recovery_jobs.RecoveryJobsStore(conn)
        self.assertIsNone(store.claim_next("worker-a", 1, 900, NOW))

    def test_expired_recovery_only_touches_claimed_running(self):
        conn = FakeConn()
        store = recovery_jobs.RecoveryJobsStore(conn)
        store.recover_expired_claims(NOW)
        sql = conn.queries[0][0]
        self.assertIn("status IN ('CLAIMED','RUNNING')", sql)
        self.assertIn("claim_expires_at < ", sql)
        self.assertIn("status = 'PENDING'", sql)


if __name__ == "__main__":
    unittest.main()
