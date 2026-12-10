#!/usr/bin/env python3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "add_ssh_host.py"


class AddSshHostTests(unittest.TestCase):
    def run_add(self, *args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            capture_output=True,
            text=True,
            cwd=ROOT,
        )

    def test_instabox_command_is_parsed_and_stored_local_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "runtime.yml"
            proc = self.run_add(
                "--local-only",
                "--inventory", str(path),
                "--name", "demo",
                "ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=NUL "
                "-p 2222 ibssh_example@ssh.instabox.sh",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = yaml.safe_load(path.read_text())
            entry = data["all"]["children"]["compute_nodes"]["hosts"]["demo"]
            self.assertEqual(entry["ansible_host"], "ssh.instabox.sh")
            self.assertEqual(entry["ansible_port"], 2222)
            self.assertEqual(entry["ansible_user"], "ibssh_example")
            self.assertEqual(entry["provider"], "instabox")
            self.assertNotIn("StrictHostKeyChecking", str(entry))
            self.assertNotIn("UserKnownHostsFile", str(entry))

    def test_generic_ssh_host_and_default_name_local_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "runtime.yml"
            proc = self.run_add(
                "--local-only",
                "--inventory", str(path),
                "ssh -p 2200 deploy@203.0.113.10",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = yaml.safe_load(path.read_text())
            entry = data["all"]["children"]["compute_nodes"]["hosts"]["deploy"]
            self.assertEqual(entry["ansible_host"], "203.0.113.10")
            self.assertEqual(entry["ansible_port"], 2200)
            self.assertEqual(entry["ansible_user"], "deploy")
            self.assertEqual(entry["provider"], "ssh")

    def test_separate_key_and_user_options_local_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "runtime.yml"
            key = Path(tmp) / "id_ed25519"
            proc = self.run_add(
                "--local-only",
                "--inventory", str(path),
                "--name", "optvm",
                f"ssh -i {key} -l deploy -p 2222 host.example",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = yaml.safe_load(path.read_text())
            entry = data["all"]["children"]["compute_nodes"]["hosts"]["optvm"]
            self.assertEqual(entry["ansible_user"], "deploy")
            self.assertEqual(entry["ansible_port"], 2222)
            self.assertEqual(entry["ansible_ssh_private_key_file"], str(key))

    def test_duplicate_requires_force_local_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "runtime.yml"
            cmd = ["--local-only", "--inventory", str(path), "--name", "h", "ssh -p 2222 user@host.example"]
            self.assertEqual(self.run_add(*cmd).returncode, 0)
            self.assertNotEqual(self.run_add(*cmd).returncode, 0)

    def test_registry_dry_run_builds_cli_command(self):
        proc = self.run_add(
            "--registry", "--dry-run", "--name", "demo",
            "ssh -p 2222 ibssh_example@ssh.instabox.sh",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("infra.py node register demo", proc.stdout)
        self.assertIn("--sync", proc.stdout)
        self.assertNotIn("password", proc.stdout.lower())

    def test_default_dry_run_uses_registry_not_local(self):
        proc = self.run_add(
            "--dry-run", "--name", "demo",
            "ssh -p 2222 ibssh_example@ssh.instabox.sh",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("infra.py node register demo", proc.stdout)
        self.assertIn("--sync", proc.stdout)

    def test_local_only_does_not_call_registry(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "runtime.yml"
            proc = self.run_add(
                "--local-only", "--inventory", str(path), "--dry-run", "--name", "demo",
                "ssh -p 2222 ibssh_example@ssh.instabox.sh",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("ansible_host: ssh.instabox.sh", proc.stdout)
            self.assertNotIn("infra.py", proc.stdout)

    def test_missing_user_fails(self):
        proc = self.run_add("--dry-run", "ssh -p 2222 host.example")
        self.assertNotEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()
