#!/usr/bin/env python3
"""Phase A activity-agent tests. Fakes/clocks only: no sustained load, no DB."""
import fcntl
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import activity_agent as aa  # noqa: E402


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        self.t += 0.001  # spin loops always make progress
        return self.t

    def sleep(self, seconds):
        self.t += seconds


def make_agent(tmp, clock, **cfg):
    base = dict(cpu_percent=0.0, memory_mb=0, duration_minutes=0.0, slice_seconds=0.05)
    base.update(cfg)
    out = []
    agent = aa.ActivityAgent(aa.ActivityConfig(**base),
                             state_path=Path(tmp) / "state.json",
                             lock_path=Path(tmp) / "agent.lock",
                             monotonic=clock.monotonic, sleep=clock.sleep,
                             emit=out.append)
    return agent, out


class ConfigTests(unittest.TestCase):
    def test_defaults_disabled(self):
        cfg = aa.ActivityConfig()
        self.assertEqual((cfg.cpu_percent, cfg.memory_mb), (0.0, 0))
        self.assertEqual(aa.dry_run_report(cfg)["memory_allocated_bytes_planned"], 0)

    def test_caps_enforced(self):
        for bad in (dict(cpu_percent=25.01), dict(cpu_percent=-1), dict(memory_mb=513),
                    dict(memory_mb=-1), dict(duration_minutes=181), dict(duration_minutes=-5)):
            with self.assertRaises(aa.ActivityError, msg=str(bad)):
                aa.ActivityConfig(**bad).validate()

    def test_at_caps_allowed(self):
        aa.ActivityConfig(cpu_percent=25, memory_mb=512, duration_minutes=180).validate()


class MemoryHoldTests(unittest.TestCase):
    def test_allocate_touch_release(self):
        hold = aa.MemoryHold(1)
        hold.allocate()
        self.assertEqual(hold.allocated_bytes, 1024 * 1024)
        hold.touch()
        hold.release()
        self.assertEqual(hold.allocated_bytes, 0)
        self.assertIsNone(hold.buffer)

    def test_disabled_allocates_nothing(self):
        hold = aa.MemoryHold(0)
        hold.allocate()
        self.assertEqual(hold.allocated_bytes, 0)


class RunTests(unittest.TestCase):
    def test_disabled_means_zero_intentional_consumption(self):
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock()
            agent, _ = make_agent(tmp, clock)
            summary = agent.run(max_slices=5)
            self.assertEqual(summary["slices"], 5)
            self.assertEqual(summary["spin_seconds"], 0.0)
            self.assertEqual(summary["cpu_percent_configured"], 0.0)
            self.assertEqual(summary["memory_mb_configured"], 0)
            self.assertEqual(agent.memory.allocated_bytes, 0)
            self.assertFalse((Path(tmp) / "state.json").exists())

    def test_bounded_duration_stops_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock()
            agent, _ = make_agent(tmp, clock, duration_minutes=0.005, slice_seconds=0.05)
            summary = agent.run()
            self.assertLessEqual(summary["elapsed_seconds"], 0.3 + 0.05)
            self.assertGreater(summary["slices"], 0)
            self.assertFalse(agent.stop_requested)

    def test_cpu_budget_spins_within_slice(self):
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock()
            agent, _ = make_agent(tmp, clock, cpu_percent=20.0, duration_minutes=0.0)
            summary = agent.run(max_slices=4)
            self.assertEqual(summary["slices"], 4)
            self.assertGreater(summary["spin_seconds"], 0)
            # ~20% of 4 x 0.05s slices of spinning (loose bounds for fake clock)
            self.assertLess(summary["spin_seconds"], 0.2)

    def test_signal_stops_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock()
            agent, _ = make_agent(tmp, clock, memory_mb=1, duration_minutes=0.0)
            orig_sleep = clock.sleep
            calls = {"n": 0}

            def sleep_then_signal(seconds):
                calls["n"] += 1
                if calls["n"] == 3:
                    agent.handle_signal(15)
                orig_sleep(seconds)

            agent._sleep = sleep_then_signal
            summary = agent.run()
            self.assertTrue(summary["stop_requested"])
            self.assertEqual(agent.memory.allocated_bytes, 0)
            self.assertFalse((Path(tmp) / "state.json").exists())
            # lock released: a fresh run can proceed immediately
            agent2, _ = make_agent(tmp, FakeClock())
            agent2.run(max_slices=1)

    def test_single_instance_lock_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            fd = os.open(Path(tmp) / "agent.lock", os.O_CREAT | os.O_RDWR)
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                agent, _ = make_agent(tmp, FakeClock())
                with self.assertRaises(aa.ActivityError):
                    agent.run(max_slices=1)
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)


class StatusTests(unittest.TestCase):
    def test_status_not_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "missing.json"
            self.assertFalse(aa.agent_status(path)["running"])
            result = aa.stop_agent(path, timeout_seconds=0.01,
                                   monotonic=lambda: 0.0, sleep=lambda s: None)
            self.assertFalse(result["stopped"])

    def test_status_reads_live_self_pid(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text('{"pid": %d, "config": {"cpu_percent": 2}}' % os.getpid())
            status = aa.agent_status(path)
            self.assertTrue(status["running"])
            self.assertIsNotNone(status["rss_kb_now"])
            self.assertIsNotNone(status["cpu_seconds_now"])


if __name__ == "__main__":
    unittest.main()
