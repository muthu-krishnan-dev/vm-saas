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


def _node(name, **conn_over):
    conn = {"ansibleConnection": "ssh", "ansibleHost": "ssh.instabox.sh",
            "ansiblePort": 2222, "ansibleUser": "ibssh_x",
            "privateKeyRef": "secrets/ssh/automation_ed25519",
            "knownHostsRef": "secrets/ssh/known_hosts"}
    conn.update(conn_over)
    return {"metadata": {"instabox_name": name}, "connection": conn}


class SelfConnectionTests(unittest.TestCase):
    def test_guest_resolves(self):
        conn = keeper.resolve_self_connection(
            [_node("instabox-other"), _node("instabox-me")], "instabox-me")
        self.assertIsNotNone(conn)
        self.assertEqual(conn["user"], "ibssh_x")
        self.assertEqual(conn["host"], "ssh.instabox.sh")
        self.assertEqual(conn["port"], 2222)

    def test_no_match_is_none(self):
        self.assertIsNone(keeper.resolve_self_connection(
            [_node("instabox-other")], "instabox-me"))

    def test_localhost_runner_never_self_sshes(self):
        node = _node("instabox-linux-workspace", ansibleConnection="local",
                     ansibleHost="localhost", ansibleUser="local",
                     privateKeyRef=None)
        self.assertIsNone(keeper.resolve_self_connection(
            [node], "instabox-linux-workspace"))

    def test_keepalive_argv(self):
        argv = keeper.keepalive_argv(
            {"user": "ibssh_x", "host": "ssh.instabox.sh", "port": 2222,
             "privateKeyRef": "secrets/ssh/automation_ed25519",
             "knownHostsRef": "secrets/ssh/known_hosts"},
            root=Path("/fleetmon"))
        self.assertEqual(argv[0], "ssh")
        self.assertIn("/fleetmon/secrets/ssh/automation_ed25519", argv)
        self.assertIn("ibssh_x@ssh.instabox.sh", argv)
        self.assertIn("-p", argv)
        self.assertEqual(argv[-1], "true")

    def test_keepalive_due(self):
        self.assertTrue(keeper.keepalive_due(None, 10.0, 300))     # first: immediate
        self.assertFalse(keeper.keepalive_due(100.0, 399.0, 300))
        self.assertTrue(keeper.keepalive_due(100.0, 400.0, 300))
        self.assertFalse(keeper.keepalive_due(None, 10000.0, 0))   # disabled


if __name__ == "__main__":
    unittest.main()
