#!/usr/bin/env python3
"""Database-backed infrastructure registry for Phase B."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SCHEMA = os.environ.get("INFRA_REGISTRY_SCHEMA", "infra_registry")
DEFAULT_DB_URL_ENV = os.environ.get("INFRA_REGISTRY_DB_URL_ENV", "NEON_REGISTRY_DATABASE_URL")
MIGRATIONS_DIR = ROOT / "db" / "migrations"
SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
NODE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

NODE_STATES = {
    "REGISTERED", "AVAILABLE", "BUSY", "DRAINING", "MAINTENANCE",
    "SLEEPING", "SUSPECT", "UNAVAILABLE", "DISABLED", "DEREGISTERED",
}

VALID_TRANSITIONS = {
    "REGISTERED": {"AVAILABLE", "DISABLED", "MAINTENANCE", "DEREGISTERED"},
    "AVAILABLE": {"BUSY", "DRAINING", "MAINTENANCE", "DISABLED", "SUSPECT", "DEREGISTERED"},
    "BUSY": {"AVAILABLE", "DRAINING", "MAINTENANCE", "SUSPECT", "DISABLED", "DEREGISTERED"},
    "DRAINING": {"AVAILABLE", "MAINTENANCE", "DISABLED", "DEREGISTERED"},
    "MAINTENANCE": {"REGISTERED", "AVAILABLE", "DISABLED", "DEREGISTERED"},
    "SLEEPING": {"AVAILABLE", "SUSPECT", "DISABLED", "DEREGISTERED"},
    "SUSPECT": {"AVAILABLE", "UNAVAILABLE", "DISABLED", "DEREGISTERED"},
    "UNAVAILABLE": {"SUSPECT", "DISABLED", "DEREGISTERED"},
    "DISABLED": {"REGISTERED", "AVAILABLE", "MAINTENANCE", "DEREGISTERED"},
    "DEREGISTERED": {"REGISTERED"},
}

INITIAL_STATE = "REGISTERED"
TERMINAL_STATES = {"DEREGISTERED"}


def validate_transition(current: str, target: str) -> None:
    if current == target:
        return
    allowed = VALID_TRANSITIONS.get(current, set())
    if target not in allowed:
        raise RegistryError(
            f"invalid lifecycle transition: {current} -> {target} "
            f"(allowed: {sorted(allowed)})"
        )


def get_valid_transitions(state: str) -> list[str]:
    state = state.upper()
    if state not in VALID_TRANSITIONS:
        return []
    return sorted(VALID_TRANSITIONS.get(state, set()))


def get_state_machine() -> dict[str, list[str]]:
    return {k: sorted(v) for k, v in VALID_TRANSITIONS.items()}


class RegistryError(RuntimeError):
    pass


class DuplicateNode(RegistryError):
    pass


class MigrationError(RegistryError):
    pass


def schema_name(value: str | None = None) -> str:
    name = DEFAULT_SCHEMA if value is None else value
    if not SCHEMA_RE.fullmatch(name):
        raise RegistryError(f"invalid schema name: {name!r}")
    return name


def database_url(db_url_env: str = DEFAULT_DB_URL_ENV, url: str | None = None) -> str:
    if url:
        return url
    value = os.environ.get(db_url_env)
    if not value:
        raise RegistryError(f"missing env {db_url_env}")
    return value


def connect(db_url_env: str = DEFAULT_DB_URL_ENV, url: str | None = None) -> psycopg.Connection:
    return psycopg.connect(database_url(db_url_env, url), autocommit=False)


def iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.timezone.utc)
        return value.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    return str(value)


def _file_checksum(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def apply_migrations(
    conn: psycopg.Connection,
    schema: str = DEFAULT_SCHEMA,
    migrations_dir: Path | str = MIGRATIONS_DIR,
    dry_run: bool = False,
) -> list[str]:
    s = schema_name(schema)
    directory = Path(migrations_dir)
    if not directory.is_dir():
        raise MigrationError(f"missing migrations directory: {directory}")

    if not dry_run:
        with conn.cursor() as cur:
            cur.execute(f"CREATE SCHEMA IF NOT EXISTS {s}")
            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {s}.schema_migrations (
                    version text PRIMARY KEY,
                    checksum text NOT NULL,
                    applied_at timestamptz NOT NULL DEFAULT now()
                )
                """
            )
        conn.commit()

    applied: list[str] = []
    for path in sorted(directory.glob("*.sql")):
        version = path.name
        checksum = _file_checksum(path)
        existing = None
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass(%s)", (f"{s}.schema_migrations",))
            if cur.fetchone()[0] is not None:
                cur.execute(f"SELECT checksum FROM {s}.schema_migrations WHERE version = %s", (version,))
                existing = cur.fetchone()
        if existing:
            if existing[0] != checksum:
                raise MigrationError(f"checksum mismatch for {version}")
            continue
        if dry_run:
            applied.append(version)
            continue
        sql_text = path.read_text(encoding="utf-8").replace("{{schema}}", s)
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(sql_text)
                cur.execute(
                    f"INSERT INTO {s}.schema_migrations (version, checksum) VALUES (%s, %s)",
                    (version, checksum),
                )
        applied.append(version)
    return applied


def _node_fields(data: dict) -> dict:
    resources = data.get("resources") or {}
    if not isinstance(resources, dict):
        raise RegistryError("resources must be a mapping")
    metadata = data.get("metadata") or {}
    if not isinstance(metadata, dict):
        raise RegistryError("metadata must be a mapping")
    return {
        "node_id": data.get("nodeId") or data.get("node_id") or data.get("name"),
        "display_name": data.get("displayName") or data.get("display_name") or data.get("name"),
        "provider": data.get("provider") or "SSH",
        "region": data.get("region"),
        "environment": data.get("environment") or "PERSONAL",
        "enabled": bool(data.get("enabled", True)),
        "scheduling_eligible": bool(data.get("schedulingEligible", data.get("scheduling_eligible", True))),
        "maintenance_mode": bool(data.get("maintenanceMode", data.get("maintenance_mode", False))),
        "controller_eligible": bool(data.get("controllerEligible", data.get("controller_eligible", False))),
        "runtime": str(data.get("runtime") or "DOCKER").upper(),
        "lifecycle_state": str(data.get("lifecycleState") or data.get("lifecycle_state") or "REGISTERED").upper(),
        "cpu_cores": resources.get("cpuCores", resources.get("cpu_cores", data.get("cpuCores", data.get("cpu_cores")))),
        "memory_mb": resources.get("memoryMb", resources.get("memory_mb", data.get("memoryMb", data.get("memory_mb")))),
        "root_disk_gb": resources.get("rootDiskGb", resources.get("root_disk_gb", data.get("rootDiskGb", data.get("root_disk_gb")))),
        "data_disk_gb": resources.get("dataDiskGb", resources.get("data_disk_gb", data.get("dataDiskGb", data.get("data_disk_gb")))),
        "metadata": metadata,
    }


