#!/usr/bin/env python3
"""Activity keeper unit tests (pure decisions/argv; no processes, no DB)."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import activity_agent  # noqa: E402
import activity_keeper as keeper  # noqa: E402


class ShouldRunTests(unittest.TestCase):
    def test_only_leader_host_runs(self):
        self.assertTrue(keeper.should_run("instabox-host-a", "instabox-host-a"))
        self.assertFalse(keeper.should_run("instabox-host-b", "instabox-host-a"))
        self.assertFalse(keeper.should_run(None, "instabox-host-a"))


class AgentArgvTests(unittest.TestCase):
    def test_defaults_within_caps_and_argv(self):
        cfg = activity_agent.ActivityConfig(
            cpu_percent=10.0, memory_mb=256, duration_minutes=170.0).validate()
        argv = keeper.agent_argv(cfg)
        self.assertIn("run", argv)
        self.assertEqual(argv[argv.index("--cpu-percent") + 1], "10.0")
        self.assertEqual(argv[argv.index("--memory-mb") + 1], "256")
        self.assertEqual(argv[argv.index("--duration-minutes") + 1], "170.0")

    def test_over_cap_rejected_by_agent_validation(self):
        with self.assertRaises(activity_agent.ActivityError):
            activity_agent.ActivityConfig(cpu_percent=50.0).validate()


if __name__ == "__main__":
    unittest.main()
