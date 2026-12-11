#!/usr/bin/env python3
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import infra_registry as registry
from bootstrap_registry_role import write_env


class RegistryHelperTests(unittest.TestCase):
    def test_schema_validation(self):
        self.assertEqual(registry.schema_name("infra_registry"), "infra_registry")
        for value in ("", "bad-name", "1abc", "schema;drop"):
            with self.assertRaises(registry.RegistryError):
                registry.schema_name(value)

    def test_node_id_validation(self):
        self.assertEqual(registry._validate_node_id("worker_mgmt"), "worker_mgmt")
        for value in ("", "-bad", "bad host", "x" * 200):
            with self.assertRaises(registry.RegistryError):
                registry._validate_node_id(value)

    def test_labels_accept_mapping_list_and_bare_keys(self):
        self.assertEqual(registry._labels_dict({"role": "worker"}), {"role": "worker"})
        self.assertEqual(registry._labels_dict(["general", "role=worker"]),
                         {"general": "true", "role": "worker"})

    def test_capabilities_are_sorted_and_deduplicated(self):
        self.assertEqual(registry._capabilities_list(["DOCKER", "DOCKER", "GPU"]),
                         ["DOCKER", "GPU"])

    def test_connection_fields_support_camel_and_snake(self):
        camel = registry._connection_fields({
            "ansibleHost": "ssh.instabox.sh",
            "ansiblePort": 2222,
            "ansibleUser": "ibssh_demo",
        }, "demo")
        snake = registry._connection_fields({
            "ansible_host": "ssh.instabox.sh",
            "ansible_port": "2222",
            "ansible_user": "ibssh_demo",
        }, "demo")
        self.assertEqual(camel["ansible_host"], "ssh.instabox.sh")
        self.assertEqual(camel["ansible_port"], 2222)
        self.assertEqual(snake["ansible_user"], "ibssh_demo")

    def test_connection_fields_require_host_and_user(self):
        with self.assertRaises(registry.RegistryError):
            registry._connection_fields({"ansible_user": "u"}, "demo")
        with self.assertRaises(registry.RegistryError):
            registry._connection_fields({"ansible_host": "h"}, "demo")

    def test_env_file_is_shell_sourceable(self):
        url = "postgresql://user:pass@example.test/db?sslmode=require&channel_binding=require"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "registry.env"
            write_env(path, url, "infra_registry", force=False)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            result = subprocess.run(
                ["bash", "-c", f". {shlex.quote(str(path))}; printf '%s' \"$NEON_REGISTRY_DATABASE_URL\""],
                check=True, capture_output=True, text=True,
            )
            self.assertEqual(result.stdout, url)

    def test_node_fields_defaults_and_resources(self):
        fields = registry._node_fields({
            "nodeId": "demo",
            "resources": {"cpuCores": 4, "memoryMb": 8192},
        })
        self.assertEqual(fields["provider"], "SSH")
        self.assertEqual(fields["environment"], "PERSONAL")
        self.assertEqual(fields["runtime"], "DOCKER")
        self.assertTrue(fields["enabled"])
        self.assertTrue(fields["scheduling_eligible"])
        self.assertEqual(fields["cpu_cores"], 4)
        self.assertEqual(fields["memory_mb"], 8192)