def _connection_fields(data: dict | None, node_id: str) -> dict:
    c = data or {}

    def pick(*names):
        for name in names:
            if name in c and c[name] is not None:
                return c[name]
        return None

    host = pick("ansibleHost", "ansible_host", "host")
    user = pick("ansibleUser", "ansible_user", "user")
    if not host:
        raise RegistryError(f"node {node_id}: missing connection ansible_host")
    if not user:
        raise RegistryError(f"node {node_id}: missing connection ansible_user")
    try:
        port = int(pick("ansiblePort", "ansible_port", "port") or 22)
    except (TypeError, ValueError) as exc:
        raise RegistryError(f"node {node_id}: invalid ansible_port") from exc
    if not (1 <= port <= 65535):
        raise RegistryError(f"node {node_id}: ansible_port out of range")
    return {
        "connection_type": str(pick("connectionType", "connection_type") or "SSH"),
        "ansible_connection": str(pick("ansibleConnection", "ansible_connection") or "ssh"),
        "ansible_host": str(host),
        "ansible_port": port,
        "ansible_user": str(user),
        "provider": pick("provider"),
        "private_key_ref": pick("privateKeyRef", "private_key_ref"),
        "known_hosts_ref": pick("knownHostsRef", "known_hosts_ref"),
        "host_key_policy": str(pick("hostKeyPolicy", "host_key_policy") or "accept-new"),
        "extra_vars": pick("extraVars", "extra_vars") or {},
    }


def _validate_node_id(node_id: str) -> str:
    if not node_id or not NODE_ID_RE.fullmatch(str(node_id)):
        raise RegistryError(f"invalid node id: {node_id!r}")
    return str(node_id)


def _labels_dict(labels: Any) -> dict[str, str]:
    if labels is None:
        return {}
    if isinstance(labels, dict):
        out = {str(k).strip(): str(v) for k, v in labels.items()}
    elif isinstance(labels, (list, tuple)):
        out = {}
        for item in labels:
            text = str(item)
            if "=" in text:
                k, v = text.split("=", 1)
            else:
                k, v = text, "true"
            out[k.strip()] = v.strip()
    else:
        raise RegistryError("labels must be a mapping or list of key=value")
    for key in out:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", key):
            raise RegistryError(f"invalid label key: {key!r}")
    return out


def _capabilities_list(capabilities: Any) -> list[str]:
    if capabilities is None:
        return []
    if isinstance(capabilities, str):
        return [capabilities]
    return sorted({str(item) for item in capabilities if str(item).strip()})


def _get_row(conn: psycopg.Connection, s: str, node_id: str, include_deleted: bool = True) -> dict | None:
    where = "node_id = %s"
    if not include_deleted:
        where += " AND deleted_at IS NULL"
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(f"SELECT * FROM {s}.infrastructure_nodes WHERE {where}", (node_id,))
        return cur.fetchone()


def _get_connection(conn: psycopg.Connection, s: str, node_id: str) -> dict | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(f"SELECT * FROM {s}.node_connections WHERE node_id = %s", (node_id,))
        return cur.fetchone()


def _get_labels(conn: psycopg.Connection, s: str, node_id: str) -> dict[str, str]:
    with conn.cursor() as cur:
        cur.execute(f"SELECT key, value FROM {s}.node_labels WHERE node_id = %s ORDER BY key", (node_id,))
        return dict(cur.fetchall())


def _get_capabilities(conn: psycopg.Connection, s: str, node_id: str) -> list[str]:
    with conn.cursor() as cur:
        cur.execute(f"SELECT capability FROM {s}.node_capabilities WHERE node_id = %s ORDER BY capability", (node_id,))
        return [row[0] for row in cur.fetchall()]


def node_to_dict(conn: psycopg.Connection, s: str, row: dict) -> dict:
    node_id = row["node_id"]
    conn_row = _get_connection(conn, s, node_id) or {}
    labels = _get_labels(conn, s, node_id)
    capabilities = _get_capabilities(conn, s, node_id)
    connection = {
        "connectionType": conn_row.get("connection_type"),
        "ansibleConnection": conn_row.get("ansible_connection"),
        "ansibleHost": conn_row.get("ansible_host"),
        "ansiblePort": conn_row.get("ansible_port"),
        "ansibleUser": conn_row.get("ansible_user"),
        "provider": conn_row.get("provider"),
        "privateKeyRef": conn_row.get("private_key_ref"),
        "knownHostsRef": conn_row.get("known_hosts_ref"),
        "hostKeyPolicy": conn_row.get("host_key_policy"),
        "extraVars": conn_row.get("extra_vars") or {},
    }
    observed = {
        "enabled": row["enabled"],
        "schedulingEligible": row["scheduling_eligible"],
        "maintenanceMode": row["maintenance_mode"],
        "controllerEligible": row["controller_eligible"],
        "runtime": row["runtime"],
        "lifecycleState": row["lifecycle_state"],
        "cpuCores": row["cpu_cores"],
        "memoryMb": row["memory_mb"],
        "rootDiskGb": float(row["root_disk_gb"]) if row["root_disk_gb"] is not None else None,
        "dataDiskGb": float(row["data_disk_gb"]) if row["data_disk_gb"] is not None else None,
    }
    desired = {
        "enabled": row.get("desired_enabled"),
        "schedulingEligible": row.get("desired_scheduling_eligible"),
        "maintenanceMode": row.get("desired_maintenance_mode"),
        "controllerEligible": row.get("desired_controller_eligible"),
        "runtime": row.get("desired_runtime"),
        "lifecycleState": row.get("desired_lifecycle_state"),
        "cpuCores": row.get("desired_cpu_cores"),
        "memoryMb": row.get("desired_memory_mb"),
        "rootDiskGb": float(row["desired_root_disk_gb"]) if row.get("desired_root_disk_gb") is not None else None,
        "dataDiskGb": float(row["desired_data_disk_gb"]) if row.get("desired_data_disk_gb") is not None else None,
    }
    desired = {k: v for k, v in desired.items() if v is not None}
    drift = {k: {"observed": observed[k], "desired": desired[k]} for k in observed if k in desired and observed[k] != desired[k]}
    return {
        "nodeId": node_id,
        "displayName": row["display_name"],
        "provider": row["provider"],
        "region": row["region"],
        "environment": row["environment"],
        "enabled": row["enabled"],
        "schedulingEligible": row["scheduling_eligible"],
        "maintenanceMode": row["maintenance_mode"],
        "controllerEligible": row["controller_eligible"],
        "runtime": row["runtime"],
        "lifecycleState": row["lifecycle_state"],
        "capabilities": capabilities,
        "labels": labels,
        "resources": {
            "cpuCores": row["cpu_cores"],
            "memoryMb": row["memory_mb"],
            "rootDiskGb": float(row["root_disk_gb"]) if row["root_disk_gb"] is not None else None,
            "dataDiskGb": float(row["data_disk_gb"]) if row["data_disk_gb"] is not None else None,
        },
        "metadata": row["metadata"] or {},
        "configVersion": row["config_version"],
        "connection": connection,
        "desired": desired,
        "drift": drift,
        "createdAt": iso(row["created_at"]),
        "updatedAt": iso(row["updated_at"]),
        "deletedAt": iso(row["deleted_at"]),
    }


