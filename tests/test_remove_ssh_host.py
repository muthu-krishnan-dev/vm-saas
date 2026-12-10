#!/usr/bin/env python3
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import remove_ssh_host


def runtime_file(directory: Path) -> Path:
    path = directory / "runtime_hosts.yml"
    data = {
        "all": {"children": {
            "compute_nodes": {"hosts": {
                "app1": {"ansible_host": "h1", "ansible_user": "u1"},
                "app2": {"ansible_host": "h2", "ansible_user": "u2"},
            }},
            "lonely_group": {"hosts": {"app2": {"ansible_host": "h2", "ansible_user": "u2"}}},
        }}
    }
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


class RemoveLocalTests(unittest.TestCase):
    def test_removes_host_from_all_groups_and_prunes_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = runtime_file(Path(tmp))
            touched = remove_ssh_host.remove_local(path, "app2")
            self.assertEqual(sorted(touched), ["compute_nodes", "lonely_group"])
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
            children = data["all"]["children"]
            self.assertIn("app1", children["compute_nodes"]["hosts"])
            self.assertNotIn("lonely_group", children)

    def test_missing_host_leaves_file_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = runtime_file(Path(tmp))
            before = path.read_text(encoding="utf-8")
            self.assertEqual(remove_ssh_host.remove_local(path, "nope"), [])
            self.assertEqual(path.read_text(encoding="utf-8"), before)


class RegistryCommandTests(unittest.TestCase):
    def _args(self, **kw):
        base = dict(purge=False, disable=False, confirm=None)
        base.update(kw)
        return type("A", (), base)()

    def test_default_is_remove_with_sync(self):
        cmd = remove_ssh_host.registry_command("app1", self._args())
        self.assertIn("remove", cmd)
        self.assertIn("--sync", cmd)

    def test_disable_action(self):
        cmd = remove_ssh_host.registry_command("app1", self._args(disable=True))
        self.assertIn("disable", cmd)

    def test_purge_requires_confirm_triplet(self):
        cmd = remove_ssh_host.registry_command("app1", self._args(purge=True, confirm="app1"))
        self.assertIn("delete", cmd)
        self.assertEqual(cmd[cmd.index("--confirm") + 1], "app1")


class MainGuardTests(unittest.TestCase):
    def run_main(self, argv):
        old = sys.argv
        sys.argv = ["remove_ssh_host.py"] + argv
        try:
            remove_ssh_host.main()
            return 0
        except SystemExit as exc:
            return exc.code if isinstance(exc.code, int) else 1
        finally:
            sys.argv = old

    def test_purge_without_confirm_refused(self):
        code = self.run_main(["app1", "--purge"])
        self.assertNotEqual(code, 0)

    def test_purge_with_wrong_confirm_refused(self):
        code = self.run_main(["app1", "--purge", "--confirm", "other"])
        self.assertNotEqual(code, 0)

    def test_dry_run_registry_prints_command(self):
        self.assertEqual(self.run_main(["app1", "--dry-run"]), 0)


if __name__ == "__main__":
    unittest.main()
