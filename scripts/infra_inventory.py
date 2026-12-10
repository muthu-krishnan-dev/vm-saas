#!/usr/bin/env python3
"""Generate and reconcile Ansible inventory from the infrastructure registry."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

import yaml
from psycopg.rows import dict_row

import infra_registry as registry

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT_DIR = ROOT / "inventory" / "generated"


class InventoryError(registry.RegistryError):
    pass


def slug(value: str) -> str:
    text = re.sub(r"[^A-Za-z0-9_]+", "_", str(value).strip())
    text = text.strip("_").lower()
    return text or "unknown"


def group_name(prefix: str, value: str) -> str:
    return f"{prefix}_{slug(value)}"


def host_groups(node: dict) -> list[str]:
    connection = (node.get("connection") or {}).get("ansibleConnection")
    is_local = connection == "local"
    groups = ["all_servers", "compute_nodes"]
    if str(node.get("provider") or "").upper() == "INSTABOX" and not is_local:
        groups.append("instabox_workers")
    if node.get("controllerEligible"):
        groups.extend(["controller_eligible", "ansible_runners"])
    if node.get("schedulingEligible"):
        groups.append("scheduling_eligible")
    runtime = str(node.get("runtime") or "DOCKER").lower()
    groups.append(f"{runtime}_nodes")
    groups.append(group_name("env", node.get("environment") or "PERSONAL"))
    if str(node.get("provider") or "").upper() == "INSTABOX":
        groups.append("instabox_compute")
    role = (node.get("labels") or {}).get("role")
    if is_local or role == "control-plane":
        groups.append("management_nodes")
        groups.append("management")
    functional = {
        "application": "applications",
        "database": "databases",
        "worker": "workers",
        "unassigned": "unassigned",
    }.get(role)
    if functional:
        groups.append(functional)
    if node.get("maintenanceMode"):
        groups.append("maintenance_nodes")
    if node.get("lifecycleState") == "DRAINING":
        groups.append("draining_nodes")
    for capability in node.get("capabilities") or []:
        groups.append(group_name("capability", capability))
    for key, value in sorted((node.get("labels") or {}).items()):
        groups.append(group_name("label", f"{key}_{value}"))
    return sorted(set(groups))


def host_vars(node: dict) -> dict:
    c = node.get("connection") or {}
    metadata = node.get("metadata") or {}
    resources = node.get("resources") or {}
    values = {
        "ansible_host": c.get("ansibleHost"),
        "ansible_port": c.get("ansiblePort"),
        "ansible_user": c.get("ansibleUser"),
        "infra_node_id": node["nodeId"],
        "infra_provider": node.get("provider"),
        "infra_environment": node.get("environment"),
        "infra_runtime": node.get("runtime"),
        "infra_config_version": node.get("configVersion"),
        "infra_labels": node.get("labels") or {},
        "infra_capabilities": node.get("capabilities") or [],
        "node": {
            "enabled": node.get("enabled"),
            "maintenance": node.get("maintenanceMode"),
            "workload_eligible": node.get("schedulingEligible"),
            "ansible_runner_eligible": node.get("controllerEligible"),
            "lifecycle_state": node.get("lifecycleState"),
            "labels": sorted((node.get("labels") or {}).keys()),
            "runtimes": [str(node.get("runtime") or "DOCKER").lower()],
            "resources": {
                "cpu_cores": resources.get("cpuCores"),
                "memory_mb": resources.get("memoryMb"),
                "root_disk_gb": resources.get("rootDiskGb"),
                "data_disk_gb": resources.get("dataDiskGb"),
            },
            "availability": metadata.get("availability") or {
                "provider": str(node.get("provider") or "").lower() or None,
                "idle_pause_possible": True,
            },
        },
    }
    if c.get("ansibleConnection") and c.get("ansibleConnection") != "ssh":
        values["ansible_connection"] = c["ansibleConnection"]
    if c.get("privateKeyRef"):
        values["ansible_ssh_private_key_file"] = c["privateKeyRef"]
    if metadata.get("instabox_id"):
        values["instabox_id"] = metadata["instabox_id"]
    if metadata.get("instabox_name"):
        values["instabox_name"] = metadata["instabox_name"]
    for key, value in (c.get("extraVars") or {}).items():
        values.setdefault(key, value)
    return {k: v for k, v in values.items() if v is not None}


def build_inventory(nodes: list[dict], schema: str) -> dict:
    children: dict[str, dict] = {}
    for node in nodes:
        if node.get("deletedAt") or not node.get("enabled"):
            continue
        entry = host_vars(node)
        for group in host_groups(node):
            group_entry = children.setdefault(group, {"hosts": {}})
            group_entry["hosts"][node["nodeId"]] = entry
    if not children:
        children["compute_nodes"] = {"hosts": {}}
    return {
        "all": {
            "vars": {
                "infra_managed": True,
                "infra_registry_schema": schema,
            },
            "children": dict(sorted(children.items())),
        }
    }


def validate_inventory_data(data: dict) -> list[str]:
    errors: list[str] = []
    if not isinstance(data, dict) or "all" not in data:
        return ["inventory must be a mapping with an all group"]
    all_group = data.get("all") or {}
    children = all_group.get("children")
    if not isinstance(children, dict):
        return ["all.children must be a mapping"]
    if "compute_nodes" not in children:
        errors.append("missing compute_nodes group")
    seen = {}
    for group, definition in children.items():
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", group):
            errors.append(f"invalid group name: {group}")
        hosts = (definition or {}).get("hosts")
        if not isinstance(hosts, dict):
            errors.append(f"group {group} has no hosts mapping")
            continue
        for host, values in hosts.items():
            values = values or {}
            if not values.get("ansible_host"):
                errors.append(f"host {host} missing ansible_host")
            if not values.get("ansible_user"):
                errors.append(f"host {host} missing ansible_user")
            port = values.get("ansible_port")
            if port is not None and (not isinstance(port, int) or not (1 <= port <= 65535)):
                errors.append(f"host {host} invalid ansible_port")
            if host in seen and seen[host] != values:
                errors.append(f"host {host} has conflicting definitions")
            seen[host] = values
    return errors


def render_yaml(data: dict) -> str:
    header = "# Generated from infra_registry. Do not edit by hand.\n"
    return header + yaml.safe_dump(data, sort_keys=False, default_flow_style=False)


def render_json(data: dict) -> str:
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent), text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _symlink_atomic(path: Path, target: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    if tmp.exists() or tmp.is_symlink():
        tmp.unlink()
    os.symlink(target, tmp)
    os.replace(tmp, path)


def next_version(conn, schema: str) -> int:
    s = registry.schema_name(schema)
    with conn.cursor() as cur:
        cur.execute(f"SELECT nextval('{s}.inventory_version_seq')")
        return int(cur.fetchone()[0])


def write_version(output_dir: Path, version: int, yaml_text: str, json_text: str, manifest: dict) -> Path:
    version_dir = output_dir / "versions" / str(version)
    if version_dir.exists():
        raise InventoryError(f"inventory version already exists: {version}")
    version_dir.mkdir(parents=True)
    (version_dir / "hosts.yml").write_text(yaml_text, encoding="utf-8")
    (version_dir / "hosts.json").write_text(json_text, encoding="utf-8")
    (version_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return version_dir


def publish_version(output_dir: Path, version: int) -> None:
    _symlink_atomic(output_dir / "current", f"versions/{version}")
    _symlink_atomic(output_dir / "hosts.yml", "current/hosts.yml")
    _symlink_atomic(output_dir / "hosts.json", "current/hosts.json")


def current_inventory_path(output_dir: Path = DEFAULT_OUTPUT_DIR) -> Path:
    return Path(output_dir) / "hosts.yml"


def read_inventory(path: Path) -> dict:
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise InventoryError(f"inventory is not a mapping: {path}")
    return data


def flatten_inventory(data: dict) -> tuple[dict[str, dict], dict[str, list[str]]]:
    hosts: dict[str, dict] = {}
    groups: dict[str, list[str]] = {}
    children = ((data.get("all") or {}).get("children") or {})
    for group, definition in children.items():
        definition = definition or {}
        group_hosts = []
        for host, values in (definition.get("hosts") or {}).items():
            hosts.setdefault(host, {}).update(values or {})
            group_hosts.append(host)
        groups[group] = sorted(group_hosts)
    return hosts, groups


def validate_inventory_files(output_dir: Path = DEFAULT_OUTPUT_DIR, run_ansible: bool = True) -> dict:
    root = Path(output_dir)
    yaml_path = root / "hosts.yml"
    json_path = root / "hosts.json"
    errors: list[str] = []
    if not yaml_path.exists():
        errors.append(
            f"missing generated inventory {yaml_path}. "
            "Run: set -a; . secrets/neon-registry.env; set +a && make inventory-sync"
        )
    if not json_path.exists():
        errors.append(
            f"missing generated inventory {json_path}. "
            "Run: set -a; . secrets/neon-registry.env; set +a && make inventory-sync"
        )
    if not errors:
        yaml_data = read_inventory(yaml_path)
        try:
            json_data = json.loads(json_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            errors.append(f"invalid JSON inventory: {exc}")
            json_data = {}
        errors.extend(validate_inventory_data(yaml_data))
        if yaml_data != json_data:
            errors.append("YAML and JSON inventory differ")
    if run_ansible and not errors:
        proc = subprocess.run(
            ["ansible-inventory", "-i", str(yaml_path), "--list"],
            capture_output=True, text=True, timeout=30,
        )
        if proc.returncode != 0:
            errors.append(f"ansible-inventory failed: {(proc.stderr or proc.stdout).strip()}")
    return {"ok": not errors, "path": str(yaml_path), "errors": errors}


def _outbox_ids(conn, s: str) -> list[int]:
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT outbox_id FROM {s}.inventory_outbox "
            "WHERE status IN ('pending', 'failed') ORDER BY outbox_id"
        )
        return [int(row[0]) for row in cur.fetchall()]


def _mark_outbox(conn, s: str, ids: list[int], status: str, error: str | None = None) -> None:
    if not ids:
        return
    with conn.cursor() as cur:
        cur.execute(
            f"""
            UPDATE {s}.inventory_outbox
               SET status = %s, attempts = attempts + 1, last_error = %s,
                   processed_at = CASE WHEN %s = 'done' THEN now() ELSE processed_at END
             WHERE outbox_id = ANY(%s)
            """,
            (status, error[:2000] if error else None, status, ids),
        )


def sync_inventory(
    conn,
    schema: str = registry.DEFAULT_SCHEMA,
    output_dir: Path | str = DEFAULT_OUTPUT_DIR,
    source: str = "infra-cli",
    note: str | None = None,
    validate: bool = True,
) -> dict:
    s = registry.schema_name(schema)
    out = Path(output_dir)
    outbox_ids = _outbox_ids(conn, s)
    version = None
    try:
        with conn.transaction():
            nodes = registry.list_nodes(conn, s, include_deleted=False)
            active_nodes = [n for n in nodes if n.get("enabled") and not n.get("deletedAt")]
            data = build_inventory(active_nodes, s)
            errors = validate_inventory_data(data)
            if errors:
                raise InventoryError("; ".join(errors))
            yaml_text = render_yaml(data)
            json_text = render_json(data)
            version = next_version(conn, s)
            digest = hashlib.sha256(yaml_text.encode("utf-8")).hexdigest()
            manifest = {
                "version": version,
                "content_sha256": digest,
                "node_count": len(active_nodes),
                "generated_at": registry.iso(dt.datetime.now(dt.timezone.utc)),
                "source": source,
                "note": note,
            }
            write_version(out, version, yaml_text, json_text, manifest)
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    INSERT INTO {s}.inventory_versions
                      (version, content_sha256, node_count, inventory_yaml, inventory_json, source, note)
                    VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s)
                    """,
                    (version, digest, len(active_nodes), yaml_text, json_text, source, note),
                )
                cur.execute(
                    f"UPDATE {s}.inventory_versions SET status = 'superseded' WHERE version <> %s",
                    (version,),
                )
                cur.execute(
                    f"""
                    UPDATE {s}.inventory_state
                       SET current_version = %s, last_success_at = now(), last_error = NULL, updated_at = now()
                     WHERE id = true
                    """,
                    (version,),
                )
        publish_version(out, version)
        with conn.transaction():
            _mark_outbox(conn, s, outbox_ids, "done")
        validation = validate_inventory_files(out, run_ansible=validate)
        if not validation["ok"]:
            raise InventoryError("; ".join(validation["errors"]))
        return {
            "ok": True,
            "version": version,
            "node_count": len(active_nodes),
            "path": str(current_inventory_path(out)),
            "content_sha256": digest,
            "outbox_processed": len(outbox_ids),
            "validation": validation,
        }
    except Exception as exc:
        with conn.transaction():
            _mark_outbox(conn, s, outbox_ids, "failed", str(exc))
            with conn.cursor() as cur:
                cur.execute(
                    f"UPDATE {s}.inventory_state SET last_error = %s, updated_at = now() WHERE id = true",
                    (str(exc)[:2000],),
                )
        raise