def get_node(conn: psycopg.Connection, schema: str, node_id: str, include_deleted: bool = True) -> dict | None:
    s = schema_name(schema)
    row = _get_row(conn, s, node_id, include_deleted=include_deleted)
    return node_to_dict(conn, s, row) if row else None


def list_nodes(
    conn: psycopg.Connection,
    schema: str,
    include_deleted: bool = False,
    enabled: bool | None = None,
    environment: str | None = None,
    runtime: str | None = None,
) -> list[dict]:
    s = schema_name(schema)
    clauses = []
    params: list[Any] = []
    if not include_deleted:
        clauses.append("deleted_at IS NULL")
    if enabled is not None:
        clauses.append("enabled = %s")
        params.append(enabled)
    if environment is not None:
        clauses.append("environment = %s")
        params.append(environment)
    if runtime is not None:
        clauses.append("runtime = %s")
        params.append(runtime.upper())
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(f"SELECT * FROM {s}.infrastructure_nodes{where} ORDER BY node_id", params)
        rows = cur.fetchall()
    return [node_to_dict(conn, s, row) for row in rows]


def _insert_event(conn: psycopg.Connection, s: str, node_id: str, event: str, detail: dict | None = None) -> None:
    with conn.cursor() as cur:
        cur.execute(
            f"INSERT INTO {s}.node_registration_events (node_id, event, detail) VALUES (%s, %s, %s::jsonb)",
            (node_id, event, json.dumps(detail or {})),
        )


def _record_state(conn: psycopg.Connection, s: str, node_id: str, previous: str | None, new: str, reason: str | None) -> None:
    with conn.cursor() as cur:
        cur.execute(
            f"""
            INSERT INTO {s}.node_state_history (node_id, previous_state, new_state, reason)
            VALUES (%s, %s, %s, %s)
            """,
            (node_id, previous, new, reason),
        )


def _upsert_connection(conn: psycopg.Connection, s: str, node_id: str, c: dict) -> None:
    with conn.cursor() as cur:
        cur.execute(
            f"""
            INSERT INTO {s}.node_connections
              (node_id, connection_type, ansible_connection, ansible_host, ansible_port,
               ansible_user, provider, private_key_ref, known_hosts_ref, host_key_policy, extra_vars)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (node_id) DO UPDATE SET
              connection_type = EXCLUDED.connection_type,
              ansible_connection = EXCLUDED.ansible_connection,
              ansible_host = EXCLUDED.ansible_host,
              ansible_port = EXCLUDED.ansible_port,
              ansible_user = EXCLUDED.ansible_user,
              provider = EXCLUDED.provider,
              private_key_ref = EXCLUDED.private_key_ref,
              known_hosts_ref = EXCLUDED.known_hosts_ref,
              host_key_policy = EXCLUDED.host_key_policy,
              extra_vars = EXCLUDED.extra_vars,
              updated_at = now()
            """,
            (
                node_id, c["connection_type"], c["ansible_connection"], c["ansible_host"],
                c["ansible_port"], c["ansible_user"], c["provider"],
                c["private_key_ref"], c["known_hosts_ref"], c["host_key_policy"],
                json.dumps(c["extra_vars"]),
            ),
        )


def _replace_labels(conn: psycopg.Connection, s: str, node_id: str, labels: dict[str, str]) -> None:
    with conn.cursor() as cur:
        cur.execute(f"DELETE FROM {s}.node_labels WHERE node_id = %s", (node_id,))
        if labels:
            cur.executemany(
                f"INSERT INTO {s}.node_labels (node_id, key, value) VALUES (%s, %s, %s)",
                [(node_id, k, v) for k, v in sorted(labels.items())],
            )


def _replace_capabilities(conn: psycopg.Connection, s: str, node_id: str, capabilities: list[str]) -> None:
    with conn.cursor() as cur:
        cur.execute(f"DELETE FROM {s}.node_capabilities WHERE node_id = %s", (node_id,))
        if capabilities:
            cur.executemany(
                f"INSERT INTO {s}.node_capabilities (node_id, capability) VALUES (%s, %s)",
                [(node_id, cap) for cap in capabilities],
            )


