#!/usr/bin/env python3
import copy
import sys
import unittest
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import orchestration_registry as apps
from orchestration_validation import ValidationError, config_hash, redact_application, validate_application


def sample(**overrides):
    data = {
        "name": "checkout-api",
        "appType": "SERVICE",
        "image": "registry.example.com/team/checkout:1.4.2",
        "spec": {
            "environment": {"LOG_LEVEL": "info"},
            "secretRefs": {"DB_PASSWORD": "env:CHECKOUT_DB_PASSWORD"},
            "ports": [{"containerPort": 8080, "hostPort": 18080}],
            "resources": {"cpuCores": 0.5, "memoryMb": 256},
            "replicas": 2,
            "placement": {"mode": "SPREAD"},
        },
    }
    data.update(overrides)
    return data


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.results = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=()):
        self.results = self.conn.execute(sql, params)

    def fetchone(self):
        return self.results[0] if self.results else None

    def fetchall(self):
        return list(self.results)


class FakeConn:
    def __init__(self):
        self.applications = {}
        self.placements = {}
        self.calls = []

    def autocommit(self):
        return None

    @contextmanager
    def transaction(self):
        yield

    def cursor(self, row_factory=None):
        return FakeCursor(self)

    def execute(self, sql, params):
        self.calls.append((sql, params))
        if "INSERT INTO infra_registry.applications" in sql:
            (app_id, environment, name, description, app_type, image, spec,
             digest, secret_refs, desired_state) = params
            existing = self.find_active(environment, name)
            if existing:
                return [None]
            row = {
                "app_id": str(app_id), "environment": environment, "name": name,
                "description": description, "app_type": app_type, "image": image,
                "spec": spec, "config_hash": digest, "secret_refs": secret_refs,
                "desired_state": desired_state, "config_version": 1,
                "created_at": datetime.now(timezone.utc), "updated_at": datetime.now(timezone.utc),
                "deleted_at": None,
            }
            self.applications[str(app_id)] = row
            return [copy.deepcopy(row)]
        if "SELECT * FROM infra_registry.applications WHERE environment" in sql:
            row = self.find_active(params[0], params[1])
            return [copy.deepcopy(row)] if row else []
        if "SELECT * FROM infra_registry.applications WHERE app_id" in sql:
            row = self.applications.get(str(params[0]))
            return [copy.deepcopy(row)] if row and not sql.endswith("IS NULL") or row else []
        if "UPDATE infra_registry.applications\n                       SET environment" in sql:
            return self.update_application(params)
        if "UPDATE infra_registry.applications\n                       SET desired_state" in sql:
            return self.set_desired_state(params)
        if "UPDATE infra_registry.applications\n                       SET deleted_at" in sql:
            return self.soft_delete(params)
        if "INSERT INTO infra_registry.application_placements" in sql:
            (placement_id, app_id, replica_index, node_id, mode, owner, portable, state) = params
            key = (str(app_id), int(replica_index))
            row = self.placements.get(key) or {
                "placement_id": str(placement_id), "app_id": str(app_id),
                "replica_index": int(replica_index), "created_at": datetime.now(timezone.utc),
            }
            row.update({"node_id": node_id, "placement_mode": mode,
                        "storage_owner_node_id": owner or row.get("storage_owner_node_id"),
                        "portable": portable, "actual_state": state,
                        "updated_at": datetime.now(timezone.utc)})
            self.placements[key] = row
            return [copy.deepcopy(row)]
        if "SELECT * FROM infra_registry.application_placements" in sql:
            rows = list(self.placements.values())
            if len(params) >= 1:
                rows = [r for r in rows if r["app_id"] == str(params[0])]
            return [copy.deepcopy(r) for r in rows]
        raise AssertionError(f"unexpected SQL: {sql[:120]}")

    def find_active(self, environment, name):
        for row in self.applications.values():
            if row["environment"] == environment and row["name"] == name and not row["deleted_at"]:
                return row
        return None

    def update_application(self, params):
        (environment, name, description, app_type, image, spec, digest,
         secret_refs, app_id, version) = params
        row = self.applications.get(str(app_id))
        if not row or row["config_version"] != version or row["deleted_at"]:
            return []
        row.update({"environment": environment, "name": name, "description": description,
                    "app_type": app_type, "image": image, "spec": spec, "config_hash": digest,
                    "secret_refs": secret_refs, "config_version": version + 1,
                    "updated_at": datetime.now(timezone.utc)})
        return [copy.deepcopy(row)]

    def set_desired_state(self, params):
        state, app_id = params
        row = self.applications.get(str(app_id))
        if not row or row["deleted_at"]:
            return []
        row["desired_state"] = state
        row["config_version"] += 1
        return [copy.deepcopy(row)]

    def soft_delete(self, params):
        row = self.applications.get(str(params[0]))
        if not row or row["deleted_at"]:
            return []
        row["deleted_at"] = datetime.now(timezone.utc)
        row["desired_state"] = "REMOVED"
        row["config_version"] += 1
        return [copy.deepcopy(row)]