def diff_inventory(conn, schema: str = registry.DEFAULT_SCHEMA,
                   output_dir: Path | str = DEFAULT_OUTPUT_DIR) -> dict:
    s = registry.schema_name(schema)
    nodes = registry.list_nodes(conn, s, include_deleted=False)
    desired = build_inventory(nodes, s)
    current = read_inventory(current_inventory_path(output_dir))
    desired_hosts, desired_groups = flatten_inventory(desired)
    current_hosts, current_groups = flatten_inventory(current)
    only_db = sorted(set(desired_hosts) - set(current_hosts))
    only_file = sorted(set(current_hosts) - set(desired_hosts))
    changed = sorted(
        host for host in set(desired_hosts) & set(current_hosts)
        if desired_hosts[host] != current_hosts[host]
    )
    group_changes = {}
    for group in sorted(set(desired_groups) | set(current_groups)):
        wanted = desired_groups.get(group, [])
        actual = current_groups.get(group, [])
        if wanted != actual:
            group_changes[group] = {"database": wanted, "inventory": actual}
    return {
        "ok": True,
        "in_sync": not only_db and not only_file and not changed and not group_changes,
        "only_in_database": only_db,
        "only_in_inventory": only_file,
        "changed_hosts": changed,
        "group_changes": group_changes,
    }


