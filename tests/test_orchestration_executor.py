#!/usr/bin/env python3
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import orchestration_executor as executor


def application():
    return {
        "appId": "checkout-api",
        "name": "checkout-api",
        "image": "registry.example.com/team/checkout:1.4.2",
        "spec": {
            "environment": {"LOG_LEVEL": "info"},
            "secretRefs": {"DB_PASSWORD": "env:ORCH_TEST_DB_PASSWORD"},
            "resources": {"cpuCores": 0.5, "memoryMb": 256},
            "ports": [],
            "volumes": [],
            "restartPolicy": "unless-stopped",
            "healthCheck": {"enabled": False, "test": []},
        },
    }


def operation():
    return {
        "operationId": "11111111-1111-1111-1111-111111111111",
        "operationType": "DEPLOY",
        "appId": "checkout-api",
        "replicaIndex": 0,
        "nodeId": "vm_a",
        "configHash": "a" * 64,
        "idempotencyKey": "deploy-checkout-api-0-" + "a" * 64,
        "leaderGeneration": 7,
    }


class FakeRunner:
    def __init__(self, *, rc=0, stdout="changed: [vm_a]\n", stderr="",
                 secret=None, check=None):
        self.rc = rc
        self.stdout = stdout
        self.stderr = stderr
        self.secret = secret
        self.check = check
        self.command = None
        self.kwargs = None
        self.payload = None
        self.extra_vars_path = None

    def __call__(self, command, **kwargs):
        self.command = command
        self.kwargs = kwargs
        if self.secret is not None:
            assert self.secret not in " ".join(command)
        index = command.index("-e")
        self.extra_vars_path = Path(command[index + 1][1:])
        raw = self.extra_vars_path.read_text(encoding="utf-8")
        if self.secret is not None:
            assert self.secret not in raw
        self.payload = json.loads(raw)
        if self.check:
            self.check(self.payload, command, kwargs)
        return subprocess.CompletedProcess(command, self.rc,
                                           stdout=self.stdout, stderr=self.stderr)


class ExecutorTests(unittest.TestCase):
    def test_container_name_is_stable_and_scoped(self):
        self.assertEqual(executor.container_name("checkout-api", 2),
                         "infra-checkout-api-r2")
        self.assertEqual(executor.container_name("checkout-api", 2),
                         executor.container_name("checkout-api", 2))
        with self.assertRaises(executor.ExecutorError):
            executor.container_name("bad/name", 0)

    def test_build_payload_rejects_missing_secret_reference(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(executor.ExecutorError, "ORCH_TEST_DB_PASSWORD"):
                executor.build_payload(operation(), application())

    def test_execute_uses_extra_vars_file_without_secret_values(self):
        secret = "super-secret-value-12345"
        with patch.dict(os.environ, {"ORCH_TEST_DB_PASSWORD": secret}, clear=True):
            runner = FakeRunner(secret=secret)
            config = executor.ExecutorConfig(runner=runner, inventory="inventory/generated/hosts.yml")
            result = executor.execute(operation(), application(), config=config)
        self.assertEqual(result["returnCode"], 0)
        self.assertTrue(result["changed"])
        self.assertEqual(result["containerName"], "infra-checkout-api-r0")
        self.assertNotIn(secret, json.dumps(runner.payload))
        self.assertEqual(runner.payload["orchestration"]["spec"]["secretRefs"],
                         {"DB_PASSWORD": "env:ORCH_TEST_DB_PASSWORD"})
        self.assertEqual(runner.payload["orchestration"]["node_id"], "vm_a")
        self.assertFalse(runner.extra_vars_path.exists())

    def test_execute_failure_redacts_secret_output(self):
        secret = "super-secret-value-12345"
        with patch.dict(os.environ, {"ORCH_TEST_DB_PASSWORD": secret}, clear=True):
            runner = FakeRunner(rc=2, stderr=f"failed with {secret}")
            config = executor.ExecutorConfig(runner=runner)
            with self.assertRaises(executor.ExecutorError) as caught:
                executor.execute(operation(), application(), config=config)
        self.assertNotIn(secret, str(caught.exception))
        self.assertIn("[redacted]", str(caught.exception))

    def test_observation_from_result_maps_terminal_state(self):
        result = {
            "operationType": "REMOVE",
            "appId": "checkout-api",
            "replicaIndex": 0,
            "nodeId": "vm_a",
            "configHash": "a" * 64,
            "operationId": "id",
            "containerName": "infra-checkout-api-r0",
            "changed": True,
        }
        observation = executor.observation_from_result(operation(), result)
        self.assertEqual(observation["actualState"], "NOT_DEPLOYED")
        self.assertEqual(observation["detail"]["operationId"], "id")


if __name__ == "__main__":
    unittest.main()