def register_node(conn: psycopg.Connection, schema: str, data: dict, update_existing: bool = True,
                  restore_deleted: bool = False) -> dict:
    s = schema_name(schema)
    fields = _node_fields(data)
    node_id = _validate_node_id(fields["node_id"])
    if not fields["display_name"]:
        fields["display_name"] = node_id
    if fields["lifecycle_state"] not in NODE_STATES:
        raise RegistryError(f"invalid lifecycle state: {fields['lifecycle_state']}")
    connection = _connection_fields(data.get("connection"), node_id)
    labels = _labels_dict(data.get("labels"))
    capabilities = _capabilities_list(data.get("capabilities"))
    metadata = fields["metadata"]
    metadata.setdefault("source", "infra-cli")

    with conn.transaction():
        existing = _get_row(conn, s, node_id)
        if existing and not update_existing:
            raise DuplicateNode(f"node already exists: {node_id}")
        if existing:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    UPDATE {s}.infrastructure_nodes SET
                      display_name = %s, provider = %s, region = %s, environment = %s,
                      enabled = %s, scheduling_eligible = %s, maintenance_mode = %s,
                      controller_eligible = %s, runtime = %s, lifecycle_state = %s,
                      cpu_cores = %s, memory_mb = %s, root_disk_gb = %s, data_disk_gb = %s,
                      metadata = %s::jsonb,
                      deleted_at = CASE WHEN %s THEN NULL ELSE deleted_at END
                    WHERE node_id = %s
                    """,
                    (
                        fields["display_name"], fields["provider"], fields["region"], fields["environment"],
                        fields["enabled"], fields["scheduling_eligible"], fields["maintenance_mode"],
                        fields["controller_eligible"], fields["runtime"], fields["lifecycle_state"],
                        fields["cpu_cores"], fields["memory_mb"], fields["root_disk_gb"], fields["data_disk_gb"],
                        json.dumps(metadata), restore_deleted, node_id,
                    ),
                )
            event = "update"
        else:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    INSERT INTO {s}.infrastructure_nodes
                      (node_id, display_name, provider, region, environment, enabled,
                       scheduling_eligible, maintenance_mode, controller_eligible, runtime,
                       lifecycle_state, cpu_cores, memory_mb, root_disk_gb, data_disk_gb, metadata)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                    """,
                    (
                        node_id, fields["display_name"], fields["provider"], fields["region"],
                        fields["environment"], fields["enabled"], fields["scheduling_eligible"],
                        fields["maintenance_mode"], fields["controller_eligible"], fields["runtime"],
                        fields["lifecycle_state"], fields["cpu_cores"], fields["memory_mb"],
                        fields["root_disk_gb"], fields["data_disk_gb"], json.dumps(metadata),
                    ),
                )
            event = "register"
        _upsert_connection(conn, s, node_id, connection)
        _replace_labels(conn, s, node_id, labels)
        _replace_capabilities(conn, s, node_id, capabilities)
        _insert_event(conn, s, node_id, event, {"update_existing": update_existing, "metadata": metadata})
    result = get_node(conn, s, node_id)
    result["_created"] = not bool(existing)
    return result


NODE_UPDATE_MAP = {
    "displayName": "display_name",
    "display_name": "display_name",
    "provider": "provider",
    "region": "region",
    "environment": "environment",
    "enabled": "enabled",
    "schedulingEligible": "scheduling_eligible",
    "scheduling_eligible": "scheduling_eligible",
    "maintenanceMode": "maintenance_mode",
    "maintenance_mode": "maintenance_mode",
    "controllerEligible": "controller_eligible",
    "controller_eligible": "controller_eligible",
    "runtime": "runtime",
    "lifecycleState": "lifecycle_state",
    "lifecycle_state": "lifecycle_state",
    "cpuCores": "cpu_cores",
    "cpu_cores": "cpu_cores",
    "memoryMb": "memory_mb",
    "memory_mb": "memory_mb",
    "rootDiskGb": "root_disk_gb",
    "root_disk_gb": "root_disk_gb",
    "dataDiskGb": "data_disk_gb",
    "data_disk_gb": "data_disk_gb",
    "metadata": "metadata",
}


def update_node(conn: psycopg.Connection, schema: str, node_id: str, patch: dict) -> dict:
    s = schema_name(schema)
    node_id = _validate_node_id(node_id)
    values = {}
    for key, value in patch.items():
        if key in ("labels", "capabilities", "connection", "resources"):
            continue
        col = NODE_UPDATE_MAP.get(key)
        if col:
            values[col] = value
    resources = patch.get("resources") or {}
    for key, col in (("cpuCores", "cpu_cores"), ("memoryMb", "memory_mb"),
                     ("rootDiskGb", "root_disk_gb"), ("dataDiskGb", "data_disk_gb")):
        if key in resources:
            values[col] = resources[key]
    if "lifecycle_state" in values:
        values["lifecycle_state"] = str(values["lifecycle_state"]).upper()
        if values["lifecycle_state"] not in NODE_STATES:
            raise RegistryError(f"invalid lifecycle state: {values['lifecycle_state']}")
    if "runtime" in values:
        values["runtime"] = str(values["runtime"]).upper()
    if not values and not any(k in patch for k in ("labels", "capabilities", "connection")):
        raise RegistryError("no update fields supplied")

    with conn.transaction():
        old = _get_row(conn, s, node_id, include_deleted=True)
        if not old:
            raise RegistryError(f"node not found: {node_id}")
        if values:
            assignments = []
            params = []
            for col, value in values.items():
                if col == "metadata":
                    assignments.append(f"{col} = %s::jsonb")
                    params.append(json.dumps(value or {}))
                else:
                    assignments.append(f"{col} = %s")
                    params.append(value)
            params.append(node_id)
            with conn.cursor() as cur:
                cur.execute(
                    f"UPDATE {s}.infrastructure_nodes SET {', '.join(assignments)} WHERE node_id = %s",
                    params,
                )
        if "connection" in patch:
            _upsert_connection(conn, s, node_id, _connection_fields(patch["connection"], node_id))
        if "labels" in patch:
            _replace_labels(conn, s, node_id, _labels_dict(patch["labels"]))
        if "capabilities" in patch:
            _replace_capabilities(conn, s, node_id, _capabilities_list(patch["capabilities"]))
        new_state = str(values.get("lifecycle_state", old["lifecycle_state"])).upper()
        if new_state != old["lifecycle_state"]:
            _record_state(conn, s, node_id, old["lifecycle_state"], new_state, patch.get("reason"))
        _insert_event(conn, s, node_id, "update", {"fields": sorted(values), "labels": "labels" in patch,
                                                   "capabilities": "capabilities" in patch,
                                                   "connection": "connection" in patch})
    return get_node(conn, s, node_id)