def inventory_status(conn, schema: str = registry.DEFAULT_SCHEMA,
                     output_dir: Path | str = DEFAULT_OUTPUT_DIR) -> dict:
    s = registry.schema_name(schema)
    out = Path(output_dir)
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            SELECT state.current_version, state.last_success_at, state.last_error,
                   versions.content_sha256, versions.node_count, versions.created_at
              FROM {s}.inventory_state state
              LEFT JOIN {s}.inventory_versions versions
                ON versions.version = state.current_version
             WHERE state.id = true
            """
        )
        state = cur.fetchone() or {}
        cur.execute(
            f"""
            SELECT status, count(*) AS count
              FROM {s}.inventory_outbox
             GROUP BY status
            """
        )
        outbox = {row["status"]: int(row["count"]) for row in cur.fetchall()}
    path = current_inventory_path(out)
    file_hash = None
    if path.exists():
        file_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    return {
        "ok": True,
        "schema": s,
        "current_version": state.get("current_version"),
        "last_success_at": registry.iso(state.get("last_success_at")),
        "last_error": state.get("last_error"),
        "content_sha256": state.get("content_sha256"),
        "node_count": state.get("node_count"),
        "generated_at": registry.iso(state.get("created_at")),
        "outbox": outbox,
        "inventory_path": str(path),
        "inventory_exists": path.exists(),
        "in_sync": bool(state.get("content_sha256") and file_hash == state.get("content_sha256")),
    }


def _collect_static_hosts(data: dict, host_vars_dir: Path | None) -> dict[str, dict]:
    hosts: dict[str, dict] = {}
    def walk(node):
        if not isinstance(node, dict):
            return
        for host, values in (node.get("hosts") or {}).items():
            hosts.setdefault(host, {}).update(values or {})
        for child in (node.get("children") or {}).values():
            walk(child)
    walk(data.get("all") or {})
    if host_vars_dir is None:
        return hosts
    for host in list(hosts):
        path = host_vars_dir / f"{host}.yml"
        if path.exists():
            extra = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            if isinstance(extra, dict):
                for key, value in extra.items():
                    if key == "node" and isinstance(value, dict):
                        hosts[host].setdefault("node", {}).update(value)
                    else:
                        hosts[host][key] = value
    return hosts


def import_static_inventory(conn, schema: str, inventory_path: Path | str,
                            host_vars_dir: Path | str | None = None) -> dict:
    s = registry.schema_name(schema)
    inv_path = Path(inventory_path)
    hv_dir = Path(host_vars_dir) if host_vars_dir else inv_path.parent / "host_vars"
    data = yaml.safe_load(inv_path.read_text(encoding="utf-8")) or {}
    hosts = _collect_static_hosts(data, hv_dir)
    results = []
    with conn.transaction():
        for host, values in sorted(hosts.items()):
            node_meta = values.get("node") or {}
            resources = node_meta.get("resources") or {}
            runtimes = node_meta.get("runtimes") or ["docker"]
            labels = {str(label): "true" for label in (node_meta.get("labels") or [])}
            if values.get("server_role") and values["server_role"] not in ("unassigned", "compute"):
                labels["role"] = str(values["server_role"])
            capabilities = {"ANSIBLE_MANAGED"}
            if "docker" in [str(r).lower() for r in runtimes]:
                capabilities.add("CONTAINER_RUNTIME")
            if node_meta.get("ansible_runner_eligible"):
                capabilities.add("ANSIBLE_RUNNER")
            conn_values = {
                "ansible_connection": values.get("ansible_connection", "ssh"),
                "ansible_host": values.get("ansible_host", host),
                "ansible_port": values.get("ansible_port", 22),
                "ansible_user": values.get("ansible_user", "local" if values.get("ansible_connection") == "local" else "root"),
                "private_key_ref": values.get("ansible_ssh_private_key_file"),
                "known_hosts_ref": "secrets/ssh/known_hosts",
                "provider": values.get("provider"),
            }
            if not conn_values["private_key_ref"] and conn_values["ansible_connection"] != "local":
                conn_values["private_key_ref"] = "secrets/ssh/automation_ed25519"
            availability = node_meta.get("availability") or {}
            if not isinstance(availability, dict):
                availability = {}
            provider = str(
                availability.get("provider") or values.get("provider")
                or ("instabox" if values.get("ansible_host") == "ssh.instabox.sh" else "ssh")
            ).upper()
            lifecycle = "REGISTERED"
            if node_meta.get("maintenance"):
                lifecycle = "MAINTENANCE"
            elif not node_meta.get("enabled", True):
                lifecycle = "DISABLED"
            node = {
                "nodeId": host,
                "displayName": values.get("instabox_name") or host,
                "provider": provider,
                "environment": "PERSONAL",
                "enabled": bool(node_meta.get("enabled", True)),
                "schedulingEligible": bool(node_meta.get("workload_eligible", True)),
                "maintenanceMode": bool(node_meta.get("maintenance", False)),
                "controllerEligible": bool(node_meta.get("ansible_runner_eligible", False)),
                "runtime": str(runtimes[0]).upper(),
                "lifecycleState": lifecycle,
                "resources": {
                    "cpuCores": resources.get("cpu_cores"),
                    "memoryMb": resources.get("memory_mb"),
                    "rootDiskGb": resources.get("root_disk_gb"),
                    "dataDiskGb": resources.get("data_disk_gb"),
                },
                "labels": labels,
                "capabilities": sorted(capabilities),
                "connection": conn_values,
                "metadata": {
                    "source": "static-inventory-import",
                    "instabox_id": values.get("instabox_id") or node_meta.get("instabox_id") or None,
                    "instabox_name": values.get("instabox_name"),
                    "notes": node_meta.get("notes"),
                    "availability": availability or None,
                },
            }
            results.append(registry.register_node(conn, s, node, update_existing=True))
    return {"ok": True, "imported": len(results), "nodes": [r["nodeId"] for r in results]}


def pending_outbox_count(conn, schema: str = registry.DEFAULT_SCHEMA) -> int:
    s = registry.schema_name(schema)
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT count(*) FROM {s}.inventory_outbox WHERE status IN ('pending', 'failed')"
        )
        return int(cur.fetchone()[0])


def _db_published(conn, s: str) -> dict:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            SELECT state.current_version, versions.content_sha256,
                   versions.node_count, versions.inventory_yaml, versions.inventory_json
              FROM {s}.inventory_state state
              LEFT JOIN {s}.inventory_versions versions
                ON versions.version = state.current_version
             WHERE state.id = true
            """
        )
        return cur.fetchone() or {}