class ValidationTests(unittest.TestCase):
    def test_valid_application_is_normalized(self):
        app = validate_application(sample())
        self.assertEqual(app["name"], "checkout-api")
        self.assertEqual(app["spec"]["replicas"], 2)
        self.assertEqual(app["spec"]["secretRefs"]["DB_PASSWORD"], "env:CHECKOUT_DB_PASSWORD")
        self.assertEqual(app["spec"]["imageDigest"], None)
        self.assertEqual(app["spec"]["imageTag"], "1.4.2")

    def test_digest_is_preferred_and_parsed(self):
        app = validate_application(sample(image="registry.example.com/team/api@sha256:" + "a" * 64))
        self.assertEqual(app["spec"]["imageDigest"], "a" * 64)
        self.assertIsNone(app["spec"]["imageTag"])

    def test_plaintext_secret_name_is_rejected(self):
        with self.assertRaises(ValidationError) as ctx:
            validate_application(sample(spec={"environment": {"DB_PASSWORD": "hunter2"}}))
        self.assertTrue(any("secretRefs" in err for err in ctx.exception.errors))

    def test_invalid_configurations_are_rejected(self):
        cases = [
            sample(name="bad name"),
            sample(image="app; rm -rf /"),
            sample(spec={"replicas": 0}),
            sample(spec={"ports": [{"containerPort": 70000}]}),
            sample(spec={"volumes": [{"source": "../etc", "target": "/data"}]}),
            sample(spec={"placement": {"requiredNodeId": "vm1", "excludedNodeIds": ["vm1"]}}),
            sample(appType="STATEFUL", spec={"replicas": 3, "stateful": True}),
            sample(spec={"strategy": "rolling"}),
        ]
        for case in cases:
            with self.subTest(case=case), self.assertRaises(ValidationError):
                validate_application(case)

    def test_config_hash_is_stable_and_order_independent(self):
        app = validate_application(sample(spec={"labels": {"a": "1", "b": "2"}}))
        reordered = copy.deepcopy(app)
        reordered["spec"]["labels"] = {"b": "2", "a": "1"}
        self.assertEqual(config_hash(app["spec"]), config_hash(reordered["spec"]))
        changed = copy.deepcopy(app)
        changed["spec"]["replicas"] = 3
        self.assertNotEqual(config_hash(app["spec"]), config_hash(changed["spec"]))

    def test_redaction_removes_environment_values_and_secret_refs(self):
        app = validate_application(sample())
        public = redact_application(app)
        self.assertNotIn("environment", public["spec"])
        self.assertNotIn("secretRefs", public["spec"])
        self.assertEqual(public["spec"]["environmentKeys"], ["LOG_LEVEL"])
        self.assertEqual(public["spec"]["secretRefKeys"], ["DB_PASSWORD"])


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.conn = FakeConn()
        self.registry = apps.ApplicationRegistry(self.conn, "infra_registry")

    def test_register_and_get(self):
        created = self.registry.register(sample())
        self.assertTrue(uuid.UUID(created["appId"]))
        self.assertEqual(created["configVersion"], 1)
        fetched = self.registry.get(created["appId"])
        self.assertEqual(fetched["name"], "checkout-api")
        self.assertEqual(fetched["spec"]["secretRefs"]["DB_PASSWORD"], "env:CHECKOUT_DB_PASSWORD")

    def test_duplicate_identical_registration_is_idempotent(self):
        first = self.registry.register(sample(appId="checkout-api-01"))
        second = self.registry.register(sample(appId="checkout-api-01"))
        self.assertEqual(first["appId"], second["appId"])
        self.assertEqual(first["configVersion"], second["configVersion"])

    def test_duplicate_name_with_different_config_is_rejected(self):
        self.registry.register(sample(appId="checkout-api-01"))
        with self.assertRaises(apps.DuplicateApplication):
            self.registry.register(sample(appId="checkout-api-02", spec={"replicas": 5}))

    def test_update_bumps_version_and_guards_stale_version(self):
        created = self.registry.register(sample(appId="checkout-api-01"))
        updated = self.registry.update(created["appId"], {"spec": {"replicas": 3}},
                                       expected_config_version=1)
        self.assertEqual(updated["configVersion"], 2)
        self.assertEqual(updated["spec"]["replicas"], 3)
        with self.assertRaises(apps.ConfigVersionConflict):
            self.registry.update(created["appId"], {"spec": {"replicas": 4}},
                                 expected_config_version=1)

    def test_set_desired_state_and_soft_delete(self):
        created = self.registry.register(sample(appId="checkout-api-01"))
        stopped = self.registry.set_desired_state(created["appId"], "STOPPED")
        self.assertEqual(stopped["desiredState"], "STOPPED")
        removed = self.registry.soft_delete(created["appId"])
        self.assertEqual(removed["desiredState"], "REMOVED")
        self.assertIsNotNone(removed["deletedAt"])

    def test_placement_upsert_is_idempotent(self):
        created = self.registry.register(sample(appId="checkout-api-01"))
        first = self.registry.upsert_placement(created["appId"], 0, "vm_a",
                                               storage_owner_node_id="vm_a", portable=False)
        second = self.registry.upsert_placement(created["appId"], 0, "vm_b",
                                                actual_state="RUNNING")
        self.assertEqual(first["placementId"], second["placementId"])
        self.assertEqual(second["nodeId"], "vm_b")
        self.assertEqual(second["storageOwnerNodeId"], "vm_a")
        self.assertEqual(second["actualState"], "RUNNING")


if __name__ == "__main__":
    unittest.main()