def _transition(conn: psycopg.Connection, schema: str, node_id: str, state: str,
                enabled: bool, scheduling: bool, maintenance: bool, reason: str) -> dict:
    s = schema_name(schema)
    node_id = _validate_node_id(node_id)
    old = _get_row(conn, s, node_id, include_deleted=True)
    if not old:
        raise RegistryError(f"node not found: {node_id}")
    current_state = old["lifecycle_state"]
    validate_transition(current_state, state)
    return update_node(conn, schema, node_id, {
        "lifecycleState": state,
        "enabled": enabled,
        "schedulingEligible": scheduling,
        "maintenanceMode": maintenance,
        "reason": reason,
    })


def enable_node(conn: psycopg.Connection, schema: str, node_id: str) -> dict:
    s = schema_name(schema)
    node_id = _validate_node_id(node_id)
    if _get_row(conn, s, node_id, include_deleted=True) is None:
        raise RegistryError(f"node not found: {node_id}")
    if _get_row(conn, s, node_id, include_deleted=False) is None:
        raise RegistryError(f"node is deregistered; use restore first: {node_id}")
    return _transition(conn, schema, node_id, "REGISTERED", True, True, False, "enable")


def disable_node(conn: psycopg.Connection, schema: str, node_id: str) -> dict:
    return _transition(conn, schema, node_id, "DISABLED", False, False, False, "disable")


def drain_node(conn: psycopg.Connection, schema: str, node_id: str) -> dict:
    return _transition(conn, schema, node_id, "DRAINING", True, False, False, "drain")


def undrain_node(conn: psycopg.Connection, schema: str, node_id: str) -> dict:
    return _transition(conn, schema, node_id, "AVAILABLE", True, True, False, "undrain")


def maintenance_node(conn: psycopg.Connection, schema: str, node_id: str) -> dict:
    return _transition(conn, schema, node_id, "MAINTENANCE", True, False, True, "maintenance")


def enter_maintenance(conn: psycopg.Connection, schema: str, node_id: str) -> dict:
    return _transition(conn, schema, node_id, "MAINTENANCE", True, False, True, "maintenance")


def exit_maintenance(conn: psycopg.Connection, schema: str, node_id: str) -> dict:
    return _transition(conn, schema, node_id, "REGISTERED", True, True, False, "exit-maintenance")


def set_available(conn: psycopg.Connection, schema: str, node_id: str) -> dict:
    return _transition(conn, schema, node_id, "AVAILABLE", True, True, False, "set-available")


def set_busy(conn: psycopg.Connection, schema: str, node_id: str) -> dict:
    return _transition(conn, schema, node_id, "BUSY", True, False, False, "set-busy")


def set_sleeping(conn: psycopg.Connection, schema: str, node_id: str) -> dict:
    return _transition(conn, schema, node_id, "SLEEPING", True, False, False, "set-sleeping")


def set_suspect(conn: psycopg.Connection, schema: str, node_id: str) -> dict:
    return _transition(conn, schema, node_id, "SUSPECT", True, False, False, "set-suspect")


def set_unavailable(conn: psycopg.Connection, schema: str, node_id: str) -> dict:
    return _transition(conn, schema, node_id, "UNAVAILABLE", False, False, False, "set-unavailable")


def deregister_node(conn: psycopg.Connection, schema: str, node_id: str) -> dict:
    s = schema_name(schema)
    node_id = _validate_node_id(node_id)
    with conn.transaction():
        old = _get_row(conn, s, node_id)
        if not old:
            raise RegistryError(f"node not found: {node_id}")
        with conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE {s}.infrastructure_nodes
                   SET deleted_at = now(), enabled = false, scheduling_eligible = false,
                       maintenance_mode = false, lifecycle_state = 'DEREGISTERED'
                 WHERE node_id = %s
                """,
                (node_id,),
            )
        if old["lifecycle_state"] != "DEREGISTERED":
            _record_state(conn, s, node_id, old["lifecycle_state"], "DEREGISTERED", "deregister")
        _insert_event(conn, s, node_id, "deregister", {})
    return get_node(conn, s, node_id)


def delete_node(conn: psycopg.Connection, schema: str, node_id: str) -> dict:
    """Hard-purge a node row and all cascaded children.

    Irreversible: unlike deregister (soft delete, restorable), the node,
    labels, capabilities, connection, state history, and events are removed.
    The DELETE trigger on infrastructure_nodes still enqueues an inventory
    outbox entry, so the next inventory sync/pull drops the host everywhere.
    The provider VM itself is never touched.
    """
    s = schema_name(schema)
    node_id = _validate_node_id(node_id)
    with conn.transaction():
        old = _get_row(conn, s, node_id, include_deleted=True)
        if old is None:
            raise RegistryError(f"node not found: {node_id}")
        with conn.cursor() as cur:
            cur.execute(f"DELETE FROM {s}.infrastructure_nodes WHERE node_id = %s", (node_id,))
            if cur.rowcount != 1:
                raise RegistryError(f"node not found: {node_id}")
    return {
        "ok": True,
        "nodeId": node_id,
        "purged": True,
        "previousLifecycleState": old.get("lifecycle_state"),
        "previousEnabled": old.get("enabled"),
    }


def restore_node(conn: psycopg.Connection, schema: str, node_id: str) -> dict:
    s = schema_name(schema)
    node_id = _validate_node_id(node_id)
    with conn.transaction():
        old = _get_row(conn, s, node_id)
        if not old:
            raise RegistryError(f"node not found: {node_id}")
        with conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE {s}.infrastructure_nodes
                   SET deleted_at = NULL, enabled = true, scheduling_eligible = false,
                       maintenance_mode = false, lifecycle_state = 'REGISTERED'
                 WHERE node_id = %s
                """,
                (node_id,),
            )
        _record_state(conn, s, node_id, old["lifecycle_state"], "REGISTERED", "restore")
        _insert_event(conn, s, node_id, "restore", {})
    return get_node(conn, s, node_id)


