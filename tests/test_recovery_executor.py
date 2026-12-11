#!/usr/bin/env python3
"""Phase H executor unit tests. In-memory fenced fake store: no DB/SSH."""
import copy
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import recovery_executor as executor_mod

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


def evidence(**over):
    ev = {"health_state": "UNAVAILABLE", "ssh_state": "timeout", "runtime_state": "unknown",
          "failure_category": "timeout", "failure_detail": "t",
          "consecutive_failures": 3, "consecutive_timeouts": 3,
          "guest_evidence": "offline", "provider_state": "running",
          "observed_at": NOW.isoformat()}
    ev.update(over)
    return ev


def job(job_id=1, node_id="n1", ev=None, **over):
    row = {"job_id": job_id, "node_id": node_id, "job_type": "NODE_RECOVERY",
           "status": "PENDING", "priority": 100, "reason": "test", "evidence": ev or evidence(),
           "attempts": 0, "claimed_by": None, "claim_expires_at": None,
           "lease_generation": None, "last_error": None, "result": None,
           "created_at": NOW, "updated_at": NOW, "started_at": None, "finished_at": None}
    row.update(over)
    return row


class FakeStore:
    """Mirrors RecoveryJobsStore fencing semantics in memory."""

    def __init__(self, jobs):
        self.jobs = {j["job_id"]: copy.deepcopy(j) for j in jobs}

    def _fenced(self, job_id, worker, generation, statuses):
        j = self.jobs.get(job_id)
        if not j or j["status"] not in statuses:
            return None
        if j.get("claimed_by") != worker or j.get("lease_generation") != generation:
            return None
        return j

    def claim_next(self, worker_id, lease_generation, ttl_seconds, now):
        for j in self.jobs.values():
            if j["status"] in ("CLAIMED", "RUNNING") and j.get("claim_expires_at") and j["claim_expires_at"] < now:
                j.update(status="PENDING", claimed_by=None, claim_expires_at=None, lease_generation=None)
        pending = sorted((j for j in self.jobs.values() if j["status"] == "PENDING"),
                         key=lambda j: j["job_id"])
        if not pending:
            return None
        j = pending[0]
        j.update(status="CLAIMED", claimed_by=worker_id, lease_generation=lease_generation,
                 claim_expires_at=now + timedelta(seconds=ttl_seconds), attempts=j["attempts"] + 1)
        return copy.deepcopy(j)

    def mark_running(self, job_id, worker_id, lease_generation, now):
        j = self._fenced(job_id, worker_id, lease_generation, ("CLAIMED",))
        if not j:
            return False
        j.update(status="RUNNING", started_at=now, updated_at=now)
        return True

    def finish_job(self, job_id, worker_id, lease_generation, now, status, result=None, error=None):
        j = self._fenced(job_id, worker_id, lease_generation, ("RUNNING",))
        if not j:
            return False
        j.update(status=status, finished_at=now, updated_at=now, result=result or {}, last_error=error)
        return True

    def retry_job(self, job_id, worker_id, lease_generation, now, error):
        j = self._fenced(job_id, worker_id, lease_generation, ("CLAIMED", "RUNNING"))
        if not j:
            return False
        j.update(status="PENDING", claimed_by=None, claim_expires_at=None,
                 lease_generation=None, last_error=error, updated_at=now)
        return True


def ok_verifier(job, action_result, now):
    return {"verified": True, "health_state": "AVAILABLE"}