class LifecycleStateMachineTests(unittest.TestCase):
    def test_initial_state(self):
        self.assertEqual(registry.INITIAL_STATE, "REGISTERED")
    
    def test_valid_transitions_from_registered(self):
        valid = registry.get_valid_transitions("REGISTERED")
        self.assertIn("AVAILABLE", valid)
        self.assertIn("DISABLED", valid)
        self.assertIn("MAINTENANCE", valid)
        self.assertIn("DEREGISTERED", valid)
        self.assertNotIn("BUSY", valid)
        self.assertNotIn("SLEEPING", valid)
    
    def test_valid_transitions_from_available(self):
        valid = registry.get_valid_transitions("AVAILABLE")
        self.assertIn("BUSY", valid)
        self.assertIn("DRAINING", valid)
        self.assertIn("MAINTENANCE", valid)
        self.assertIn("DISABLED", valid)
        self.assertIn("SUSPECT", valid)
        self.assertIn("DEREGISTERED", valid)
        self.assertNotIn("REGISTERED", valid)
        self.assertNotIn("SLEEPING", valid)
    
    def test_valid_transitions_from_busy(self):
        valid = registry.get_valid_transitions("BUSY")
        self.assertIn("AVAILABLE", valid)
        self.assertIn("DRAINING", valid)
        self.assertIn("MAINTENANCE", valid)
        self.assertIn("SUSPECT", valid)
        self.assertIn("DISABLED", valid)
        self.assertIn("DEREGISTERED", valid)
    
    def test_valid_transitions_from_draining(self):
        valid = registry.get_valid_transitions("DRAINING")
        self.assertIn("AVAILABLE", valid)
        self.assertIn("MAINTENANCE", valid)
        self.assertIn("DISABLED", valid)
        self.assertIn("DEREGISTERED", valid)
    
    def test_valid_transitions_from_maintenance(self):
        valid = registry.get_valid_transitions("MAINTENANCE")
        self.assertIn("REGISTERED", valid)
        self.assertIn("AVAILABLE", valid)
        self.assertIn("DISABLED", valid)
        self.assertIn("DEREGISTERED", valid)
    
    def test_valid_transitions_from_deregistered(self):
        valid = registry.get_valid_transitions("DEREGISTERED")
        self.assertIn("REGISTERED", valid)
        self.assertEqual(len(valid), 1)
    
    def test_same_state_transition_allowed(self):
        # Should not raise
        registry.validate_transition("REGISTERED", "REGISTERED")
        registry.validate_transition("AVAILABLE", "AVAILABLE")
    
    def test_invalid_transition_raises(self):
        with self.assertRaises(registry.RegistryError):
            registry.validate_transition("AVAILABLE", "SLEEPING")
        with self.assertRaises(registry.RegistryError):
            registry.validate_transition("REGISTERED", "BUSY")
        with self.assertRaises(registry.RegistryError):
            registry.validate_transition("DISABLED", "BUSY")
    
    def test_state_machine_complete(self):
        machine = registry.get_state_machine()
        for state in registry.NODE_STATES:
            self.assertIn(state, machine)
            # Each state should have at least one transition (except DEREGISTERED which has one)
            if state != "DEREGISTERED":
                self.assertGreater(len(machine[state]), 0)


class DesiredStateTests(unittest.TestCase):
    def test_desired_fields_mapping(self):
        self.assertIn("enabled", registry.DESIRED_FIELDS.values())
        self.assertIn("scheduling_eligible", registry.DESIRED_FIELDS.values())
        self.assertIn("lifecycle_state", registry.DESIRED_FIELDS.values())
        self.assertIn("cpu_cores", registry.DESIRED_FIELDS.values())
    
    def test_validate_transition_used_in_desired(self):
        # Desired lifecycle state validation is done in set_desired_state
        # Just verify the validation function works
        with self.assertRaises(registry.RegistryError):
            registry.validate_transition("REGISTERED", "INVALID")


class SchedulingTests(unittest.TestCase):
    def test_filter_by_capabilities(self):
        nodes = [
            {"capabilities": ["A", "B"]},
            {"capabilities": ["A"]},
            {"capabilities": ["B", "C"]},
        ]
        result = registry.filter_nodes_by_capabilities(nodes, ["A"])
        self.assertEqual(len(result), 2)
        result = registry.filter_nodes_by_capabilities(nodes, ["A", "B"])
        self.assertEqual(len(result), 1)
    
    def test_filter_by_labels(self):
        nodes = [
            {"labels": {"role": "worker", "env": "prod"}},
            {"labels": {"role": "db", "env": "prod"}},
            {"labels": {"env": "dev"}},
        ]
        result = registry.filter_nodes_by_labels(nodes, {"role": "worker"})
        self.assertEqual(len(result), 1)
        result = registry.filter_nodes_by_labels(nodes, {"env": "prod"})
        self.assertEqual(len(result), 2)
        result = registry.filter_nodes_by_labels(nodes, {"role": "worker", "env": "prod"})
        self.assertEqual(len(result), 1)
    
    def test_filter_by_resources(self):
        nodes = [
            {"resources": {"cpuCores": 4, "memoryMb": 8192}},
            {"resources": {"cpuCores": 2, "memoryMb": 4096}},
            {"resources": {"cpuCores": 8, "memoryMb": 16384}},
        ]
        result = registry.filter_nodes_by_resources(nodes, min_cpu=4)
        self.assertEqual(len(result), 2)
        result = registry.filter_nodes_by_resources(nodes, min_memory_mb=10000)
        self.assertEqual(len(result), 1)
    
    def test_rank_nodes_by_resources(self):
        nodes = [
            {"resources": {"cpuCores": 4, "memoryMb": 8192}},
            {"resources": {"cpuCores": 2, "memoryMb": 4096}},
            {"resources": {"cpuCores": 8, "memoryMb": 16384}},
        ]
        ranked = registry.rank_nodes_by_resources(nodes, prefer_larger=True)
        self.assertEqual(ranked[0]["resources"]["cpuCores"], 8)
        self.assertEqual(ranked[-1]["resources"]["cpuCores"], 2)


