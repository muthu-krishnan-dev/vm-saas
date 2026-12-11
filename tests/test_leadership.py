#!/usr/bin/env python3
"""Controller leadership tests. Fake lease backend only: mirrors the SQL
semantics of scripts/lease.py (one row per scope, monotonic generation,
fenced renew). No DB, no network."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import leadership


class FakeLease:
    """In-memory stand-in for lease.py over a single shared 'table'."""

    def __init__(self):
        self.rows = {}  # scope -> row dict

    def _expired(self, row):
        return row["state"] == "active" and row.get("_expired", False)

    def acquire(self, scope, job_id, runner_id, owner, ttl, db_url_env=None):
        row = self.rows.get(scope)
        if row and row["state"] == "active" and not self._expired(row):
            return {"ok": False, "reason": "lease_held"}
        generation = (row["generation"] + 1) if row else 1
        self.rows[scope] = {
            "scope": scope, "job_id": job_id, "runner_id": runner_id,
            "owner": owner, "generation": generation, "state": "active",
            "expires_at": "2099-01-01T00:00:00Z", "_expired": False,
        }
        return {"ok": True, "scope": scope, "job_id": job_id, "owner": owner,
                "runner_id": runner_id, "generation": generation,
                "expires_at": "2099-01-01T00:00:00Z"}

    def renew(self, scope, job_id, owner, generation, ttl, db_url_env=None):
        row = self.rows.get(scope)
        if (not row or row["state"] != "active" or self._expired(row)
                or row["job_id"] != job_id or row["owner"] != owner
                or row["generation"] != int(generation)):
            return {"ok": False, "reason": "lease_lost"}
        return {"ok": True, "scope": scope, "job_id": job_id, "owner": owner,
                "generation": int(generation),
                "expires_at": "2099-01-01T00:00:00Z"}

    def release(self, scope, job_id, owner, generation, db_url_env=None):
        row = self.rows.get(scope)
        if (not row or row["state"] != "active" or row["job_id"] != job_id
                or row["owner"] != owner or row["generation"] != int(generation)):
            return {"ok": False, "reason": "lease_lost"}
        row["state"] = "released"
        return {"ok": True, "scope": scope, "job_id": job_id, "owner": owner,
                "generation": int(generation), "state": "released"}

    def status(self, scope, db_url_env=None):
        row = self.rows.get(scope)
        if not row:
            return {"ok": True, "found": False, "scope": scope}
        effective = "expired" if self._expired(row) else row["state"]
        return {"ok": True, "found": True, "scope": scope,
                "job_id": row["job_id"], "runner_id": row["runner_id"],
                "owner": row["owner"], "generation": row["generation"],
                "expires_at": row["expires_at"], "state": row["state"],
                "effective_state": effective}

    # test helper: simulate TTL expiry of the current holder
    def expire(self, scope=leadership.SCOPE):
        self.rows[scope]["_expired"] = True


def make(owner="runner-a", fake=None, **kw):
    return leadership.ControllerLeadership(
        owner=owner, lease_client=fake or FakeLease(), **kw)


class AcquireHeartbeatTests(unittest.TestCase):
    def test_acquire_sets_generation_and_leader(self):
        fake = FakeLease()
        leader = make(fake=fake)
        result = leader.acquire()
        self.assertTrue(result["ok"])
        self.assertEqual(leader.generation, 1)
        self.assertTrue(leader.is_leader)
        self.assertEqual(leader.fencing_generation, 1)

    def test_second_contender_refused_while_lease_active(self):
        fake = FakeLease()
        self.assertTrue(make(fake=fake).acquire()["ok"])
        rival = make(owner="runner-b", fake=fake)
        result = rival.acquire()
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "lease_held")
        self.assertFalse(rival.is_leader)
        self.assertIsNone(rival.fencing_generation)

    def test_heartbeat_renews_same_generation(self):
        fake = FakeLease()
        leader = make(fake=fake)
        leader.acquire()
        result = leader.heartbeat()
        self.assertTrue(result["ok"])
        self.assertEqual(leader.generation, 1)
        self.assertTrue(leader.is_leader)

    def test_heartbeat_without_leading_returns_not_leader(self):
        leader = make()
        result = leader.heartbeat()
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "not_leader")


class FencingTests(unittest.TestCase):
    def test_expired_leader_loses_heartbeat_and_takeover_bumps_generation(self):
        fake = FakeLease()
        old = make(fake=fake)
        old.acquire()
        fake.expire()
        result = old.heartbeat()
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "lease_lost")
        self.assertFalse(old.is_leader)

        new = make(owner="runner-b", fake=fake)
        self.assertTrue(new.acquire()["ok"])
        self.assertEqual(new.generation, 2)
        self.assertNotEqual(old.generation, new.generation)

    def test_fenced_out_ex_leader_cannot_renew_or_release(self):
        fake = FakeLease()
        old = make(fake=fake)
        old.acquire()
        fake.expire()
        new = make(owner="runner-b", fake=fake)
        new.acquire()
        # Ex-leader still holds its stale session values; every fenced op fails.
        self.assertFalse(fake.renew(leadership.SCOPE, old.job_id, old.owner,
                                     old.generation, 300)["ok"])
        self.assertFalse(fake.release(leadership.SCOPE, old.job_id, old.owner,
                                      old.generation)["ok"])
        self.assertTrue(new.is_leader)

    def test_reacquire_after_pause_gets_new_session_and_higher_generation(self):
        fake = FakeLease()
        leader = make(fake=fake)
        leader.acquire()
        first_job = leader.job_id
        fake.expire()
        self.assertFalse(leader.heartbeat()["ok"])
        result = leader.reacquire()
        self.assertTrue(result["ok"])
        self.assertNotEqual(leader.job_id, first_job)
        self.assertEqual(leader.generation, 2)
        self.assertTrue(leader.is_leader)

    def test_release_then_other_acquires_with_bumped_generation(self):
        fake = FakeLease()
        leader = make(fake=fake)
        leader.acquire()
        self.assertTrue(leader.release()["ok"])
        self.assertFalse(leader.is_leader)
        other = make(owner="runner-b", fake=fake)
        self.assertTrue(other.acquire()["ok"])
        self.assertEqual(other.generation, 2)

    def test_release_without_leading_is_safe_noop(self):
        leader = make()
        result = leader.release()
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "not_leader")


class StatusAndEnsureTests(unittest.TestCase):
    def test_status_reports_no_leader_then_active_leader(self):
        fake = FakeLease()
        st = leadership.leadership_status(lease_client=fake)
        self.assertTrue(st["ok"])
        self.assertFalse(st["leader_active"])
        make(fake=fake).acquire()
        st = leadership.leadership_status(lease_client=fake)
        self.assertTrue(st["leader_active"])
        self.assertEqual(st["holder"], "runner-a")
        self.assertEqual(st["generation"], 1)

    def test_status_expired_lease_is_not_active(self):
        fake = FakeLease()
        make(fake=fake).acquire()
        fake.expire()
        st = leadership.leadership_status(lease_client=fake)
        self.assertFalse(st["leader_active"])

    def test_ensure_acquires_when_no_active_lease(self):
        fake = FakeLease()
        leader, result, mode = leadership.ensure_leadership(
            owner="runner-a", lease_client=fake)
        self.assertEqual(mode, "acquired")
        self.assertTrue(result["ok"])
        self.assertEqual(leader.generation, 1)

    def test_ensure_adopts_own_active_lease_without_bumping_generation(self):
        fake = FakeLease()
        holder = make(fake=fake)
        holder.acquire()
        leader, result, mode = leadership.ensure_leadership(
            owner="runner-a", lease_client=fake)
        self.assertEqual(mode, "adopted")
        self.assertTrue(result["ok"])
        self.assertEqual(leader.generation, holder.generation)
        self.assertEqual(leader.job_id, holder.job_id)

    def test_ensure_refuses_other_owners_active_lease(self):
        fake = FakeLease()
        make(fake=fake).acquire()
        leader, result, mode = leadership.ensure_leadership(
            owner="runner-b", lease_client=fake)
        self.assertEqual(mode, "held_by_other")
        self.assertIsNone(leader)
        self.assertEqual(result["reason"], "leadership_held")
        self.assertEqual(result["holder"], "runner-a")

    def test_ensure_no_acquire_reports_not_active(self):
        fake = FakeLease()
        leader, result, mode = leadership.ensure_leadership(
            owner="runner-a", lease_client=fake, allow_acquire=False)
        self.assertEqual(mode, "not_active")
        self.assertIsNone(leader)
        self.assertEqual(result["reason"], "leadership_not_active")

    def test_ensure_acquires_after_expiry_with_bumped_generation(self):
        fake = FakeLease()
        old = make(fake=fake)
        old.acquire()
        fake.expire()
        leader, result, mode = leadership.ensure_leadership(
            owner="runner-b", lease_client=fake)
        self.assertEqual(mode, "acquired")
        self.assertEqual(leader.generation, 2)

    def test_database_error_fails_closed(self):
        class Boom:
            def acquire(self, *a, **k):
                raise RuntimeError("connection refused")
            def status(self, *a, **k):
                raise RuntimeError("connection refused")
        leader = leadership.ControllerLeadership(owner="runner-a", lease_client=Boom())
        result = leader.acquire()
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "database_error")
        self.assertFalse(leader.is_leader)
        st = leadership.leadership_status(lease_client=Boom())
        self.assertFalse(st["ok"])
        self.assertFalse(st["leader_active"])


if __name__ == "__main__":
    unittest.main()
