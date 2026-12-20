import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import app_platform_service as service  # noqa: E402


class PlatformServiceTests(unittest.TestCase):
    def test_should_run_is_fenced(self):
        status = {"leader_active": True, "holder": "leader-1", "generation": 7}
        self.assertTrue(service.should_run(status, "leader-1"))
        self.assertFalse(service.should_run(status, "other"))
        self.assertFalse(service.should_run({"leader_active": False, "holder": "leader-1", "generation": 7}, "leader-1"))
        self.assertFalse(service.should_run({"leader_active": True, "holder": "leader-1", "generation": 0}, "leader-1"))

    def test_commands_default_to_dry_dns_disabled(self):
        commands = service.build_commands(
            root=ROOT, control_db_url_env="DB_URL", output="/tmp/caddy.json",
            caddy_admin="http://127.0.0.1:2019", ingress_dry_run=True,
            dns_enabled=False, dns_apply=False,
        )
        self.assertEqual(len(commands), 2)
        self.assertIn("app_deployment_processor.py", commands[0][1])
        self.assertIn("app_ingress_reconcile.py", commands[1][1])
        self.assertIn("--dry-run", commands[1])

    def test_apply_is_added_only_on_explicit_opt_in(self):
        commands = service.build_commands(
            root=ROOT, control_db_url_env="DB_URL", output="/tmp/caddy.json",
            caddy_admin="http://127.0.0.1:2019", ingress_dry_run=False,
            dns_enabled=True, dns_apply=True,
        )
        self.assertEqual(len(commands), 3)
        self.assertIn("app_dns_reconcile.py", commands[2][1])
        self.assertIn("--apply", commands[2])


if __name__ == "__main__":
    unittest.main()