class PolicyEvaluationTests(unittest.TestCase):
    def test_evaluate_condition_eq(self):
        node = {"labels": {"role": "worker"}, "lifecycleState": "REGISTERED"}
        cond = {"field": "labels.role", "operator": "eq", "value": "worker"}
        self.assertTrue(registry.evaluate_condition(node, cond))
        cond = {"field": "labels.role", "operator": "eq", "value": "db"}
        self.assertFalse(registry.evaluate_condition(node, cond))
    
    def test_evaluate_condition_ne(self):
        node = {"labels": {"role": "worker"}}
        cond = {"field": "labels.role", "operator": "ne", "value": "db"}
        self.assertTrue(registry.evaluate_condition(node, cond))
    
    def test_evaluate_condition_in(self):
        node = {"labels": {"role": "worker"}}
        cond = {"field": "labels.role", "operator": "in", "value": ["worker", "db"]}
        self.assertTrue(registry.evaluate_condition(node, cond))
    
    def test_evaluate_condition_exists(self):
        node = {"labels": {"role": "worker"}}
        cond = {"field": "labels.role", "operator": "exists"}
        self.assertTrue(registry.evaluate_condition(node, cond))
        cond = {"field": "labels.missing", "operator": "exists"}
        self.assertFalse(registry.evaluate_condition(node, cond))
    
    def test_evaluate_policy_all(self):
        node = {"labels": {"role": "worker", "env": "prod"}, "lifecycleState": "REGISTERED"}
        policy = {
            "all": [
                {"field": "labels.role", "operator": "eq", "value": "worker"},
                {"field": "lifecycleState", "operator": "eq", "value": "REGISTERED"},
            ]
        }
        self.assertTrue(registry.evaluate_policy(node, policy))
    
    def test_evaluate_policy_any(self):
        node = {"labels": {"role": "worker"}}
        policy = {
            "any": [
                {"field": "labels.role", "operator": "eq", "value": "db"},
                {"field": "labels.role", "operator": "eq", "value": "worker"},
            ]
        }
        self.assertTrue(registry.evaluate_policy(node, policy))
    
    def test_evaluate_policy_none(self):
        node = {"labels": {"role": "worker"}}
        policy = {
            "none": [
                {"field": "labels.role", "operator": "eq", "value": "control-plane"},
            ]
        }
        self.assertTrue(registry.evaluate_policy(node, policy))
        node = {"labels": {"role": "control-plane"}}
        self.assertFalse(registry.evaluate_policy(node, policy))


class ExplainIneligibilityTests(unittest.TestCase):
    def base(self, **over):
        node = {
            "nodeId": "n1", "enabled": True, "schedulingEligible": True,
            "maintenanceMode": False, "lifecycleState": "AVAILABLE",
            "environment": "PERSONAL", "runtime": "DOCKER",
            "capabilities": ["ANSIBLE_MANAGED", "DOCKER"],
            "labels": {"role": "worker"},
            "resources": {"cpuCores": 4, "memoryMb": 8192},
            "deletedAt": None,
        }
        node.update(over)
        return node

    def test_eligible_node_has_no_reasons(self):
        self.assertEqual(registry.explain_ineligibility(self.base()), [])
        self.assertEqual(registry.explain_ineligibility(
            self.base(), capabilities=["DOCKER"], labels={"role": "worker"},
            min_cpu=2, min_memory_mb=1024, environment="PERSONAL", runtime="DOCKER"), [])

    def test_each_exclusion_reason(self):
        cases = [
            ({"enabled": False}, "disabled"),
            ({"schedulingEligible": False}, "scheduling_ineligible"),
            ({"maintenanceMode": True}, "maintenance_mode"),
            ({"lifecycleState": "SLEEPING"}, "lifecycle_not_operational:SLEEPING"),
            ({"deletedAt": "2026-01-01T00:00:00Z"}, "deleted"),
        ]
        for over, reason in cases:
            with self.subTest(reason=reason):
                self.assertIn(reason, registry.explain_ineligibility(self.base(**over)))

    def test_requirement_mismatch_reasons(self):
        node = self.base()
        self.assertIn("environment_mismatch",
                      registry.explain_ineligibility(node, environment="PROD"))
        self.assertIn("runtime_mismatch",
                      registry.explain_ineligibility(node, runtime="KVM"))
        self.assertIn("missing_capabilities:GPU",
                      registry.explain_ineligibility(node, capabilities=["DOCKER", "GPU"]))
        self.assertIn("missing_labels:role=control",
                      registry.explain_ineligibility(node, labels={"role": "control"}))
        self.assertIn("insufficient_cpu",
                      registry.explain_ineligibility(node, min_cpu=8))
        self.assertIn("insufficient_memory",
                      registry.explain_ineligibility(node, min_memory_mb=16384))

    def test_multiple_reasons_collected(self):
        reasons = registry.explain_ineligibility(
            self.base(enabled=False, maintenanceMode=True, lifecycleState="DISABLED"))
        self.assertIn("disabled", reasons)
        self.assertIn("maintenance_mode", reasons)
        self.assertIn("lifecycle_not_operational:DISABLED", reasons)


if __name__ == "__main__":
    unittest.main()
