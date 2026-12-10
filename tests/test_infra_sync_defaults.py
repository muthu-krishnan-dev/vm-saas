#!/usr/bin/env python3
"""Sync is on by default for every mutating infra.py node command."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import infra


def parse(*argv):
    return infra.build_parser().parse_args(list(argv))


class SyncDefaultTests(unittest.TestCase):
    def test_register_syncs_by_default(self):
        args = parse("node", "register", "n1", "--ansible-host", "h", "--ansible-user", "u")
        self.assertIs(args.sync, True)

    def test_no_sync_opt_out(self):
        args = parse("node", "register", "n1", "--ansible-host", "h", "--ansible-user", "u", "--no-sync")
        self.assertIs(args.sync, False)

    def test_explicit_sync_still_accepted(self):
        args = parse("node", "register", "n1", "--ansible-host", "h", "--ansible-user", "u", "--sync")
        self.assertIs(args.sync, True)

    def test_lifecycle_action_syncs_by_default(self):
        for cmd in ("disable", "enable", "remove", "deregister", "restore", "drain"):
            args = parse("node", cmd, "n1")
            self.assertIs(args.sync, True, cmd)

    def test_desired_family_syncs_by_default(self):
        self.assertIs(parse("node", "desired", "n1", "--desired-enabled").sync, True)
        self.assertIs(parse("node", "clear-desired", "n1", "--field", "enabled").sync, True)
        self.assertIs(parse("node", "apply-desired", "n1").sync, True)

    def test_policy_apply_syncs_by_default(self):
        args = parse("node", "policy", "apply", "--policy-file", "p.json", "--action-file", "a.json")
        self.assertIs(args.sync, True)

    def test_update_labels_capabilities_connection_sync_by_default(self):
        self.assertIs(parse("node", "update", "n1", "--display-name", "X").sync, True)
        self.assertIs(parse("node", "labels", "n1", "--label", "k=v").sync, True)
        self.assertIs(parse("node", "capabilities", "n1", "--capability", "GPU").sync, True)

    def test_delete_requires_confirm_arg(self):
        args = parse("node", "delete", "n1", "--confirm", "n1")
        self.assertEqual(args.confirm, "n1")
        self.assertIs(args.sync, True)

    def test_inventory_pull_exists(self):
        args = parse("inventory", "pull")
        self.assertEqual(args.inventory_command, "pull")

    def test_import_runtime_exists(self):
        args = parse("node", "import-runtime")
        self.assertIs(args.sync, True)


if __name__ == "__main__":
    unittest.main()