def set_labels(conn: psycopg.Connection, schema: str, node_id: str, labels: dict, merge: bool = False) -> dict:
    s = schema_name(schema)
    node_id = _validate_node_id(node_id)
    values = _labels_dict(labels)
    with conn.transaction():
        if not _get_row(conn, s, node_id):
            raise RegistryError(f"node not found: {node_id}")
        if merge:
            with conn.cursor() as cur:
                cur.executemany(
                    f"""
                    INSERT INTO {s}.node_labels (node_id, key, value) VALUES (%s, %s, %s)
                    ON CONFLICT (node_id, key) DO UPDATE SET value = EXCLUDED.value
                    """,
                    [(node_id, k, v) for k, v in sorted(values.items())],
                )
        else:
            _replace_labels(conn, s, node_id, values)
        _insert_event(conn, s, node_id, "labels", {"merge": merge, "labels": values})
    return get_node(conn, s, node_id)


def set_capabilities(conn: psycopg.Connection, schema: str, node_id: str, capabilities: list) -> dict:
    s = schema_name(schema)
    node_id = _validate_node_id(node_id)
    values = _capabilities_list(capabilities)
    with conn.transaction():
        if not _get_row(conn, s, node_id):
            raise RegistryError(f"node not found: {node_id}")
        _replace_capabilities(conn, s, node_id, values)
        _insert_event(conn, s, node_id, "capabilities", {"capabilities": values})
    return get_node(conn, s, node_id)


def set_connection(conn: psycopg.Connection, schema: str, node_id: str, connection: dict) -> dict:
    s = schema_name(schema)
    node_id = _validate_node_id(node_id)
    values = _connection_fields(connection, node_id)
    with conn.transaction():
        if not _get_row(conn, s, node_id):
            raise RegistryError(f"node not found: {node_id}")
        _upsert_connection(conn, s, node_id, values)
        _insert_event(conn, s, node_id, "connection", {})
    return get_node(conn, s, node_id)


def validate_node(conn: psycopg.Connection, schema: str, node_id: str) -> dict:
    s = schema_name(schema)
    errors: list[str] = []
    try:
        node = get_node(conn, s, node_id)
    except RegistryError as exc:
        return {"ok": False, "nodeId": node_id, "errors": [str(exc)]}
    if not node:
        return {"ok": False, "nodeId": node_id, "errors": ["node not found"]}
    c = node.get("connection") or {}
    if not c.get("ansibleHost"):
        errors.append("missing ansible host")
    if not c.get("ansibleUser"):
        errors.append("missing ansible user")
    port = c.get("ansiblePort")
    if not isinstance(port, int) or not (1 <= port <= 65535):
        errors.append("invalid ansible port")
    if node.get("lifecycleState") not in NODE_STATES:
        errors.append("invalid lifecycle state")
    for key in node.get("labels", {}):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", key):
            errors.append(f"invalid label key: {key}")
    return {"ok": not errors, "nodeId": node_id, "errors": errors}


DESIRED_FIELDS = {
    "desired_enabled": "enabled",
    "desired_scheduling_eligible": "scheduling_eligible",
    "desired_maintenance_mode": "maintenance_mode",
    "desired_controller_eligible": "controller_eligible",
    "desired_runtime": "runtime",
    "desired_lifecycle_state": "lifecycle_state",
    "desired_cpu_cores": "cpu_cores",
    "desired_memory_mb": "memory_mb",
    "desired_root_disk_gb": "root_disk_gb",
    "desired_data_disk_gb": "data_disk_gb",
}


def set_desired_state(conn: psycopg.Connection, schema: str, node_id: str, desired: dict) -> dict:
    s = schema_name(schema)
    node_id = _validate_node_id(node_id)
    if not _get_row(conn, s, node_id):
        raise RegistryError(f"node not found: {node_id}")
    
    values = {}
    for col, key in DESIRED_FIELDS.items():
        if key in desired and desired[key] is not None:
            if key == "lifecycle_state":
                val = str(desired[key]).upper()
                if val not in NODE_STATES:
                    raise RegistryError(f"invalid lifecycle state: {val}")
                values[col] = val
            elif key == "runtime":
                values[col] = str(desired[key]).upper()
            else:
                values[col] = desired[key]
    
    if not values:
        raise RegistryError("no desired state fields supplied")
    
    with conn.transaction():
        assignments = []
        params = []
        for col, value in values.items():
            if col == "desired_lifecycle_state":
                assignments.append(f"{col} = %s")
            else:
                assignments.append(f"{col} = %s")
            params.append(value)
        params.append(node_id)
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE {s}.infrastructure_nodes SET {', '.join(assignments)} WHERE node_id = %s",
                params,
            )
        _insert_event(conn, s, node_id, "desired-state", {"fields": sorted(values)})
    
    return get_node(conn, s, node_id)


def clear_desired_state(conn: psycopg.Connection, schema: str, node_id: str, fields: list[str] | None = None) -> dict:
    s = schema_name(schema)
    node_id = _validate_node_id(node_id)
    if not _get_row(conn, s, node_id):
        raise RegistryError(f"node not found: {node_id}")
    
    # Build reverse mapping: key -> column
    key_to_col = {v: k for k, v in DESIRED_FIELDS.items()}
    
    if fields is None:
        cols = list(DESIRED_FIELDS.keys())
    else:
        cols = [key_to_col.get(f) for f in fields if f in key_to_col]
        if not cols:
            raise RegistryError("no valid desired state fields to clear")
    
    with conn.transaction():
        assignments = [f"{col} = NULL" for col in cols]
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE {s}.infrastructure_nodes SET {', '.join(assignments)} WHERE node_id = %s",
                (node_id,),
            )
        _insert_event(conn, s, node_id, "clear-desired-state", {"fields": sorted(cols)})
    
    return get_node(conn, s, node_id)