def inventory_freshness(conn, schema: str = registry.DEFAULT_SCHEMA,
                        output_dir: Path | str = DEFAULT_OUTPUT_DIR) -> dict:
    """Compare the local generated inventory against the DB-published version.

    Local files are a per-runner projection (gitignored), so another runner
    can be stale even though the DB is current. ``in_sync`` is true only when
    the local file hash matches the DB-published hash and no outbox entries
    are pending reconciliation.
    """
    s = registry.schema_name(schema)
    out = Path(output_dir)
    published = _db_published(conn, s)
    path = current_inventory_path(out)
    local_hash = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
    pending = pending_outbox_count(conn, s)
    db_hash = published.get("content_sha256")
    return {
        "ok": True,
        "schema": s,
        "db_version": published.get("current_version"),
        "db_content_sha256": db_hash,
        "db_node_count": published.get("node_count"),
        "local_content_sha256": local_hash,
        "inventory_exists": path.exists(),
        "pending_outbox": pending,
        "in_sync": bool(db_hash and local_hash == db_hash and pending == 0),
    }


def pull_inventory(conn, schema: str = registry.DEFAULT_SCHEMA,
                   output_dir: Path | str = DEFAULT_OUTPUT_DIR,
                   source: str = "inventory-pull", validate: bool = True) -> dict:
    """Bring this runner's generated inventory up to date from the DB.

    If unpublished node changes are pending in the outbox, reconcile them by
    generating exactly like ``sync`` does. Otherwise install the exact
    DB-published version (stored YAML/JSON) without minting a new version.
    This is how a standby/fresh controller obtains the same fleet list the
    primary published: ``make inventory-pull`` instead of relying on git,
    since generated inventory is gitignored.
    """
    s = registry.schema_name(schema)
    out = Path(output_dir)
    fresh = inventory_freshness(conn, s, out)
    if fresh["pending_outbox"]:
        result = sync_inventory(conn, s, out, source=source,
                                note="pull reconciled pending outbox", validate=validate)
        result["action"] = "synced"
        return result
    if fresh["in_sync"]:
        return {
            "ok": True, "action": "current", "version": fresh["db_version"],
            "node_count": fresh["db_node_count"], "path": str(current_inventory_path(out)),
            "content_sha256": fresh["db_content_sha256"], "outbox_processed": 0,
        }
    published = _db_published(conn, s)
    version = published.get("current_version")
    if not version or not published.get("inventory_yaml"):
        result = sync_inventory(conn, s, out, source=source,
                                note="pull generated from registry (nothing published yet)",
                                validate=validate)
        result["action"] = "synced"
        return result
    yaml_text = published["inventory_yaml"]
    json_text = render_json(published["inventory_json"]) if isinstance(
        published["inventory_json"], dict) else str(published["inventory_json"])
    if not json_text.endswith("\n"):
        json_text += "\n"
    manifest = {
        "version": version,
        "content_sha256": published.get("content_sha256"),
        "node_count": published.get("node_count"),
        "source": source,
        "note": "pulled DB-published version",
    }
    version_dir = out / "versions" / str(version)
    if version_dir.exists():
        existing = (version_dir / "hosts.yml").read_text(encoding="utf-8")
        if existing != yaml_text:
            raise InventoryError(
                f"local inventory version {version} differs from DB-published version; "
                "refusing to overwrite an immutable version - investigate and re-sync"
            )
    else:
        write_version(out, version, yaml_text, json_text, manifest)
    publish_version(out, version)
    validation = validate_inventory_files(out, run_ansible=validate)
    if not validation["ok"]:
        raise InventoryError("; ".join(validation["errors"]))
    return {
        "ok": True, "action": "pulled", "version": version,
        "node_count": published.get("node_count"),
        "path": str(current_inventory_path(out)),
        "content_sha256": published.get("content_sha256"), "outbox_processed": 0,
        "validation": validation,
    }


