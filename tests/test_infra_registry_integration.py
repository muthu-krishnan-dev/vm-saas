#!/usr/bin/env python3
"""Optional DB integration tests for infra_registry.

SAFE BY DEFAULT:
- Skipped unless INFRA_REGISTRY_INTEGRATION_TEST=1.
- Requires NEON_REGISTRY_DATABASE_URL (or --db-url-env).
- Uses a disposable schema name (default: infra_registry_itest_<random>).
- Refuses to run against the real configured schema unless explicitly allowed.
- Drops only the disposable test schema on cleanup.

Never run against production data.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import psycopg
from psycopg import sql

import infra_inventory as inventory
import infra_registry as registry


def skip(msg: str) -> int:
    print(f"SKIP integration: {msg}")
    return 0


def fail(msg: str) -> int:
    print(f"FAIL integration: {msg}", file=sys.stderr)
    return 1


def run(cmd, env=None, cwd=ROOT, check=True):
    return subprocess.run(cmd, cwd=cwd, env=env, text=True, capture_output=True, check=check)


def assert_true(cond, msg):
    if not cond:
        raise AssertionError(msg)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db-url-env", default="NEON_REGISTRY_DATABASE_URL")
    parser.add_argument("--schema", default=None)
    parser.add_argument("--keep-schema", action="store_true")
    parser.add_argument("--allow-real-schema", action="store_true")
    args = parser.parse_args()

    if os.environ.get("INFRA_REGISTRY_INTEGRATION_TEST") != "1":
        return skip("set INFRA_REGISTRY_INTEGRATION_TEST=1 to run")

    db_url = os.environ.get(args.db_url_env)
    if not db_url:
        return skip(f"missing {args.db_url_env} (use a disposable test DB/schema; never production registry)")

    real_schema = os.environ.get("INFRA_REGISTRY_SCHEMA", registry.DEFAULT_SCHEMA)
    schema = args.schema or f"infra_registry_itest_{secrets.token_hex(4)}"
    schema = registry.schema_name(schema)
    if schema == real_schema and not args.allow_real_schema:
        return fail(f"refusing to run against real schema {schema!r}; pass --allow-real-schema only for an isolated disposable DB")

    tmp = Path(tempfile.mkdtemp(prefix="infra-registry-itest-"))
    out_dir = tmp / "generated"
    env = os.environ.copy()
    env[args.db_url_env] = db_url
    env["INFRA_REGISTRY_SCHEMA"] = schema
    conn = None
    try:
        conn = psycopg.connect(db_url, autocommit=False)
        with conn.cursor() as cur:
            cur.execute("SELECT current_database(), current_user")
            db_name, user = cur.fetchone()
        print(f"integration db={db_name} user={user} schema={schema}")

        with conn.cursor() as cur:
            cur.execute("SELECT has_database_privilege(current_user, current_database(), 'CREATE')")
            can_create = cur.fetchone()[0]
        if not can_create:
            return skip(f"DB role {user!r} cannot create a disposable schema; provide migration-capable test credentials via --db-url-env")

        # 1. migration / schema setup (requires schema create privileges; blocked on runtime-only role)
        applied = registry.apply_migrations(conn, schema)
        assert_true(isinstance(applied, list), "migrations should return list")
        applied2 = registry.apply_migrations(conn, schema)
        assert_true(applied2 == [], "second migration run should be idempotent")
        print("PASS migrations")

        # 2. register node
        node = {
            "nodeId": "itest_node1",
            "displayName": "itest-node1",
            "provider": "SSH",
            "environment": "PERSONAL",
            "enabled": True,
            "schedulingEligible": True,
            "maintenanceMode": False,
            "controllerEligible": True,
            "runtime": "DOCKER",
            "lifecycleState": "REGISTERED",
            "resources": {"cpuCores": 2, "memoryMb": 1024, "rootDiskGb": 10, "dataDiskGb": 5},
            "labels": {"role": "worker", "general": "true"},
            "capabilities": ["ANSIBLE_MANAGED", "CONTAINER_RUNTIME"],
            "connection": {
                "ansibleConnection": "ssh",
                "ansibleHost": "127.0.0.1",
                "ansiblePort": 2222,
                "ansibleUser": "itest",
                "privateKeyRef": "secrets/ssh/automation_ed25519",
            },
            "metadata": {"source": "integration-test"},
        }
        created = registry.register_node(conn, schema, node)
        assert_true(created["nodeId"] == "itest_node1", "node id mismatch")
        print("PASS register")

        # 3. persistence
        fetched = registry.get_node(conn, schema, "itest_node1")
        assert_true(fetched is not None, "node not persisted")
        assert_true(fetched["connection"]["ansibleHost"] == "127.0.0.1", "connection not persisted")
        assert_true(fetched["labels"]["role"] == "worker", "labels not persisted")
        print("PASS persistence")

        # 4. duplicate registration is idempotent update
        dup = registry.register_node(conn, schema, dict(node, displayName="itest-node1-updated"))
        fetched2 = registry.get_node(conn, schema, "itest_node1")
        assert_true(fetched2["displayName"] == "itest-node1-updated", "duplicate register did not update")
        print("PASS duplicate registration")

        # 5. update
        updated = registry.update_node(conn, schema, "itest_node1", {"displayName": "itest-node1-v2", "resources": {"memoryMb": 2048}})
        assert_true(updated["displayName"] == "itest-node1-v2", "display name not updated")
        assert_true(updated["resources"]["memoryMb"] == 2048, "memory not updated")
        print("PASS update")

        # 6. disable/enable
        disabled = registry.disable_node(conn, schema, "itest_node1")
        assert_true(disabled["enabled"] is False, "node not disabled")
        enabled = registry.enable_node(conn, schema, "itest_node1")
        assert_true(enabled["enabled"] is True, "node not enabled")
        print("PASS disable/enable")

        # 7. maintenance transition
        maint = registry.maintenance_node(conn, schema, "itest_node1")
        assert_true(maint["maintenanceMode"] is True, "maintenance not set")
        assert_true(maint["schedulingEligible"] is False, "maintenance should not be scheduling eligible")
        undrain = registry.undrain_node(conn, schema, "itest_node1")
        assert_true(undrain["maintenanceMode"] is False, "undrain did not clear maintenance")
        print("PASS maintenance")

        # 8. deregister
        dereg = registry.deregister_node(conn, schema, "itest_node1")
        assert_true(dereg["lifecycleState"] == "DEREGISTERED", "not deregistered")
        restored = registry.restore_node(conn, schema, "itest_node1")
        assert_true(restored["lifecycleState"] == "REGISTERED", "not restored")
        print("PASS deregister/restore")

        # 8b. re-register restores a deregistered node only when requested
        registry.deregister_node(conn, schema, "itest_node1")
        assert_true(registry.get_node(conn, schema, "itest_node1", include_deleted=False) is None,
                    "deregistered node should be hidden")
        registry.register_node(conn, schema, node, restore_deleted=True)
        revived = registry.get_node(conn, schema, "itest_node1")
        assert_true(revived is not None and not revived.get("deletedAt"), "re-register did not restore deleted node")
        print("PASS re-register restores deregistered")

        # 8c. hard purge removes the row and cascaded children
        node2 = dict(node, nodeId="itest_node2")
        registry.register_node(conn, schema, node2)
        purged = registry.delete_node(conn, schema, "itest_node2")
        assert_true(purged["purged"] is True, "purge result not marked purged")
        assert_true(registry.get_node(conn, schema, "itest_node2", include_deleted=True) is None,
                    "purged node still present")
        print("PASS hard purge")

        # 9. inventory generation
        data = inventory.build_inventory([registry.get_node(conn, schema, "itest_node1")], schema)
        errors = inventory.validate_inventory_data(data)
        assert_true(not errors, f"inventory invalid: {errors}")
        print("PASS inventory generation")

        # 10. inventory synchronization
        sync = inventory.sync_inventory(conn, schema, out_dir, source="integration-test", note="first", validate=False)
        assert_true(sync["ok"], "sync failed")
        assert_true(sync["version"] >= 1, "missing version")
        assert_true((out_dir / "hosts.yml").exists(), "hosts.yml missing")
        assert_true((out_dir / "hosts.json").exists(), "hosts.json missing")
        print("PASS inventory sync")

        # 11. version change
        registry.update_node(conn, schema, "itest_node1", {"displayName": "itest-node1-v3"})
        sync2 = inventory.sync_inventory(conn, schema, out_dir, source="integration-test", note="second", validate=False)
        assert_true(sync2["version"] > sync["version"], "version did not increment")
        print("PASS version change")

        # 12. outbox processing
        status = inventory.inventory_status(conn, schema, out_dir)
        outbox = status.get("outbox", {})
        assert_true(outbox.get("pending", 0) == 0, f"pending outbox remains: {outbox}")
        assert_true(outbox.get("failed", 0) == 0, f"failed outbox remains: {outbox}")
        print("PASS outbox processing")

        # 12b. pull to a second (standby) output dir converges to the same inventory
        out_dir2 = Path(tempfile.mkdtemp(prefix="infra-itest-pull-"))
        try:
            pulled = inventory.pull_inventory(conn, schema, out_dir2, source="integration-test", validate=False)
            assert_true(pulled["ok"], "pull failed")
            assert_true((out_dir2 / "hosts.yml").exists(), "pulled hosts.yml missing")
            fresh2 = inventory.inventory_freshness(conn, schema, out_dir2)
            assert_true(fresh2["in_sync"], f"second runner dir not in sync after pull: {fresh2}")
            print("PASS inventory pull (second runner)")
        finally:
            shutil.rmtree(out_dir2, ignore_errors=True)

        # 13. failed synchronization and retry / 14. last-known-good preserved
        last_good = (out_dir / "hosts.yml").read_text(encoding="utf-8")
        # Force an invalid node directly to cause sync failure, then repair.
        # (Deleting the connection row: an empty-host UPDATE is rejected by the
        # node_connections_host CHECK constraint, so it cannot be used here.)
        conn_cols = ("connection_type", "ansible_connection", "ansible_host", "ansible_port",
                     "ansible_user", "provider", "private_key_ref", "known_hosts_ref",
                     "host_key_policy", "extra_vars")
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    sql.SQL("SELECT {} FROM {}.node_connections WHERE node_id = %s").format(
                        sql.SQL(", ").join(map(sql.Identifier, conn_cols)), sql.Identifier(schema)),
                    ("itest_node1",),
                )
                saved_conn = cur.fetchone()
                assert_true(saved_conn is not None, "connection row missing before step 13")
                cur.execute(
                    sql.SQL("DELETE FROM {}.node_connections WHERE node_id = %s").format(sql.Identifier(schema)),
                    ("itest_node1",),
                )
        try:
            inventory.sync_inventory(conn, schema, out_dir, source="integration-test", note="bad", validate=False)
            raise AssertionError("expected sync failure")
        except Exception:
            pass
        after_bad = (out_dir / "hosts.yml").read_text(encoding="utf-8")
        assert_true(after_bad == last_good, "last-known-good inventory changed on failed sync")
        # repair
        from psycopg.types.json import Jsonb
        insert_vals = tuple(Jsonb(v) if isinstance(v, (dict, list)) else v for v in saved_conn)
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    sql.SQL("INSERT INTO {}.node_connections (node_id, {}) VALUES (%s, {})").format(
                        sql.Identifier(schema),
                        sql.SQL(", ").join(map(sql.Identifier, conn_cols)),
                        sql.SQL(", ").join(sql.Placeholder() for _ in conn_cols),
                    ),
                    ("itest_node1", *insert_vals),
                )
        sync3 = inventory.sync_inventory(conn, schema, out_dir, source="integration-test", note="repaired", validate=False)
        assert_true(sync3["ok"], "retry sync failed")
        print("PASS failed sync preserves last-known-good and retry works")

        # cleanup
        if not args.keep_schema:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
            print("PASS cleanup")
        else:
            print(f"NOTE schema kept: {schema}")

        print("PASS infra registry integration")
        return 0
    except Exception as exc:
        try:
            if conn and not conn.closed:
                conn.rollback()
        except Exception:
            pass
        print(f"FAIL integration: {exc}", file=sys.stderr)
        return 1
    finally:
        try:
            if conn and not conn.closed:
                if not args.keep_schema:
                    try:
                        with conn.transaction():
                            with conn.cursor() as cur:
                                cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
                    except Exception:
                        pass
                conn.close()
        except Exception:
            pass
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
