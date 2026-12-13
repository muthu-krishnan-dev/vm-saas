#!/usr/bin/env python3
"""Rotation driver unit tests (pure decision logic; no DB, no processes)."""
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import rotation_driver as drv  # noqa: E402

NOW = datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc)
HOST = "instabox-linux-workspace"


def state(next_at=None, **over):
    base = {"state": "ACTIVE", "current_controller": "worker_mgmt",
            "next_handover_at": next_at}
    base.update(over)
    return base


class ShouldRotateTests(unittest.TestCase):
    def test_due_and_leader_rotates(self):
        s = state(NOW - timedelta(minutes=1))
        self.assertTrue(drv.should_rotate(s, HOST, HOST, NOW))

    def test_not_due_no_rotate(self):
        s = state(NOW + timedelta(hours=2))
        self.assertFalse(drv.should_rotate(s, HOST, HOST, NOW))

    def test_other_leader_no_rotate_even_when_due(self):
        s = state(NOW - timedelta(minutes=1))
        self.assertFalse(drv.should_rotate(s, "instabox-sleepy-crane-7940", HOST, NOW))

    def test_no_leader_no_rotate(self):
        s = state(NOW - timedelta(minutes=1))
        self.assertFalse(drv.should_rotate(s, None, HOST, NOW))

    def test_non_active_state_no_rotate(self):
        for st in ("HANDOVER_FAILED", "LEADERSHIP_TRANSFER", None):
            s = state(NOW - timedelta(minutes=1), state=st)
            self.assertFalse(drv.should_rotate(s, HOST, HOST, NOW), st)

    def test_missing_schedule_no_rotate(self):
        self.assertFalse(drv.should_rotate(state(None), HOST, HOST, NOW))
        self.assertFalse(drv.should_rotate(None, HOST, HOST, NOW))

    def test_string_and_naive_timestamps(self):
        self.assertTrue(drv.rotation_due(
            state("2026-12-13T12:59:00Z"), NOW))
        self.assertTrue(drv.rotation_due(
            state(datetime(2026, 12, 13, 12, 59, 0)), NOW))
        self.assertFalse(drv.rotation_due(
            state("2026-12-13T13:01:00+00:00"), NOW))


if __name__ == "__main__":
    unittest.main()
