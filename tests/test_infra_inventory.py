#!/usr/bin/env python3
import sys
import unittest
import yaml
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import infra_inventory as inventory


def node(node_id, connection="ssh", labels=None, provider="INSTABOX", local=False):
    return {
        "nodeId": node_id,
        "displayName": node_id,
        "provider": provider,
        "environment": "PERSONAL",
        "enabled": True,
        "schedulingEligible": True,
        "maintenanceMode": False,
        "controllerEligible": True,
        "runtime": "DOCKER",
        "lifecycleState": "REGISTERED",
        "labels": labels or {},
        "capabilities": ["ANSIBLE_MANAGED"],
        "resources": {"cpuCores": 4, "memoryMb": 8192, "rootDiskGb": 16, "dataDiskGb": 20},
        "metadata": {"availability": {"provider": "instabox"}},
        "connection": {
            "ansibleConnection": "local" if local else connection,
            "ansibleHost": "localhost" if local else "ssh.instabox.sh",
            "ansiblePort": 2222,
            "ansibleUser": "local" if local else "ibssh_demo",
            "privateKeyRef": None if local else "secrets/ssh/automation_ed25519",
            "knownHostsRef": "secrets/ssh/known_hosts",
        },
    }


class InventoryTests(unittest.TestCase):
    def test_build_groups_and_host_vars(self):
        data = inventory.build_inventory([
            node("worker_mgmt", labels={"role": "control-plane"}, local=True),
            node("remote", labels={"general": "true"}),
        ], "infra_registry")
        children = data["all"]["children"]
        self.assertEqual(set(children["compute_nodes"]["hosts"]), {"worker_mgmt", "remote"})
        self.assertEqual(set(children["all_servers"]["hosts"]), {"worker_mgmt", "remote"})
        self.assertIn("management", children)
        self.assertEqual(set(children["instabox_workers"]["hosts"]), {"remote"})
        self.assertEqual(set(children["management_nodes"]["hosts"]), {"worker_mgmt"})
        self.assertEqual(set(children["ansible_runners"]["hosts"]), {"worker_mgmt", "remote"})
        self.assertIn("label_role_control_plane", children)
        local = children["compute_nodes"]["hosts"]["worker_mgmt"]
        remote = children["compute_nodes"]["hosts"]["remote"]
        self.assertEqual(local["ansible_connection"], "local")
        self.assertEqual(local["ansible_host"], "localhost")
        self.assertNotIn("ansible_ssh_private_key_file", local)
        self.assertEqual(remote["ansible_ssh_private_key_file"], "secrets/ssh/automation_ed25519")
        self.assertEqual(remote["node"]["resources"]["memory_mb"], 8192)

    def test_validation_rejects_missing_connection_fields(self):
        valid = inventory.build_inventory([node("remote")], "infra_registry")
        self.assertEqual(inventory.validate_inventory_data(valid), [])
        broken = inventory.build_inventory([node("remote")], "infra_registry")
        del broken["all"]["children"]["compute_nodes"]["hosts"]["remote"]["ansible_user"]
        self.assertTrue(inventory.validate_inventory_data(broken))

    def test_render_round_trip(self):
        data = inventory.build_inventory([node("remote")], "infra_registry")
        self.assertEqual(yaml.safe_load(inventory.render_yaml(data)), data)
        import json
        self.assertEqual(json.loads(inventory.render_json(data)), data)

    def test_flatten_inventory(self):
        data = inventory.build_inventory([node("remote")], "infra_registry")
        hosts, groups = inventory.flatten_inventory(data)
        self.assertIn("remote", hosts)
        self.assertIn("remote", groups["compute_nodes"])

    def test_collect_static_hosts_uses_host_vars_precedence(self):
        data = yaml.safe_load((ROOT / "inventory" / "hosts.yml").read_text())
        hosts = inventory._collect_static_hosts(data, ROOT / "inventory" / "host_vars")
        self.assertEqual(set(hosts), {
            "worker_mgmt", "quick_forest", "brave_galaxy", "sleepy_crane", "warm_brook", "vm_lin",
        })
        self.assertEqual(hosts["quick_forest"]["server_role"], "compute")
        self.assertEqual(hosts["worker_mgmt"]["ansible_connection"], "local")
        self.assertEqual(hosts["quick_forest"]["node"]["availability"]["provider"], "instabox")


if __name__ == "__main__":
    unittest.main()