def import_runtime_inventory(conn, schema: str,
                               inventory_path: Path | str = ROOT / "inventory" / "runtime_hosts.yml") -> dict:
    """Import local-only runtime hosts into the registry.

    Bridges the offline fallback: hosts added with
    ``add_ssh_host.py --local-only`` while Neon was unreachable can be
    promoted into the DB afterwards. Explicit re-registration restores
    previously deregistered nodes (operator intent).
    """
    s = registry.schema_name(schema)
    inv_path = Path(inventory_path)
    if not inv_path.exists():
        raise InventoryError(f"runtime inventory not found: {inv_path}")
    data = yaml.safe_load(inv_path.read_text(encoding="utf-8")) or {}
    hosts = _collect_static_hosts(data, None)
    results = []
    with conn.transaction():
        for host, values in sorted(hosts.items()):
            conn_values = {
                "ansible_connection": values.get("ansible_connection", "ssh"),
                "ansible_host": values.get("ansible_host", host),
                "ansible_port": values.get("ansible_port", 22),
                "ansible_user": values.get("ansible_user", "local" if values.get("ansible_connection") == "local" else "root"),
                "private_key_ref": values.get("ansible_ssh_private_key_file"),
                "known_hosts_ref": "secrets/ssh/known_hosts",
                "provider": values.get("provider"),
            }
            if not conn_values["private_key_ref"] and conn_values["ansible_connection"] != "local":
                conn_values["private_key_ref"] = "secrets/ssh/automation_ed25519"
            provider = str(values.get("provider") or (
                "instabox" if conn_values["ansible_host"] == "ssh.instabox.sh" else "ssh")).upper()
            node = {
                "nodeId": host,
                "displayName": host,
                "provider": provider,
                "environment": "PERSONAL",
                "enabled": True,
                "schedulingEligible": True,
                "maintenanceMode": False,
                "controllerEligible": False,
                "runtime": "DOCKER",
                "lifecycleState": "REGISTERED",
                "labels": {},
                "capabilities": ["ANSIBLE_MANAGED"],
                "connection": conn_values,
                "metadata": {"source": "runtime-inventory-import"},
            }
            results.append(registry.register_node(
                conn, s, node, update_existing=True, restore_deleted=True))
    return {"ok": True, "imported": len(results), "nodes": [r["nodeId"] for r in results]}