def get_drift_nodes(conn: psycopg.Connection, schema: str) -> list[dict]:
    s = schema_name(schema)
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(f"""
            SELECT node_id, lifecycle_state, desired_lifecycle_state,
                   enabled, desired_enabled,
                   scheduling_eligible, desired_scheduling_eligible,
                   maintenance_mode, desired_maintenance_mode,
                   controller_eligible, desired_controller_eligible,
                   runtime, desired_runtime,
                   cpu_cores, desired_cpu_cores,
                   memory_mb, desired_memory_mb,
                   root_disk_gb, desired_root_disk_gb,
                   data_disk_gb, desired_data_disk_gb
            FROM {s}.infrastructure_nodes
            WHERE deleted_at IS NULL
              AND (
                  (desired_lifecycle_state IS NOT NULL AND desired_lifecycle_state != lifecycle_state)
               OR (desired_enabled IS NOT NULL AND desired_enabled != enabled)
               OR (desired_scheduling_eligible IS NOT NULL AND desired_scheduling_eligible != scheduling_eligible)
               OR (desired_maintenance_mode IS NOT NULL AND desired_maintenance_mode != maintenance_mode)
               OR (desired_controller_eligible IS NOT NULL AND desired_controller_eligible != controller_eligible)
               OR (desired_runtime IS NOT NULL AND desired_runtime != runtime)
               OR (desired_cpu_cores IS NOT NULL AND desired_cpu_cores != cpu_cores)
               OR (desired_memory_mb IS NOT NULL AND desired_memory_mb != memory_mb)
               OR (desired_root_disk_gb IS NOT NULL AND desired_root_disk_gb != root_disk_gb)
               OR (desired_data_disk_gb IS NOT NULL AND desired_data_disk_gb != data_disk_gb)
              )
            ORDER BY node_id
        """)
        rows = cur.fetchall()
    
    result = []
    for row in rows:
        drift = {}
        for col, key in DESIRED_FIELDS.items():
            if row.get(col) is not None and row.get(key) != row.get(col):
                drift[key] = {"observed": row[key], "desired": row[col]}
        result.append({"nodeId": row["node_id"], "drift": drift})
    return result


def apply_desired_state(conn: psycopg.Connection, schema: str, node_id: str, dry_run: bool = False) -> dict:
    s = schema_name(schema)
    node_id = _validate_node_id(node_id)
    node = get_node(conn, s, node_id)
    if not node:
        raise RegistryError(f"node not found: {node_id}")
    
    desired = node.get("desired", {})
    if not desired:
        return {"ok": True, "nodeId": node_id, "applied": [], "message": "no desired state to apply"}
    
    if dry_run:
        return {"ok": True, "nodeId": node_id, "wouldApply": list(desired.keys()), "current": {k: node.get(k) for k in desired}}
    
    with conn.transaction():
        for key, value in desired.items():
            update_node(conn, s, node_id, {key: value})
        _insert_event(conn, s, node_id, "apply-desired-state", {"fields": sorted(desired.keys())})
    
    applied = get_node(conn, s, node_id)
    return {"ok": True, "nodeId": node_id, "applied": list(desired.keys()), "result": applied}


def filter_nodes_by_capabilities(nodes: list[dict], required: list[str]) -> list[dict]:
    required_set = set(required)
    return [n for n in nodes if required_set.issubset(set(n.get("capabilities") or []))]


def filter_nodes_by_labels(nodes: list[dict], required: dict[str, str]) -> list[dict]:
    if not required:
        return nodes
    return [
        n for n in nodes
        if all(n.get("labels", {}).get(k) == v for k, v in required.items())
    ]


def filter_nodes_by_resources(nodes: list[dict], min_cpu: int | None = None, min_memory_mb: int | None = None) -> list[dict]:
    result = nodes
    if min_cpu is not None:
        result = [n for n in result if n.get("resources", {}).get("cpuCores", 0) >= min_cpu]
    if min_memory_mb is not None:
        result = [n for n in result if n.get("resources", {}).get("memoryMb", 0) >= min_memory_mb]
    return result


def rank_nodes_by_resources(nodes: list[dict], prefer_larger: bool = True) -> list[dict]:
    def score(n):
        r = n.get("resources", {})
        cpu = r.get("cpuCores", 0)
        mem = r.get("memoryMb", 0)
        return (cpu, mem)
    return sorted(nodes, key=score, reverse=prefer_larger)


def explain_ineligibility(
    node: dict,
    *,
    capabilities: list[str] | None = None,
    labels: dict[str, str] | None = None,
    min_cpu: int | None = None,
    min_memory_mb: int | None = None,
    environment: str | None = None,
    runtime: str | None = None,
) -> list[str]:
    """Pure explanation of why a node is excluded from scheduling.

    Mirrors the default ``get_eligible_nodes`` filters (enabled +
    scheduling-eligible required, maintenance/non-operational excluded,
    then capability/label/resource/environment/runtime requirements).
    Returns [] when the node is eligible under these requirements.
    """
    reasons: list[str] = []
    if node.get("deletedAt"):
        reasons.append("deleted")
    if not node.get("enabled", True):
        reasons.append("disabled")
    if not node.get("schedulingEligible", True):
        reasons.append("scheduling_ineligible")
    if node.get("maintenanceMode"):
        reasons.append("maintenance_mode")
    lifecycle = node.get("lifecycleState") or ""
    if lifecycle not in {"REGISTERED", "AVAILABLE", "BUSY"}:
        reasons.append(f"lifecycle_not_operational:{lifecycle or 'unknown'}")
    if environment and node.get("environment") != environment:
        reasons.append("environment_mismatch")
    if runtime and node.get("runtime") != runtime:
        reasons.append("runtime_mismatch")
    if capabilities:
        missing = sorted(set(capabilities) - set(node.get("capabilities") or []))
        if missing:
            reasons.append("missing_capabilities:" + ",".join(missing))
    if labels:
        node_labels = node.get("labels") or {}
        missing_labels = sorted(
            f"{k}={v}" for k, v in labels.items() if node_labels.get(k) != v)
        if missing_labels:
            reasons.append("missing_labels:" + ",".join(missing_labels))
    resources = node.get("resources") or {}
    if min_cpu is not None and (resources.get("cpuCores") or 0) < min_cpu:
        reasons.append("insufficient_cpu")
    if min_memory_mb is not None and (resources.get("memoryMb") or 0) < min_memory_mb:
        reasons.append("insufficient_memory")
    return reasons