class ExecutorTests(unittest.TestCase):
    def claim(self, store, gen=11, worker="w1"):
        claimed = store.claim_next(worker, gen, 900, NOW)
        self.assertIsNotNone(claimed)
        return claimed

    def test_noop_success_succeeded(self):
        store = FakeStore([job()])
        ex = executor_mod.RecoveryExecutor(store, verifier=ok_verifier)
        claimed = self.claim(store)
        out = ex.execute_claimed(claimed, "w1", 11, NOW)
        self.assertEqual(out["outcome"], "succeeded")
        row = store.jobs[1]
        self.assertEqual(row["status"], "SUCCEEDED")
        self.assertEqual(row["result"]["action"], "NOOP")
        self.assertTrue(row["result"]["verification"]["verified"])
        self.assertIsNotNone(row["started_at"])
        self.assertIsNotNone(row["finished_at"])
        self.assertIsNone(row["last_error"])

    def test_fencing_wrong_generation_no_action(self):
        calls = []
        store = FakeStore([job()])
        ex = executor_mod.RecoveryExecutor(
            store, actions={"NOOP": lambda j: calls.append(1) or {}}, verifier=ok_verifier)
        claimed = self.claim(store, gen=11)
        out = ex.execute_claimed(claimed, "w1", 99, NOW)
        self.assertEqual(out["outcome"], "fencing_lost")
        self.assertEqual(calls, [])
        self.assertEqual(store.jobs[1]["status"], "CLAIMED")

    def test_unclaimed_job_rejected(self):
        store = FakeStore([job()])
        ex = executor_mod.RecoveryExecutor(store, verifier=ok_verifier)
        out = ex.execute_claimed(store.jobs[1], "w1", 11, NOW)
        self.assertEqual(out["outcome"], "fencing_lost")

    def test_stale_evidence_revalidation_failed_no_action(self):
        calls = []
        stale = evidence(observed_at=(NOW - timedelta(seconds=3600)).isoformat())
        store = FakeStore([job(ev=stale)])
        ex = executor_mod.RecoveryExecutor(
            store, actions={"NOOP": lambda j: calls.append(1) or {}}, verifier=ok_verifier)
        out = ex.execute_next("w1", 11, 900, NOW)
        self.assertEqual(out["outcome"], "revalidation_failed")
        self.assertEqual(calls, [])
        self.assertEqual(store.jobs[1]["status"], "FAILED")
        self.assertIn("REVALIDATION_FAILED", store.jobs[1]["last_error"])

    def test_guest_alive_evidence_revalidation_failed(self):
        store = FakeStore([job(ev=evidence(guest_evidence="alive", provider_state="running"))])
        ex = executor_mod.RecoveryExecutor(store, verifier=ok_verifier)
        out = ex.execute_next("w1", 11, 900, NOW)
        self.assertEqual(out["outcome"], "revalidation_failed")
        self.assertIn("guest-alive", store.jobs[1]["last_error"])

    def test_unknown_action_manual_intervention(self):
        store = FakeStore([job(ev=evidence(recovery_action="REBOOT"))])
        ex = executor_mod.RecoveryExecutor(store, verifier=ok_verifier)
        out = ex.execute_next("w1", 11, 900, NOW)
        self.assertEqual(out["outcome"], "manual_intervention")
        row = store.jobs[1]
        self.assertEqual(row["status"], "FAILED")
        self.assertTrue(row["result"]["manual_intervention"])
        self.assertIn("MANUAL_INTERVENTION_REQUIRED", row["last_error"])

    def test_action_requires_manual_intervention_no_retry(self):
        def manual(j):
            return {"requires_manual_intervention": True, "detail": "provider dashboard start required"}
        store = FakeStore([job()])
        ex = executor_mod.RecoveryExecutor(store, actions={"NOOP": manual}, verifier=ok_verifier)
        out = ex.execute_next("w1", 11, 900, NOW)
        self.assertEqual(out["outcome"], "manual_intervention")
        self.assertEqual(store.jobs[1]["status"], "FAILED")  # terminal despite attempts left
        self.assertEqual(store.jobs[1]["attempts"], 1)

    def test_action_failure_bounded_retries_then_manual(self):
        def boom(j):
            raise RuntimeError("simulated action failure")
        store = FakeStore([job()])
        ex = executor_mod.RecoveryExecutor(store, actions={"NOOP": boom},
                                           verifier=ok_verifier, max_attempts=3)
        out1 = ex.execute_next("w1", 11, 900, NOW)
        self.assertEqual(out1["outcome"], "retry_pending")
        self.assertEqual(store.jobs[1]["status"], "PENDING")
        self.assertIn("simulated action failure", store.jobs[1]["last_error"])
        out2 = ex.execute_next("w1", 12, 900, NOW)
        self.assertEqual(out2["outcome"], "retry_pending")
        out3 = ex.execute_next("w1", 13, 900, NOW)
        self.assertEqual(out3["outcome"], "manual_intervention")
        row = store.jobs[1]
        self.assertEqual((row["status"], row["attempts"]), ("FAILED", 3))
        self.assertTrue(row["result"]["manual_intervention"])

    def test_verification_failure_retries(self):
        def unverified(j, a, now):
            return {"verified": False, "health_state": "UNAVAILABLE", "detail": "still down"}
        store = FakeStore([job()])
        ex = executor_mod.RecoveryExecutor(store, verifier=unverified)
        out = ex.execute_next("w1", 11, 900, NOW)
        self.assertEqual(out["outcome"], "retry_pending")
        self.assertEqual(store.jobs[1]["status"], "PENDING")

    def test_no_verifier_never_succeeds(self):
        store = FakeStore([job()])
        ex = executor_mod.RecoveryExecutor(store)  # verifier=None
        out = ex.execute_next("w1", 11, 900, NOW)
        self.assertEqual(out["outcome"], "retry_pending")
        self.assertEqual(store.jobs[1]["status"], "PENDING")

    def test_execute_next_empty_queue(self):
        ex = executor_mod.RecoveryExecutor(FakeStore([]), verifier=ok_verifier)
        self.assertIsNone(ex.execute_next("w1", 11, 900, NOW))

    def test_store_mark_running_fencing(self):
        store = FakeStore([job()])
        claimed = self.claim(store, gen=5)
        self.assertFalse(store.mark_running(1, "w1", 6, NOW))
        self.assertTrue(store.mark_running(1, "w1", 5, NOW))
        self.assertFalse(store.mark_running(1, "w1", 5, NOW))  # already RUNNING


if __name__ == "__main__":
    unittest.main()