def get_eligible_nodes(
    conn: psycopg.Connection,
    schema: str,
    *,
    capabilities: list[str] | None = None,
    labels: dict[str, str] | None = None,
    min_cpu: int | None = None,
    min_memory_mb: int | None = None,
    require_scheduling_eligible: bool = True,
    require_enabled: bool = True,
    environment: str | None = None,
    runtime: str | None = None,
) -> list[dict]:
    all_nodes = list_nodes(
        conn, schema,
        include_deleted=False,
        enabled=require_enabled,
        environment=environment,
        runtime=runtime,
    )
    
    # Filter by scheduling eligibility
    if require_scheduling_eligible:
        all_nodes = [n for n in all_nodes if n.get("schedulingEligible")]
    
    # Filter by maintenance mode (exclude maintenance nodes)
    all_nodes = [n for n in all_nodes if not n.get("maintenanceMode")]
    
    # Filter by lifecycle state (exclude non-operational states)
    operational_states = {"REGISTERED", "AVAILABLE", "BUSY"}
    all_nodes = [n for n in all_nodes if n.get("lifecycleState") in operational_states]
    
    # Apply capability filter
    if capabilities:
        all_nodes = filter_nodes_by_capabilities(all_nodes, capabilities)
    
    # Apply label filter
    if labels:
        all_nodes = filter_nodes_by_labels(all_nodes, labels)
    
    # Apply resource filters
    if min_cpu is not None or min_memory_mb is not None:
        all_nodes = filter_nodes_by_resources(all_nodes, min_cpu, min_memory_mb)
    
    # Rank by resources (best fit)
    all_nodes = rank_nodes_by_resources(all_nodes)
    
    return all_nodes


def select_node_for_workload(
    conn: psycopg.Connection,
    schema: str,
    *,
    capabilities: list[str] | None = None,
    labels: dict[str, str] | None = None,
    min_cpu: int | None = None,
    min_memory_mb: int | None = None,
    environment: str | None = None,
    runtime: str | None = None,
    strategy: str = "best-fit",
) -> dict | None:
    eligible = get_eligible_nodes(
        conn, schema,
        capabilities=capabilities,
        labels=labels,
        min_cpu=min_cpu,
        min_memory_mb=min_memory_mb,
        environment=environment,
        runtime=runtime,
    )
    
    if not eligible:
        return None
    
    if strategy == "best-fit":
        # Already sorted by resources descending
        return eligible[0]
    elif strategy == "random":
        import random
        return random.choice(eligible)
    elif strategy == "least-loaded":
        # For now, same as best-fit; could be extended with load metrics
        return eligible[0]
    else:
        return eligible[0]


# Policy Automation Hooks

class PolicyError(RegistryError):
    pass


def evaluate_condition(node: dict, condition: dict) -> bool:
    """Evaluate a single condition against a node.
    
    Condition format:
    {
        "field": "labels.role",
        "operator": "eq",
        "value": "control-plane"
    }
    
    Operators: eq, ne, in, not_in, gt, lt, gte, lte, contains, exists
    """
    field = condition.get("field")
    operator = condition.get("operator", "eq")
    expected = condition.get("value")
    
    # Navigate nested fields (e.g., "labels.role")
    parts = field.split(".")
    current = node
    for part in parts:
        if isinstance(current, dict):
            current = current.get(part)
        else:
            current = None
            break
    
    if current is None:
        if operator == "exists":
            return False
        return False
    
    if operator == "eq":
        return current == expected
    elif operator == "ne":
        return current != expected
    elif operator == "in":
        return current in expected if isinstance(expected, list) else False
    elif operator == "not_in":
        return current not in expected if isinstance(expected, list) else False
    elif operator == "gt":
        return current > expected
    elif operator == "lt":
        return current < expected
    elif operator == "gte":
        return current >= expected
    elif operator == "lte":
        return current <= expected
    elif operator == "contains":
        if isinstance(current, str):
            return expected in current
        if isinstance(current, list):
            return expected in current
        return False
    elif operator == "exists":
        return True
    else:
        return False


def evaluate_policy(node: dict, policy: dict) -> bool:
    """Evaluate a policy against a node.
    
    Policy format:
    {
        "all": [condition1, condition2, ...],  # AND
        "any": [condition1, condition2, ...],  # OR
        "none": [condition1, condition2, ...]  # NOT
    }
    """
    for cond in policy.get("all", []):
        if not evaluate_condition(node, cond):
            return False
    for cond in policy.get("any", []):
        if evaluate_condition(node, cond):
            break
    else:
        if policy.get("any"):
            return False
    for cond in policy.get("none", []):
        if evaluate_condition(node, cond):
            return False
    return True


def get_nodes_matching_policy(
    conn: psycopg.Connection,
    schema: str,
    policy: dict,
    *,
    include_deleted: bool = False,
) -> list[dict]:
    nodes = list_nodes(conn, schema, include_deleted=include_deleted)
    return [n for n in nodes if evaluate_policy(n, policy)]


def apply_policy_action(
    conn: psycopg.Connection,
    schema: str,
    policy: dict,
    action: dict,
    *,
    dry_run: bool = False,
) -> dict:
    """Apply an action to nodes matching a policy.
    
    Action format:
    {
        "type": "set_lifecycle_state",
        "state": "DISABLED",
        "reason": "policy: disabled unused nodes"
    }
    """
    matching = get_nodes_matching_policy(conn, schema, policy)
    results = []
    
    for node in matching:
        node_id = node["nodeId"]
        if dry_run:
            results.append({"nodeId": node_id, "wouldApply": action})
            continue
        
        try:
            action_type = action.get("type")
            if action_type == "set_lifecycle_state":
                state = action.get("state")
                if state == "DISABLED":
                    result = disable_node(conn, schema, node_id)
                elif state == "AVAILABLE":
                    result = set_available(conn, schema, node_id)
                elif state == "MAINTENANCE":
                    result = enter_maintenance(conn, schema, node_id)
                elif state == "DRAINING":
                    result = drain_node(conn, schema, node_id)
                else:
                    result = update_node(conn, schema, node_id, {"lifecycleState": state})
            elif action_type == "set_desired_state":
                desired = action.get("desired", {})
                result = set_desired_state(conn, schema, node_id, desired)
            elif action_type == "apply_desired_state":
                result = apply_desired_state(conn, schema, node_id)
            else:
                raise PolicyError(f"unknown action type: {action_type}")
            
            results.append({"nodeId": node_id, "result": result})
        except RegistryError as exc:
            results.append({"nodeId": node_id, "error": str(exc)})
    
    return {"ok": True, "matched": len(matching), "results": results}
