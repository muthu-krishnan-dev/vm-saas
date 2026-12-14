#!/usr/bin/env python3
"""Unified infrastructure administration CLI."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import add_ssh_host
import activity_agent
import fleet_monitor as monitor
import leadership
import rotation as rotation_mod
import lease as exec_lease
import recovery_executor
import recovery_jobs
import recovery_policy
import infra_inventory as inventory
import infra_registry as registry


def parse_pairs(items: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items or []:
        if "=" in item:
            key, value = item.split("=", 1)
        else:
            key, value = item, "true"
        key = key.strip()
        if not key:
            raise registry.RegistryError(f"empty key in {item!r}")
        out[key] = value.strip()
    return out


def key_ref(path: str | None) -> str | None:
    if not path:
        return None
    resolved = Path(path).expanduser().resolve()
    try:
        return str(resolved.relative_to(ROOT))
    except ValueError:
        return str(resolved)


def infer_provider(host: str | None) -> str:
    return "INSTABOX" if host == "ssh.instabox.sh" else "SSH"


def connection_from_args(args, default_connection: str = "ssh") -> dict:
    parsed = None
    if getattr(args, "ssh_command", None):
        parsed = add_ssh_host.parse_ssh(args.ssh_command)
    host = getattr(args, "ansible_host", None) or (parsed or {}).get("host")
    user = getattr(args, "ansible_user", None) or (parsed or {}).get("user")
    port = getattr(args, "ansible_port", None) or (parsed or {}).get("port") or 22
    connection_type = getattr(args, "ansible_connection", None) or default_connection
    if not host:
        raise registry.RegistryError("missing ansible host; use --ssh-command or --ansible-host")
    if not user:
        if connection_type == "local":
            user = "local"
        else:
            raise registry.RegistryError("missing ansible user; use --ssh-command or --ansible-user")
    ref = key_ref(getattr(args, "private_key_ref", None) or (parsed or {}).get("key"))
    if not ref and connection_type != "local":
        ref = "secrets/ssh/automation_ed25519"
    values = {
        "ansibleConnection": connection_type,
        "ansibleHost": host,
        "ansiblePort": int(port),
        "ansibleUser": user,
        "privateKeyRef": ref,
        "knownHostsRef": getattr(args, "known_hosts_ref", None) or "secrets/ssh/known_hosts",
        "hostKeyPolicy": getattr(args, "host_key_policy", None) or "accept-new",
        "extraVars": parse_pairs(getattr(args, "extra_var", None)),
    }
    return {k: v for k, v in values.items() if v is not None}


def add_common_db(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--schema", default=registry.DEFAULT_SCHEMA,
                        help=f"Registry schema (default: {registry.DEFAULT_SCHEMA})")
    parser.add_argument("--db-url-env", default=registry.DEFAULT_DB_URL_ENV,
                        help=f"Environment variable holding the database URL (default: {registry.DEFAULT_DB_URL_ENV})")


def add_output_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--output-dir", default=str(inventory.DEFAULT_OUTPUT_DIR),
                        help="Generated inventory directory")
    parser.add_argument("--sync", action=argparse.BooleanOptionalAction, default=True,
                        help="Synchronize generated inventory after the change (default: true; "
                             "use --no-sync to defer to a later inventory sync/pull)")
    parser.add_argument("--no-validate", action="store_true", help="Skip ansible-inventory validation")


def connect(args):
    return registry.connect(args.db_url_env)


def emit(value) -> None:
    print(json.dumps(value, indent=2, sort_keys=False, default=str))


def cmd_node_register(args) -> int:
    connection = connection_from_args(args)
    if args.node_id:
        node_id = args.node_id
    else:
        node_id = args.name
    host = connection.get("ansibleHost")
    provider = args.provider or infer_provider(host)
    labels = parse_pairs(args.label)
    if args.label_role:
        labels.setdefault("role", args.label_role)
    capabilities = sorted(set(args.capability or []))
    if "ANSIBLE_MANAGED" not in capabilities:
        capabilities.append("ANSIBLE_MANAGED")
    metadata = parse_pairs(args.metadata)
    metadata.setdefault("source", "infra-cli")
    lifecycle = "MAINTENANCE" if args.maintenance else args.lifecycle_state
    node = {
        "nodeId": node_id,
        "displayName": args.display_name or node_id,
        "provider": provider,
        "region": args.region,
        "environment": args.environment,
        "enabled": args.enabled,
        "schedulingEligible": args.scheduling_eligible,
        "maintenanceMode": args.maintenance,
        "controllerEligible": args.controller_eligible,
        "runtime": args.runtime,
        "lifecycleState": lifecycle,
        "resources": {
            "cpuCores": args.cpu_cores,
            "memoryMb": args.memory_mb,
            "rootDiskGb": args.root_disk_gb,
            "dataDiskGb": args.data_disk_gb,
        },
        "labels": labels,
        "capabilities": capabilities,
        "connection": connection,
        "metadata": metadata,
    }
    with connect(args) as conn:
        result = registry.register_node(conn, args.schema, node, update_existing=args.update,
                                        restore_deleted=True)
        if args.sync:
            result["inventory"] = inventory.sync_inventory(
                conn, args.schema, args.output_dir, source="node-register",
                note=f"registered {node_id}", validate=not args.no_validate,
            )
    emit(result)
    return 0


def cmd_node_update(args) -> int:
    patch = {}
    for attr, key in (
        ("display_name", "displayName"), ("provider", "provider"), ("region", "region"),
        ("environment", "environment"), ("runtime", "runtime"),
        ("lifecycle_state", "lifecycleState"),
    ):
        value = getattr(args, attr, None)
        if value is not None:
            patch[key] = value
    for flag, key in (
        ("enabled", "enabled"), ("scheduling_eligible", "schedulingEligible"),
        ("maintenance_mode", "maintenanceMode"), ("controller_eligible", "controllerEligible"),
    ):
        value = getattr(args, flag, None)
        if value is not None:
            patch[key] = value
    resources = {}
    for attr, key in (("cpu_cores", "cpuCores"), ("memory_mb", "memoryMb"),
                      ("root_disk_gb", "rootDiskGb"), ("data_disk_gb", "dataDiskGb")):
        value = getattr(args, attr, None)
        if value is not None:
            resources[key] = value
    if resources:
        patch["resources"] = resources
    if args.metadata:
        with connect(args) as conn:
            existing = registry.get_node(conn, args.schema, args.node_id)
            if not existing:
                raise registry.RegistryError(f"node not found: {args.node_id}")
            metadata = dict(existing.get("metadata") or {})
            metadata.update(parse_pairs(args.metadata))
        patch["metadata"] = metadata
    if args.connection_change:
        patch["connection"] = connection_from_args(args)
    if args.label and args.replace_labels:
        patch["labels"] = parse_pairs(args.label)
    if args.capability:
        patch["capabilities"] = list(parse_pairs(args.capability))
    if not patch and not args.label:
        raise registry.RegistryError("no update fields supplied")
    with connect(args) as conn:
        if patch:
            result = registry.update_node(conn, args.schema, args.node_id, patch)
        else:
            result = registry.get_node(conn, args.schema, args.node_id)
            if not result:
                raise registry.RegistryError(f"node not found: {args.node_id}")
        if args.label and not args.replace_labels:
            result = registry.set_labels(conn, args.schema, args.node_id, parse_pairs(args.label), merge=True)
        if args.sync:
            result["inventory"] = inventory.sync_inventory(
                conn, args.schema, args.output_dir, source="node-update",
                note=f"updated {args.node_id}", validate=not args.no_validate,
            )
    emit(result)
    return 0


def cmd_node_list(args) -> int:
    enabled = None
    if args.enabled:
        enabled = True
    if args.disabled:
        enabled = False
    with connect(args) as conn:
        nodes = registry.list_nodes(
            conn, args.schema, include_deleted=args.include_deleted,
            enabled=enabled, environment=args.environment, runtime=args.runtime,
        )
    emit({"ok": True, "count": len(nodes), "nodes": nodes})
    return 0


def cmd_node_get(args) -> int:
    with connect(args) as conn:
        node = registry.get_node(conn, args.schema, args.node_id,
                                 include_deleted=args.include_deleted)
    if not node:
        raise registry.RegistryError(f"node not found: {args.node_id}")
    emit(node)
    return 0


def cmd_node_action(args, action) -> int:
    with connect(args) as conn:
        result = action(conn, args.schema, args.node_id)
        if args.sync:
            result["inventory"] = inventory.sync_inventory(
                conn, args.schema, args.output_dir, source=f"node-{args.command.replace('-', '_')}",
                note=f"{args.command} {args.node_id}", validate=not args.no_validate,
            )
    emit(result)
    return 0


def cmd_node_labels(args) -> int:
    labels = parse_pairs(args.label)
    with connect(args) as conn:
        result = registry.set_labels(conn, args.schema, args.node_id, labels, merge=not args.replace)
        if args.sync:
            result["inventory"] = inventory.sync_inventory(
                conn, args.schema, args.output_dir, source="node-labels",
                note=f"labels {args.node_id}", validate=not args.no_validate,
            )
    emit(result)
    return 0


def cmd_node_capabilities(args) -> int:
    with connect(args) as conn:
        current = registry.get_node(conn, args.schema, args.node_id)
        if not current:
            raise registry.RegistryError(f"node not found: {args.node_id}")
        values = set(args.capability or [])
        if args.merge:
            values.update(current.get("capabilities") or [])
        else:
            values = set(args.capability or [])
        result = registry.set_capabilities(conn, args.schema, args.node_id, sorted(values))
        if args.sync:
            result["inventory"] = inventory.sync_inventory(
                conn, args.schema, args.output_dir, source="node-capabilities",
                note=f"capabilities {args.node_id}", validate=not args.no_validate,
            )
    emit(result)
    return 0


def cmd_node_connection(args) -> int:
    connection = connection_from_args(args)
    with connect(args) as conn:
        result = registry.set_connection(conn, args.schema, args.node_id, connection)
        if args.sync:
            result["inventory"] = inventory.sync_inventory(
                conn, args.schema, args.output_dir, source="node-connection",
                note=f"connection {args.node_id}", validate=not args.no_validate,
            )
    emit(result)
    return 0


def cmd_node_import_static(args) -> int:
    with connect(args) as conn:
        result = inventory.import_static_inventory(
            conn, args.schema, args.inventory, args.host_vars_dir,
        )
        if args.sync:
            result["inventory"] = inventory.sync_inventory(
                conn, args.schema, args.output_dir, source="static-import",
                note=f"imported {result['imported']} hosts", validate=not args.no_validate,
            )
    emit(result)
    return 0


def cmd_inventory_sync(args) -> int:
    with connect(args) as conn:
        result = inventory.sync_inventory(
            conn, args.schema, args.output_dir, source="inventory-sync",
            note=args.note, validate=not args.no_validate,
        )
    emit(result)
    return 0


def cmd_inventory_pull(args) -> int:
    with connect(args) as conn:
        result = inventory.pull_inventory(
            conn, args.schema, args.output_dir, source="inventory-pull",
            validate=not args.no_validate,
        )
    emit(result)
    return 0


def cmd_inventory_validate(args) -> int:
    result = inventory.validate_inventory_files(args.output_dir, run_ansible=not args.no_ansible)
    emit(result)
    return 0 if result["ok"] else 2


def cmd_inventory_diff(args) -> int:
    with connect(args) as conn:
        result = inventory.diff_inventory(conn, args.schema, args.output_dir)
    emit(result)
    return 0 if result["in_sync"] else 2


def cmd_inventory_status(args) -> int:
    with connect(args) as conn:
        result = inventory.inventory_status(conn, args.schema, args.output_dir)
    emit(result)
    return 0 if result["in_sync"] else 2


# --- Phase D Part 1: read-only fleet monitoring (observer only) ---

def _monitor_load_env() -> None:
    monitor.load_env_file(ROOT / "secrets" / "neon-registry.env")
    monitor.load_env_file(ROOT / "secrets" / "neon-monitoring.env")


def _monitor_store(args):
    return monitor.MonitoringStore(registry.connect(args.monitor_db_url_env), args.monitor_schema)


def _monitor_config(args, one_shot: bool = False) -> monitor.MonitorConfig:
    policy = getattr(args, "wake_policy", None) or "episode"
    return monitor.MonitorConfig(
        schema=args.monitor_schema,
        ssh_interval=getattr(args, "ssh_interval", None) or 120,
        os_interval=getattr(args, "os_interval", None) or 300,
        runtime_interval=getattr(args, "runtime_interval", None) or 300,
        excluded_interval=getattr(args, "excluded_interval", None) or 300,
        stale_after=getattr(args, "stale_after", None) or 900,
        connect_timeout=getattr(args, "connect_timeout", None) or 10,
        max_workers=getattr(args, "max_workers", None) or 4,
        wake_enabled=(monitor.resolve_wake_enabled(policy, one_shot=one_shot)
                      and not getattr(args, "no_wake", False)),
        wake_policy=policy,
        wake_max_attempts=getattr(args, "wake_max_attempts", None) or 3,
        resume_timeout_seconds=getattr(args, "resume_timeout_seconds", None) or 45,
    )


def _wake_guard(args, cfg):
    """Per-node wake lease guard (existing lease table, scope wake:<node>).

    Owner identity matches the leadership identity when --runner-id is given,
    so a one-shot check on the leader host can adopt the loop's wake lease.
    Returns None when wake is disabled (pure classify behaviour preserved).
    """
    if not cfg.wake_enabled:
        return None
    import socket
    owner = getattr(args, "runner_id", None) or socket.gethostname()
    db_url_env = getattr(args, "wake_db_url_env", None) or leadership.DEFAULT_DB_URL_ENV
    return monitor.WakeLeaseGuard(owner=owner, db_url_env=db_url_env)


def _registry_nodes(args) -> list[dict] | None:
    try:
        with connect(args) as conn:
            return registry.list_nodes(conn, args.schema, include_deleted=False)
    except Exception:
        return None


def _merged_latest(args, store) -> tuple[list[dict], bool]:
    import datetime as dt
    cfg = _monitor_config(args)
    now = dt.datetime.now(dt.timezone.utc)
    latest = store.fetch_latest()
    nodes = _registry_nodes(args)
    rows: list[dict] = []
    reg_ids = set()
    for node in nodes or []:
        reg_ids.add(node["nodeId"])
        row = dict(latest.get(node["nodeId"]) or {})
        row.setdefault("node_id", node["nodeId"])
        row["registryLifecycleState"] = node.get("lifecycleState")
        row["enabled"] = node.get("enabled")
        rows.append(monitor.with_staleness(row, now, cfg) if row.get("observed_at") else
                    {**row, "health_state": None, "displayHealth": "UNKNOWN", "stale": True, "neverObserved": True})
    for nid, row in latest.items():
        if nid not in reg_ids:
            rows.append(monitor.with_staleness(dict(row), now, cfg))
    return rows, nodes is not None


def cmd_monitor_status(args) -> int:
    _monitor_load_env()
    store = _monitor_store(args)
    try:
        rows, registry_ok = _merged_latest(args, store)
    finally:
        store.conn.close()
    import datetime as dt
    counts: dict[str, int] = {}
    for r in rows:
        counts[r.get("displayHealth") or "UNKNOWN"] = counts.get(r.get("displayHealth") or "UNKNOWN", 0) + 1
    emit({
        "ok": True, "schema": args.monitor_schema,
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "registry_available": registry_ok,
        "note": "displayHealth is UNKNOWN when the latest observation is stale (never presented as healthy)",
        "counts_by_display_health": counts,
        "stale_count": sum(1 for r in rows if r.get("stale")),
        "nodes": rows,
    })
    return 0


def cmd_monitor_nodes(args) -> int:
    _monitor_load_env()
    store = _monitor_store(args)
    try:
        rows, registry_ok = _merged_latest(args, store)
    finally:
        store.conn.close()
    emit({"ok": True, "registry_available": registry_ok, "count": len(rows), "nodes": rows})
    return 0


def cmd_monitor_node(args) -> int:
    _monitor_load_env()
    store = _monitor_store(args)
    try:
        latest = store.fetch_latest([args.node_id])
        observations = store.list_observations(args.node_id, args.limit)
    finally:
        store.conn.close()
    import datetime as dt
    row = latest.get(args.node_id)
    result = {
        "ok": True, "nodeId": args.node_id,
        "latest": monitor.with_staleness(dict(row), dt.datetime.now(dt.timezone.utc), _monitor_config(args)) if row else None,
        "observations": observations,
    }
    nodes = _registry_nodes(args)
    if nodes is not None:
        result["registryNode"] = next((n for n in nodes if n["nodeId"] == args.node_id), None)
    emit(result)
    return 0


def cmd_monitor_events(args) -> int:
    _monitor_load_env()
    store = _monitor_store(args)
    try:
        events = store.list_events(args.limit)
    finally:
        store.conn.close()
    emit({"ok": True, "count": len(events), "events": events})
    return 0


def cmd_monitor_check(args) -> int:
    import datetime as dt
    _monitor_load_env()
    _recovery_load_env()
    cfg = _monitor_config(args, one_shot=True)
    with connect(args) as rconn:
        node = registry.get_node(rconn, args.schema, args.node, include_deleted=True)
    if not node:
        raise registry.RegistryError(f"node not found: {args.node}")
    store = _monitor_store(args)
    try:
        prev_map = store.fetch_latest([args.node])
        provider_states = monitor.fetch_provider_states() if args.provider_state else {}
        ts_evidence = monitor.fetch_tailscale_evidence() if args.tailscale_evidence else {}
        prober = monitor.SshProber(node, cfg)
        now = dt.datetime.now(dt.timezone.utc)
        row = monitor.evaluate_node(
            node, prober,
            provider_state=provider_states.get((node.get("metadata") or {}).get("instabox_id"))
            or provider_states.get((node.get("metadata") or {}).get("instabox_name")),
            guest_evidence=ts_evidence.get((node.get("metadata") or {}).get("instabox_name"))
            or ts_evidence.get((node.get("metadata") or {}).get("instabox_id"))
            or ts_evidence.get(args.node),
            prev=prev_map.get(args.node), config=cfg, source="manual", now=now,
            do_os=args.os, do_runtime=args.runtime, wake_guard=_wake_guard(args, cfg),
        )
        persisted = store.persist_batch([row], prev_map, cfg) if not args.no_persist else {"skipped": True}
    finally:
        store.conn.close()
    probed = row["ssh_state"] not in ("skipped", "not_applicable")
    emit({"ok": True, "nodeId": args.node, "probed": probed,
          "note": "sleeping/disabled/maintenance nodes are never probed" if not probed else None,
          "observation": row, "persisted": persisted})
    return 0


# --- Controller leadership (single-leader fencing over the execution lease) ---

def cmd_leadership_status(args) -> int:
    _recovery_load_env()
    result = leadership.leadership_status(db_url_env=args.leadership_db_url_env)
    emit(result)
    return 0 if result.get("ok") else 2


# --- Activity agent (bounded CPU/memory experiment; independent of controller) ---

def cmd_activity_status(args) -> int:
    emit({"ok": True, **activity_agent.agent_status()})
    return 0


def cmd_activity_run(args) -> int:
    config = activity_agent.ActivityConfig(
        cpu_percent=args.cpu_percent, memory_mb=args.memory_mb,
        duration_minutes=args.duration_minutes)
    try:
        if args.dry_run:
            emit(activity_agent.dry_run_report(config))
            return 0
        summary = activity_agent.ActivityAgent(config).run(
            emit=lambda line: print(line, file=sys.stderr))
    except activity_agent.ActivityError as exc:
        emit({"ok": False, "error": str(exc)})
        return 2
    emit({"ok": True, "summary": summary})
    return 0


def cmd_activity_stop(args) -> int:
    emit({"ok": True, **activity_agent.stop_agent()})
    return 0


# --- Controller rotation (experiment; dry-run default, one candidate max) ---

def _rotation_load_env() -> None:
    _monitor_load_env()
    _recovery_load_env()


def _rotation_store(args):
    return rotation_mod.RotationStore(registry.connect(args.control_db_url_env),
                                      args.control_schema)


def _rotation_config(args) -> rotation_mod.RotationConfig:
    return rotation_mod.RotationConfig(
        min_interval_seconds=args.min_interval_seconds,
        max_interval_seconds=args.max_interval_seconds,
        wake_policy=(args.wake_policy or "NONE").upper(),
        required_capability=args.required_capability or "ANSIBLE_RUNNER",
        transfer_timeout_seconds=args.transfer_timeout_seconds,
        pinned_candidate=getattr(args, "pinned_candidate", None))


def _rotation_inputs(args):
    """Registry nodes + latest monitoring rows (read-only; never probes)."""
    with connect(args) as rconn:
        nodes = registry.list_nodes(rconn, args.schema, include_deleted=False)
    store = _monitor_store(args)
    try:
        latest = store.fetch_latest()
    finally:
        store.conn.close()
    return nodes, latest


def _rotation_resolve_current(args, nodes, state) -> str | None:
    if getattr(args, "current_node", None):
        return args.current_node
    if state and state.get("current_controller"):
        return state["current_controller"]
    for node in nodes:
        if monitor.is_local_node(node):
            return node.get("nodeId")
    return None


def cmd_rotation_status(args) -> int:
    import datetime as dt
    _rotation_load_env()
    store = _rotation_store(args)
    try:
        state = store.load_state()
        counts = store.counts_by_candidate()
    finally:
        store.close()
    nodes, latest = _rotation_inputs(args)
    _rotation_load_env()
    leader = leadership.leadership_status(db_url_env=args.control_db_url_env)
    current_id = _rotation_resolve_current(args, nodes, state)
    cfg = _rotation_config(args)
    now = dt.datetime.now(dt.timezone.utc)
    plan = rotation_mod.plan_rotation(
        state, nodes, latest, now=now, config=cfg,
        current_controller_id=current_id,
        history_counts=counts, rng=__import__("random").Random(0))
    sessions = {nid: rotation_mod.session_summary(nid, latest.get(nid))
                for nid in ([current_id] if current_id else []) +
                ([plan.get("candidate_id")] if plan.get("candidate_id") else [])}
    leader_active = bool(leader.get("leader_active"))
    degraded = (not leader_active) or (state or {}).get("state") == "HANDOVER_FAILED"
    emit({"ok": True, "rotation_state": state, "leadership": leader,
          "current_leader": leader.get("holder") if leader_active else None,
          "leadership_generation": leader.get("generation") if leader_active else None,
          "leader_active": leader_active,
          "next_rotation_time": (state or {}).get("next_handover_at"),
          "selected_candidate": plan.get("candidate_id"),
          "candidate_readiness": plan.get("candidate_readiness"),
          "wake_required": plan.get("wake_required", False),
          "monitoring_degraded": degraded,
          "plan": plan, "candidate_handover_counts": counts, "sessions": sessions,
          "note": "status uses persisted observations only; no VM is probed or woken"})
    return 0


def cmd_rotation_plan(args) -> int:
    import datetime as dt
    import random as _random
    _rotation_load_env()
    store = _rotation_store(args)
    try:
        state = store.load_state()
        counts = store.counts_by_candidate()
    finally:
        store.close()
    nodes, latest = _rotation_inputs(args)
    cfg = _rotation_config(args)
    rng = _random.Random(args.schedule_seed) if args.schedule_seed is not None else _random.Random(0)
    plan = rotation_mod.plan_rotation(
        state, nodes, latest, now=dt.datetime.now(dt.timezone.utc), config=cfg,
        current_controller_id=_rotation_resolve_current(args, nodes, state),
        history_counts=counts, rng=rng)
    emit({"ok": True, "dry_run": True, "plan": plan,
          "note": "plan is read-only: no schedule persisted, no wake, no leadership change"})
    return 0


def cmd_rotation_candidate(args) -> int:
    import datetime as dt
    import random as _random
    _rotation_load_env()
    store = _rotation_store(args)
    try:
        state = store.load_state()
        counts = store.counts_by_candidate()
    finally:
        store.close()
    nodes, latest = _rotation_inputs(args)
    cfg = _rotation_config(args)
    rng = _random.Random(args.schedule_seed) if args.schedule_seed is not None else _random.Random(0)
    current_id = _rotation_resolve_current(args, nodes, state)
    candidate, excluded = rotation_mod.select_candidate(
        nodes, cfg, current_controller_id=current_id,
        now=dt.datetime.now(dt.timezone.utc),
        last_candidate=(state or {}).get("last_candidate"),
        last_failed_candidate=(state or {}).get("last_candidate"),
        last_failed_at=(state or {}).get("last_candidate_failed_at"),
        history_counts=counts, rng=rng)
    ready, reason = (rotation_mod.readiness(
        latest.get(candidate["nodeId"]), now=dt.datetime.now(dt.timezone.utc),
        stale_after_seconds=cfg.stale_after_seconds) if candidate else (False, "no_candidate"))
    emit({"ok": True, "dry_run": True,
          "candidate_id": candidate.get("nodeId") if candidate else None,
          "candidate_ready": ready, "readiness_reason": reason,
          "excluded": excluded,
          "note": "preview only: nothing persisted, nobody woken"})
    return 0


def cmd_rotation_history(args) -> int:
    _rotation_load_env()
    store = _rotation_store(args)
    try:
        history = store.list_history(args.limit)
        state = store.load_state()
    finally:
        store.close()
    emit({"ok": True, "rotation_state": state, "count": len(history), "history": history})
    return 0


def cmd_rotation_run(args) -> int:
    import datetime as dt
    import random as _random
    import socket as _socket
    if args.execute and args.dry_run:
        emit({"ok": False, "error": "choose --execute or --dry-run, not both"})
        return 2
    _rotation_load_env()
    cfg = _rotation_config(args)
    try:
        cfg.validate()
    except rotation_mod.RotationError as exc:
        emit({"ok": False, "error": str(exc)})
        return 2
    nodes, latest = _rotation_inputs(args)
    store = _rotation_store(args)
    try:
        state = store.load_state()
        rng = _random.Random(args.schedule_seed) if args.schedule_seed is not None else _random.Random()
        now = dt.datetime.now(dt.timezone.utc)
        current_id = _rotation_resolve_current(args, nodes, state)
        dry_run = not args.execute
        ops = wake_fn = wake_mutex = None
        mon_store = None
        if not dry_run:
            identity = _socket.gethostname()
            ops = rotation_mod.LeaseLeadershipOps(
                owner=identity, runner_id=identity,
                db_url_env=args.control_db_url_env)
            wake_mutex = rotation_mod.RotationWakeMutex(
                owner=identity, db_url_env=args.control_db_url_env)
            mon_cfg = monitor.MonitorConfig(wake_policy="episode")
            mon_store = _monitor_store(args)

            def wake_fn(candidate, prev_row, _cfg=mon_cfg, _store=mon_store):  # noqa: B023
                import datetime as _dt
                prev_map = {candidate["nodeId"]: prev_row} if prev_row else {}
                prober = monitor.SshProber(candidate, _cfg)
                row = monitor.evaluate_node(
                    candidate, prober, provider_state=None, prev=prev_row,
                    config=_cfg, source="rotation_wake",
                    now=_dt.datetime.now(_dt.timezone.utc),
                    wake_guard=monitor.WakeLeaseGuard(
                        owner=identity, db_url_env=args.control_db_url_env))
                _store.persist_batch([row], prev_map, _cfg)
                return row

        try:
            result = rotation_mod.execute_rotation(
                store, nodes=nodes, latest_by_id=latest, now=now, config=cfg,
                current_controller_id=current_id, leadership_ops=ops,
                wake_fn=wake_fn, wake_mutex=wake_mutex, dry_run=dry_run, rng=rng)
        except rotation_mod.RotationError as exc:
            emit({"ok": False, "error": str(exc)})
            return 2
        finally:
            if mon_store is not None:
                mon_store.conn.close()
    finally:
        store.close()
    emit({"ok": True, "dry_run": dry_run, "result": result,
          "note": ("dry-run: no state persisted, no wake, no leadership change"
                   if dry_run else "real rotation step executed under leadership fencing")})
    return 0 if result.get("ok") else 2


def cmd_monitor_run(args) -> int:
    import datetime as dt
    import random as _random
    import socket as _socket
    import sys as _sys
    import time as _time
    monitor.assert_active_controller(args.active_controller)
    _monitor_load_env()
    cfg = _monitor_config(args)
    rng = _random.Random()
    lock_fd = monitor.acquire_single_instance_lock()
    monitor.install_sigterm_handler()
    if getattr(args, "leadership_wait", False) and not getattr(args, "leadership", False):
        print("monitor: ERROR --leadership-wait requires --leadership", file=_sys.stderr)
        monitor.release_single_instance_lock(lock_fd)
        return 2
    store = _monitor_store(args)
    if getattr(args, "node", None):
        with connect(args) as rconn:
            known_nodes = registry.list_nodes(rconn, args.schema, include_deleted=False)
        if not [n for n in known_nodes
                if n.get("nodeId") == args.node or n.get("name") == args.node]:
            print(f"monitor: ERROR --node {args.node} not found in registry; refusing to run",
                  file=_sys.stderr)
            store.conn.close()
            monitor.release_single_instance_lock(lock_fd)
            return 2
        print(f"monitor: restricted to node={args.node}", file=_sys.stderr)
    leader = None
    if getattr(args, "leadership", False):
        # Fail closed: without controller leadership this process must not
        # write observations. Lease env shares the control DB connection var.
        _recovery_load_env()
        identity = args.runner_id or _socket.gethostname()
        leader = leadership.ControllerLeadership(
            owner=identity, runner_id=identity,
            ttl_seconds=args.leadership_ttl,
            db_url_env=args.leadership_db_url_env)
        def acquire_leadership(context: str, initial_delay: float = 0.0) -> dict:
            """Acquire controller leadership via the existing lease session.

            In standby (--leadership-wait) mode, poll until held; no
            monitoring work happens before this returns ok. Otherwise a
            single attempt (fail closed). KeyboardInterrupt propagates.
            """
            if initial_delay > 0:
                _time.sleep(initial_delay)
            acquired = leader.acquire()
            if acquired.get("ok") or not getattr(args, "leadership_wait", False):
                return acquired
            print(f"monitor: standby ({context}) waiting for controller leadership "
                  f"(reason={acquired.get('reason')})", file=_sys.stderr)
            # Startup standby polls slowly (60 s): the guest is meant to
            # idle-pause while waiting, and frequent DB polls are network
            # activity that could reset its idle timer. After an actual
            # leadership loss this guest is awake and just led, so poll
            # faster (10 s) to take a future turn promptly.
            poll_s = 60 if context == "startup" else 10
            while not acquired.get("ok"):
                _time.sleep(poll_s)
                acquired = leader.acquire()
            return acquired

        try:
            acquired = acquire_leadership("startup")
        except KeyboardInterrupt:
            print("monitor: standby stopped before acquiring leadership; exiting cleanly",
                  file=_sys.stderr)
            store.conn.close()
            monitor.release_single_instance_lock(lock_fd)
            return 0
        if not acquired.get("ok"):
            print(f"monitor: ERROR could not acquire controller leadership "
                  f"({acquired.get('reason')}); refusing to run (fail closed)",
                  file=_sys.stderr)
            emit({"ok": False, "error": "leadership_acquire_failed",
                  "reason": acquired.get("reason"), "scope": leadership.SCOPE})
            store.conn.close()
            monitor.release_single_instance_lock(lock_fd)
            return 2
        print(f"monitor: controller leadership acquired generation={leader.generation} "
              f"ttl={args.leadership_ttl}s", file=_sys.stderr)
    _recovery_load_env()
    wake_guard = _wake_guard(args, cfg)
    print(f"monitor: wake_policy={cfg.wake_policy} wake_enabled={cfg.wake_enabled}", file=_sys.stderr)
    due: dict[str, dt.datetime] = {}
    last_os: dict[str, dt.datetime] = {}
    last_runtime: dict[str, dt.datetime] = {}

    def cycle(now: dt.datetime, source: str = "scheduler") -> None:
        with connect(args) as rconn:
            nodes = monitor.target_nodes(
                registry.list_nodes(rconn, args.schema, include_deleted=False))
        if getattr(args, "node", None):
            nodes = [n for n in nodes
                     if n.get("nodeId") == args.node or n.get("name") == args.node]
        due_nodes = [n for n in nodes if due.get(n["nodeId"], now) <= now]
        if not due_nodes:
            return
        prev_map = store.fetch_latest([n["nodeId"] for n in due_nodes])
        provider_states = monitor.fetch_provider_states() if args.provider_state else {}
        ts_evidence = monitor.fetch_tailscale_evidence() if args.tailscale_evidence else {}
        rows = monitor.run_cycle(
            due_nodes, prev_map, cfg,
            prober_factory=lambda node: monitor.SshProber(node, cfg),
            provider_states=provider_states, source=source, now=now,
            allow_probe=not args.no_probe, guest_evidence=ts_evidence,
            wake_guard=None if args.no_probe else wake_guard,
        )
        by_id = {n["nodeId"]: n for n in due_nodes}
        for row in rows:
            if row["ssh_state"] != "ok" or args.no_probe:
                continue
            nid = row["node_id"]
            prober = None
            if (now - last_os.get(nid, now - dt.timedelta(seconds=cfg.os_interval))).total_seconds() >= cfg.os_interval:
                prober = prober or monitor.SshProber(by_id[nid], cfg)
                row["metrics"].update(monitor.parse_os_metrics(prober.collect_os_text()))
                last_os[nid] = now
            if (now - last_runtime.get(nid, now - dt.timedelta(seconds=cfg.runtime_interval))).total_seconds() >= cfg.runtime_interval:
                prober = prober or monitor.SshProber(by_id[nid], cfg)
                state, detail, version = prober.collect_runtime()
                row["runtime_state"] = state
                row["metrics"]["runtime_detail"] = detail
                if version:
                    row["metrics"]["docker_server_version"] = version
                last_runtime[nid] = now
        try:
            saved = store.persist_batch(rows, prev_map, cfg)
            print(f"monitor: cycle nodes={len(rows)} saved={saved}", file=_sys.stderr)
        except Exception as exc:
            print(f"monitor: WARNING database write failed ({exc}); cycle dropped, will retry next cycle",
                  file=_sys.stderr)
        for row in rows:
            nid = row["node_id"]
            delay = monitor.schedule_delay(row, cfg, rng)
            due[nid] = now + dt.timedelta(seconds=delay)

    prev_wall_ts: float | None = None
    prev_mono: float | None = None
    try:
        while True:
            wall_ts = _time.time()
            mono = _time.monotonic()
            source = "scheduler"
            if prev_wall_ts is not None:
                gap_s = monitor.loop_resume_gap(
                    prev_wall_ts, prev_mono, wall_ts, mono,
                    drift_threshold_s=float(getattr(cfg, "resume_gap_threshold", 60)),
                    stall_threshold_s=float(getattr(cfg, "resume_stall_threshold", 90)))
                if gap_s > 0:
                    print(f"monitor: resume detected after ~{gap_s:.0f}s sandbox pause; "
                          "running catch-up cycle (no backfill for the paused gap)",
                          file=_sys.stderr)
                    due.clear()
                    last_os.clear()
                    last_runtime.clear()
                    source = "scheduler_catchup"
            prev_wall_ts, prev_mono = wall_ts, mono
            if leader is not None:
                # Fencing check every iteration (covers sandbox resume: a
                # lease that expired during the pause must be reacquired
                # under a new generation before any further writes).
                hb = leader.heartbeat()
                if not hb.get("ok"):
                    if getattr(args, "leadership_wait", False):
                        # Continuous-service standby: return to standby and
                        # wait for a future turn instead of exiting (or
                        # reacquiring aggressively — the initial delay must
                        # exceed the incoming candidate's startup poll
                        # cadence (60 s) so its standby wins the released
                        # lease first; transfer timeout covers the wait).
                        print(f"monitor: leadership lost ({hb.get('reason')}); "
                              "returning to standby", file=_sys.stderr)
                        acquire_leadership("after leadership loss", initial_delay=90)
                        print(f"monitor: leadership reacquired generation={leader.generation}",
                              file=_sys.stderr)
                    else:
                        print(f"monitor: leadership lost ({hb.get('reason')}); "
                              "attempting reacquire under a new generation",
                              file=_sys.stderr)
                        reacq = leader.reacquire()
                        if not reacq.get("ok"):
                            print(f"monitor: ERROR leadership reacquire failed "
                                  f"({reacq.get('reason')}); exiting (fail closed)",
                                  file=_sys.stderr)
                            return 2
                        print(f"monitor: leadership reacquired generation={leader.generation}",
                              file=_sys.stderr)
            try:
                cycle(dt.datetime.now(dt.timezone.utc), source=source)
            except Exception as exc:
                if args.once:
                    raise
                print(f"monitor: WARNING cycle failed ({exc}); reconnecting store "
                      "and continuing after backoff", file=_sys.stderr)
                try:
                    store.conn.close()
                except Exception:
                    pass
                try:
                    store.conn = _monitor_store(args).conn
                except Exception as exc2:
                    print(f"monitor: WARNING store reconnect failed ({exc2}); "
                          "retrying next cycle", file=_sys.stderr)
                _time.sleep(30)
                continue
            if args.once:
                break
            now = dt.datetime.now(dt.timezone.utc)
            future = [t for t in due.values() if t > now]
            sleep_s = 5.0 if not future else max(1.0, min(30.0, (min(future) - now).total_seconds()))
            _time.sleep(sleep_s)
    except KeyboardInterrupt:
        print("monitor: shutdown requested; exiting cleanly", file=_sys.stderr)
    finally:
        if leader is not None and leader.is_leader:
            try:
                leader.release()
            except Exception:
                pass
        store.conn.close()
        monitor.release_single_instance_lock(lock_fd)
    return 0

# --- Phase E Part 1: recovery policy + persistent jobs (no execution) ---

def _recovery_load_env() -> None:
    monitor.load_env_file(ROOT / "secrets" / "neon-registry.env")
    monitor.load_env_file(ROOT / "secrets" / "neon-monitoring.env")
    monitor.load_env_file(ROOT / "secrets" / "neon-lease.env")


def _recovery_jobs_store(args):
    return recovery_jobs.RecoveryJobsStore(
        registry.connect(args.control_db_url_env), args.control_schema)


def _recovery_nodes_and_latest(args):
    _recovery_load_env()
    with connect(args) as rconn:
        nodes = registry.list_nodes(rconn, args.schema, include_deleted=False)
    mstore = monitor.MonitoringStore(registry.connect(monitor.DEFAULT_DB_URL_ENV), args.monitor_schema)
    try:
        latest = mstore.fetch_latest()
    finally:
        mstore.conn.close()
    return nodes, latest


def cmd_recovery_status(args) -> int:
    _recovery_load_env()
    store = _recovery_jobs_store(args)
    try:
        counts = store.counts_by_status()
        recent = store.list_jobs(limit=10)
    finally:
        store.conn.close()
    emit({"ok": True, "schema": args.control_schema, "counts_by_status": counts, "recent": recent})
    return 0


def cmd_recovery_jobs(args) -> int:
    _recovery_load_env()
    store = _recovery_jobs_store(args)
    try:
        jobs = store.list_jobs(status=args.status, node_id=args.node, limit=args.limit)
    finally:
        store.conn.close()
    emit({"ok": True, "count": len(jobs), "jobs": jobs})
    return 0


def cmd_recovery_evaluate(args) -> int:
    import datetime as dt
    cfg = recovery_policy.RecoveryPolicyConfig(
        required_consecutive_failures=args.required_failures,
        stale_seconds=args.stale_seconds,
        cooldown_seconds=args.cooldown_seconds,
    )
    nodes, latest = _recovery_nodes_and_latest(args)
    now = dt.datetime.now(dt.timezone.utc)
    decisions = recovery_policy.evaluate_all(nodes, latest, cfg, now)
    created, skipped = [], []
    store = None
    try:
        if not args.dry_run:
            store = _recovery_jobs_store(args)
        for d in decisions:
            if d["action"] != "create":
                skipped.append({"node_id": d["node_id"], "reason": d["reason"]})
                continue
            if args.dry_run:
                skipped.append({"node_id": d["node_id"], "reason": "dry-run: would create", "would_create": True})
                continue
            last_at = store.last_job_at(d["node_id"], d["job_type"])
            if last_at is not None and (now - last_at).total_seconds() < cfg.cooldown_seconds:
                skipped.append({"node_id": d["node_id"], "reason": f"cooldown ({cfg.cooldown_seconds}s since last job)"})
                continue
            row, existing = store.create_job_if_absent(d)
            if row:
                created.append(row)
            else:
                skipped.append({"node_id": d["node_id"],
                                "reason": f"active job already exists (id={existing['job_id'] if existing else '?'} status={existing['status'] if existing else '?'})"})
    finally:
        if store:
            store.conn.close()
    emit({"ok": True, "dry_run": args.dry_run, "created": len(created), "created_jobs": created,
          "skipped": skipped, "decisions": decisions})
    return 0


def cmd_recovery_claim(args) -> int:
    import datetime as dt
    import socket
    import uuid as _uuid
    monitor.assert_active_controller(args.active_controller)
    _recovery_load_env()
    worker = args.worker_id or socket.gethostname()
    store = _recovery_jobs_store(args)
    try:
        if getattr(args, "leadership", False):
            # Claim under controller leadership: the job records the
            # leadership generation, so only the current leader (same
            # generation) can execute it. Leadership is NOT released here:
            # the holding leader adopts it again to execute. If this CLI
            # acquired it fresh, it expires after --ttl if unused.
            leader, lres, mode = leadership.ensure_leadership(
                owner=worker, ttl_seconds=args.ttl,
                db_url_env=args.control_db_url_env)
            if leader is None:
                emit({"ok": False, "error": "leadership_required",
                      "reason": lres.get("reason"), "mode": mode,
                      "holder": lres.get("holder")})
                return 2
            job = store.claim_next(worker, leader.fencing_generation, args.ttl,
                                   dt.datetime.now(dt.timezone.utc))
            emit({"ok": True, "claimed": job, "mode": "leadership",
                  "leadership_mode": mode,
                  "lease_generation": leader.fencing_generation,
                  "leadership_generation": leader.fencing_generation,
                  "worker_id": worker})
            return 0
        job_uuid = str(_uuid.uuid4())
        lease = exec_lease.acquire(args.lease_scope, job_uuid, worker, "recovery-claim",
                                   args.ttl, db_url_env=args.control_db_url_env)
        if not lease.get("ok"):
            emit({"ok": False, "error": f"could not acquire execution lease: {lease.get('reason')}",
                  "lease_scope": args.lease_scope})
            return 2
        try:
            job = store.claim_next(worker, int(lease["generation"]), args.ttl,
                                   dt.datetime.now(dt.timezone.utc))
        finally:
            try:
                exec_lease.release(args.lease_scope, job_uuid, "recovery-claim",
                                   int(lease["generation"]), db_url_env=args.control_db_url_env)
            except Exception:
                pass
    finally:
        store.conn.close()
    emit({"ok": True, "claimed": job, "lease_generation": lease["generation"], "lease_scope": args.lease_scope})
    return 0


def cmd_recovery_execute(args) -> int:
    """Phase H minimal executor: lease-guarded claim + simulation execution."""
    import datetime as dt
    import socket
    import uuid as _uuid
    monitor.assert_active_controller(args.active_controller)
    if not args.simulation:
        emit({"ok": False, "error": "Phase H minimal executor supports simulation mode only; "
                                    "pass --simulation (no real recovery actions are registered)"})
        return 2
    _recovery_load_env()
    worker = args.worker_id or socket.gethostname()
    lease = None
    job_uuid = None
    leader = None
    leader_mode = None
    if getattr(args, "leadership", False):
        # Execute under controller leadership: adopted sessions keep the
        # generation the job was claimed under; fresh acquisitions claim
        # and execute in this one invocation, then release.
        leader, lres, leader_mode = leadership.ensure_leadership(
            owner=worker, ttl_seconds=args.ttl,
            db_url_env=args.control_db_url_env)
        if leader is None:
            emit({"ok": False, "error": "leadership_required",
                  "reason": lres.get("reason"), "mode": leader_mode,
                  "holder": lres.get("holder")})
            return 2
        generation = leader.fencing_generation
    else:
        job_uuid = str(_uuid.uuid4())
        lease = exec_lease.acquire(args.lease_scope, job_uuid, worker, "recovery-execute",
                                   args.ttl, db_url_env=args.control_db_url_env)
        if not lease.get("ok"):
            emit({"ok": False, "error": f"could not acquire execution lease: {lease.get('reason')}",
                  "lease_scope": args.lease_scope})
            return 2
        generation = int(lease["generation"])
    store = _recovery_jobs_store(args)
    mstore = monitor.MonitoringStore(registry.connect(monitor.DEFAULT_DB_URL_ENV), args.monitor_schema)
    try:
        def verifier(job, action_result, now):
            latest = mstore.fetch_latest([job["node_id"]]).get(job["node_id"])
            if not latest:
                return {"verified": False, "detail": "no monitoring observation for node"}
            observed = recovery_executor._as_dt(latest.get("observed_at"))
            fresh = observed is not None and (now - observed).total_seconds() <= 900
            health = latest.get("health_state")
            return {"verified": bool(fresh and health in ("AVAILABLE", "BUSY")),
                    "health_state": health, "fresh": fresh,
                    "observed_at": observed.isoformat() if observed else None,
                    "detail": f"latest monitoring health={health} fresh={fresh}"}

        executor = recovery_executor.RecoveryExecutor(store, verifier=verifier,
                                                      max_attempts=args.max_attempts)
        outcome = executor.execute_next(worker, generation, args.ttl,
                                        dt.datetime.now(dt.timezone.utc))
    finally:
        try:
            mstore.conn.close()
        finally:
            store.conn.close()
            try:
                if lease is not None:
                    exec_lease.release(args.lease_scope, job_uuid, "recovery-execute",
                                       generation, db_url_env=args.control_db_url_env)
                elif leader is not None and leader_mode == "acquired":
                    leader.release()
            except Exception:
                pass
    emit({"ok": True, "simulated": True, "outcome": outcome,
          "lease_generation": generation, "lease_scope": args.lease_scope,
          "mode": "leadership" if leader is not None else "execution_lease",
          "leadership_mode": leader_mode,
          "leadership_generation": generation if leader is not None else None})
    return 0


def add_monitor_conns(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--schema", default=registry.DEFAULT_SCHEMA)
    parser.add_argument("--db-url-env", default=registry.DEFAULT_DB_URL_ENV)
    parser.add_argument("--monitor-schema", default=monitor.DEFAULT_SCHEMA)
    parser.add_argument("--monitor-db-url-env", default=monitor.DEFAULT_DB_URL_ENV)


def add_node_selection(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("node_id")


def add_connection_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--ssh-command", help="Parse connection facts from an ssh command without executing it")
    parser.add_argument("--ansible-host")
    parser.add_argument("--ansible-port", type=int)
    parser.add_argument("--ansible-user")
    parser.add_argument("--ansible-connection", default=None,
                        help="Ansible connection plugin (default: ssh; use local for the controller)")
    parser.add_argument("--private-key-ref", help="Repository-relative or absolute private key path")
    parser.add_argument("--known-hosts-ref", default="secrets/ssh/known_hosts")
    parser.add_argument("--host-key-policy", default="accept-new")
    parser.add_argument("--extra-var", action="append", default=[], metavar="KEY=VALUE")


def add_node_output(parser: argparse.ArgumentParser) -> None:
    add_output_options(parser)
    parser.add_argument("--schema", default=registry.DEFAULT_SCHEMA)
    parser.add_argument("--db-url-env", default=registry.DEFAULT_DB_URL_ENV)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="infra", description="Infrastructure registry and inventory manager")
    sub = parser.add_subparsers(dest="command", required=True)

    node = sub.add_parser("node", help="Manage infrastructure nodes")
    node_sub = node.add_subparsers(dest="node_command", required=True)

    register = node_sub.add_parser("register", help="Register or update a node")
    register.add_argument("name", help="Stable logical node name")
    register.add_argument("--node-id", help="Stable node ID (default: name)")
    register.add_argument("--display-name")
    register.add_argument("--provider", help="Provider label (default inferred from ansible host)")
    register.add_argument("--region")
    register.add_argument("--environment", default="PERSONAL")
    register.add_argument("--runtime", default="DOCKER")
    register.add_argument("--lifecycle-state", default="REGISTERED")
    register.add_argument("--label", action="append", default=[], metavar="KEY=VALUE")
    register.add_argument("--label-role", help="Convenience label role=<value>")
    register.add_argument("--capability", action="append", default=[])
    register.add_argument("--metadata", action="append", default=[], metavar="KEY=VALUE")
    register.add_argument("--controller-eligible", action="store_true")
    register.add_argument("--scheduling-eligible", action=argparse.BooleanOptionalAction, default=True)
    register.add_argument("--enabled", action=argparse.BooleanOptionalAction, default=True)
    register.add_argument("--maintenance", action="store_true")
    register.add_argument("--cpu-cores", type=int)
    register.add_argument("--memory-mb", type=int)
    register.add_argument("--root-disk-gb", type=float)
    register.add_argument("--data-disk-gb", type=float)
    register.add_argument("--update", action=argparse.BooleanOptionalAction, default=True)
    add_connection_args(register)
    add_node_output(register)
    register.set_defaults(func=cmd_node_register)

    update = node_sub.add_parser("update", help="Update node fields")
    add_node_selection(update)
    update.add_argument("--display-name")
    update.add_argument("--provider")
    update.add_argument("--region")
    update.add_argument("--environment")
    update.add_argument("--runtime")
    update.add_argument("--lifecycle-state")
    update.add_argument("--enabled", action=argparse.BooleanOptionalAction, default=None)
    update.add_argument("--scheduling-eligible", action=argparse.BooleanOptionalAction, default=None)
    update.add_argument("--maintenance-mode", action=argparse.BooleanOptionalAction, default=None)
    update.add_argument("--controller-eligible", action=argparse.BooleanOptionalAction, default=None)
    update.add_argument("--cpu-cores", type=int)
    update.add_argument("--memory-mb", type=int)
    update.add_argument("--root-disk-gb", type=float)
    update.add_argument("--data-disk-gb", type=float)
    update.add_argument("--label", action="append", default=[], metavar="KEY=VALUE")
    update.add_argument("--replace-labels", action="store_true")
    update.add_argument("--capability", action="append", default=[])
    update.add_argument("--metadata", action="append", default=[], metavar="KEY=VALUE")
    update.add_argument("--connection-change", action="store_true",
                        help="Apply connection arguments as a connection update")
    add_connection_args(update)
    add_node_output(update)
    update.set_defaults(func=cmd_node_update)

    listing = node_sub.add_parser("list", help="List nodes")
    listing.add_argument("--include-deleted", action="store_true")
    listing.add_argument("--enabled", action="store_true")
    listing.add_argument("--disabled", action="store_true")
    listing.add_argument("--environment")
    listing.add_argument("--runtime")
    listing.add_argument("--schema", default=registry.DEFAULT_SCHEMA)
    listing.add_argument("--db-url-env", default=registry.DEFAULT_DB_URL_ENV)
    listing.set_defaults(func=cmd_node_list)

    get = node_sub.add_parser("get", help="Get a node")
    add_node_selection(get)
    get.add_argument("--include-deleted", action="store_true")
    get.add_argument("--schema", default=registry.DEFAULT_SCHEMA)
    get.add_argument("--db-url-env", default=registry.DEFAULT_DB_URL_ENV)
    get.set_defaults(func=cmd_node_get)

    for name, action in (
        ("enable", registry.enable_node), ("disable", registry.disable_node),
        ("drain", registry.drain_node), ("undrain", registry.undrain_node),
        ("maintenance", registry.maintenance_node), ("deregister", registry.deregister_node),
        ("remove", registry.deregister_node),
        ("restore", registry.restore_node),
        ("enter-maintenance", registry.enter_maintenance),
        ("exit-maintenance", registry.exit_maintenance),
        ("set-available", registry.set_available),
        ("set-busy", registry.set_busy),
        ("set-sleeping", registry.set_sleeping),
        ("set-suspect", registry.set_suspect),
        ("set-unavailable", registry.set_unavailable),
    ):
        cmd = node_sub.add_parser(name, help=f"{name} a node")
        add_node_selection(cmd)
        add_node_output(cmd)
        cmd.set_defaults(func=lambda args, action=action: cmd_node_action(args, action))

    validate = node_sub.add_parser("validate", help="Validate one node")
    add_node_selection(validate)
    validate.add_argument("--schema", default=registry.DEFAULT_SCHEMA)
    validate.add_argument("--db-url-env", default=registry.DEFAULT_DB_URL_ENV)
    def validate_one(args):
        with connect(args) as conn:
            result = registry.validate_node(conn, args.schema, args.node_id)
        emit(result)
        return 0 if result["ok"] else 2
    validate.set_defaults(func=validate_one)

    delete = node_sub.add_parser("delete", help="Hard-purge a node from the registry (irreversible; prefer remove/deregister)")
    add_node_selection(delete)
    delete.add_argument("--confirm", required=True, metavar="NODE_ID",
                        help="Confirmation: repeat the node ID to permanently purge it")
    add_node_output(delete)
    def cmd_node_delete(args):
        if args.confirm != args.node_id:
            raise registry.RegistryError(
                f"--confirm {args.confirm!r} does not match node {args.node_id!r}; refusing to purge")
        with connect(args) as conn:
            result = registry.delete_node(conn, args.schema, args.node_id)
            if args.sync:
                result["inventory"] = inventory.sync_inventory(
                    conn, args.schema, args.output_dir, source="node-delete",
                    note=f"purged {args.node_id}", validate=not args.no_validate,
                )
        emit(result)
        return 0
    delete.set_defaults(func=cmd_node_delete)

    transitions = node_sub.add_parser("transitions", help="Show valid lifecycle transitions for a node")
    add_node_selection(transitions)
    transitions.add_argument("--schema", default=registry.DEFAULT_SCHEMA)
    transitions.add_argument("--db-url-env", default=registry.DEFAULT_DB_URL_ENV)
    def show_transitions(args):
        with connect(args) as conn:
            node = registry.get_node(conn, args.schema, args.node_id, include_deleted=True)
        if not node:
            emit({"ok": False, "error": f"node not found: {args.node_id}"})
            return 2
        current = node.get("lifecycleState", "REGISTERED")
        valid = registry.get_valid_transitions(current)
        emit({"ok": True, "nodeId": args.node_id, "currentState": current, "validTransitions": valid})
        return 0
    transitions.set_defaults(func=show_transitions)

    desired = node_sub.add_parser("desired", help="Set desired state for a node")
    add_node_selection(desired)
    desired.add_argument("--desired-enabled", action=argparse.BooleanOptionalAction)
    desired.add_argument("--desired-scheduling-eligible", action=argparse.BooleanOptionalAction)
    desired.add_argument("--desired-maintenance-mode", action=argparse.BooleanOptionalAction)
    desired.add_argument("--desired-controller-eligible", action=argparse.BooleanOptionalAction)
    desired.add_argument("--desired-runtime")
    desired.add_argument("--desired-lifecycle-state")
    desired.add_argument("--desired-cpu-cores", type=int)
    desired.add_argument("--desired-memory-mb", type=int)
    desired.add_argument("--desired-root-disk-gb", type=float)
    desired.add_argument("--desired-data-disk-gb", type=float)
    add_node_output(desired)
    def cmd_node_desired(args):
        desired = {}
        for key in ["enabled", "scheduling_eligible", "maintenance_mode", "controller_eligible", "runtime", "lifecycle_state", "cpu_cores", "memory_mb", "root_disk_gb", "data_disk_gb"]:
            cli_key = f"desired_{key}"
            value = getattr(args, cli_key, None)
            if value is not None:
                desired[key] = value
        if not desired:
            parser.error("at least one --desired-* argument required")
        with connect(args) as conn:
            result = registry.set_desired_state(conn, args.schema, args.node_id, desired)
            if args.sync:
                result["inventory"] = inventory.sync_inventory(
                    conn, args.schema, args.output_dir, source="node-desired",
                    note=f"desired {args.node_id}", validate=not args.no_validate,
                )
        emit(result)
        return 0
    desired.set_defaults(func=cmd_node_desired)

    clear_desired = node_sub.add_parser("clear-desired", help="Clear desired state fields for a node")
    add_node_selection(clear_desired)
    clear_desired.add_argument("--field", action="append", choices=sorted(registry.DESIRED_FIELDS.values()), help="Field to clear (repeatable)")
    add_node_output(clear_desired)
    def cmd_node_clear_desired(args):
        with connect(args) as conn:
            result = registry.clear_desired_state(conn, args.schema, args.node_id, args.field)
            if args.sync:
                result["inventory"] = inventory.sync_inventory(
                    conn, args.schema, args.output_dir, source="node-clear-desired",
                    note=f"clear-desired {args.node_id}", validate=not args.no_validate,
                )
        emit(result)
        return 0
    clear_desired.set_defaults(func=cmd_node_clear_desired)

    apply_desired = node_sub.add_parser("apply-desired", help="Apply desired state to observed state")
    add_node_selection(apply_desired)
    apply_desired.add_argument("--dry-run", action="store_true")
    add_node_output(apply_desired)
    def cmd_node_apply_desired(args):
        with connect(args) as conn:
            result = registry.apply_desired_state(conn, args.schema, args.node_id, dry_run=args.dry_run)
            if args.sync and not args.dry_run:
                result["inventory"] = inventory.sync_inventory(
                    conn, args.schema, args.output_dir, source="node-apply-desired",
                    note=f"apply-desired {args.node_id}", validate=not args.no_validate,
                )
        emit(result)
        return 0
    apply_desired.set_defaults(func=cmd_node_apply_desired)

    drift = node_sub.add_parser("drift", help="Show nodes with desired vs observed drift")
    drift.add_argument("--schema", default=registry.DEFAULT_SCHEMA)
    drift.add_argument("--db-url-env", default=registry.DEFAULT_DB_URL_ENV)
    def cmd_node_drift(args):
        with connect(args) as conn:
            result = registry.get_drift_nodes(conn, args.schema)
        emit({"ok": True, "drift": result})
        return 0
    drift.set_defaults(func=cmd_node_drift)

    schedule = node_sub.add_parser("schedule", help="Find eligible nodes for a workload")
    schedule.add_argument("--capability", action="append", help="Required capability")
    schedule.add_argument("--label", action="append", help="Required label (KEY=VALUE)")
    schedule.add_argument("--min-cpu", type=int, help="Minimum CPU cores")
    schedule.add_argument("--min-memory-mb", type=int, help="Minimum memory in MB")
    schedule.add_argument("--environment", help="Filter by environment")
    schedule.add_argument("--runtime", help="Filter by runtime")
    schedule.add_argument("--all", action="store_true", help="List all eligible nodes instead of selecting one")
    schedule.add_argument("--strategy", choices=["best-fit", "random", "least-loaded"], default="best-fit")
    schedule.add_argument("--explain", action="store_true",
                          help="Also list excluded nodes with ineligibility reasons")
    add_node_output(schedule)
    def cmd_node_schedule(args):
        labels = {}
        for item in args.label or []:
            if "=" in item:
                k, v = item.split("=", 1)
                labels[k] = v
        with connect(args) as conn:
            excluded = None
            if args.explain:
                excluded = []
                for n in registry.list_nodes(conn, args.schema, include_deleted=False):
                    reasons = registry.explain_ineligibility(
                        n, capabilities=args.capability, labels=labels or None,
                        min_cpu=args.min_cpu, min_memory_mb=args.min_memory_mb,
                        environment=args.environment, runtime=args.runtime)
                    if reasons:
                        excluded.append({"nodeId": n.get("nodeId"), "reasons": reasons})
            if args.all:
                result = registry.get_eligible_nodes(
                    conn, args.schema,
                    capabilities=args.capability,
                    labels=labels or None,
                    min_cpu=args.min_cpu,
                    min_memory_mb=args.min_memory_mb,
                    environment=args.environment,
                    runtime=args.runtime,
                )
                payload = {"ok": True, "eligible": result}
                if excluded is not None:
                    payload["excluded"] = excluded
                emit(payload)
            else:
                result = registry.select_node_for_workload(
                    conn, args.schema,
                    capabilities=args.capability,
                    labels=labels or None,
                    min_cpu=args.min_cpu,
                    min_memory_mb=args.min_memory_mb,
                    environment=args.environment,
                    runtime=args.runtime,
                    strategy=args.strategy,
                )
                payload = {"ok": True, "selected": result}
                if excluded is not None:
                    payload["excluded"] = excluded
                emit(payload)
        return 0
    schedule.set_defaults(func=cmd_node_schedule)

    policy = node_sub.add_parser("policy", help="Evaluate and apply policies to nodes")
    policy_sub = policy.add_subparsers(dest="policy_command", required=True)
    
    policy_match = policy_sub.add_parser("match", help="List nodes matching a policy")
    policy_match.add_argument("--policy-file", required=True, help="JSON file with policy definition")
    policy_match.add_argument("--schema", default=registry.DEFAULT_SCHEMA)
    policy_match.add_argument("--db-url-env", default=registry.DEFAULT_DB_URL_ENV)
    policy_match.add_argument("--include-deleted", action="store_true")
    def cmd_policy_match(args):
        import json
        with open(args.policy_file) as f:
            policy_def = json.load(f)
        with connect(args) as conn:
            result = registry.get_nodes_matching_policy(conn, args.schema, policy_def, include_deleted=args.include_deleted)
        emit({"ok": True, "matched": len(result), "nodes": result})
        return 0
    policy_match.set_defaults(func=cmd_policy_match)
    
    policy_apply = policy_sub.add_parser("apply", help="Apply action to nodes matching a policy")
    policy_apply.add_argument("--policy-file", required=True, help="JSON file with policy definition")
    policy_apply.add_argument("--action-file", required=True, help="JSON file with action definition")
    policy_apply.add_argument("--dry-run", action="store_true")
    policy_apply.add_argument("--output-dir", default=str(inventory.DEFAULT_OUTPUT_DIR))
    policy_apply.add_argument("--sync", action=argparse.BooleanOptionalAction, default=True,
                              help="Synchronize generated inventory after applying (default: true)")
    policy_apply.add_argument("--no-validate", action="store_true")
    policy_apply.add_argument("--schema", default=registry.DEFAULT_SCHEMA)
    policy_apply.add_argument("--db-url-env", default=registry.DEFAULT_DB_URL_ENV)
    def cmd_policy_apply(args):
        import json
        with open(args.policy_file) as f:
            policy_def = json.load(f)
        with open(args.action_file) as f:
            action_def = json.load(f)
        with connect(args) as conn:
            result = registry.apply_policy_action(conn, args.schema, policy_def, action_def, dry_run=args.dry_run)
            if args.sync and not args.dry_run:
                result["inventory"] = inventory.sync_inventory(
                    conn, args.schema, args.output_dir, source="node-policy-apply",
                    note="policy apply", validate=not args.no_validate,
                )
        emit(result)
        return 0
    policy_apply.set_defaults(func=cmd_policy_apply)

    labels = node_sub.add_parser("labels", help="Set or merge labels")
    add_node_selection(labels)
    labels.add_argument("--label", action="append", required=True, metavar="KEY=VALUE")
    labels.add_argument("--replace", action="store_true")
    add_node_output(labels)
    labels.set_defaults(func=cmd_node_labels)

    capabilities = node_sub.add_parser("capabilities", help="Set or merge capabilities")
    add_node_selection(capabilities)
    capabilities.add_argument("--capability", action="append", required=True)
    capabilities.add_argument("--merge", action="store_true")
    add_node_output(capabilities)
    capabilities.set_defaults(func=cmd_node_capabilities)

    connection = node_sub.add_parser("connection", help="Replace node connection facts")
    add_node_selection(connection)
    add_connection_args(connection)
    add_node_output(connection)
    connection.set_defaults(func=cmd_node_connection)

    import_static = node_sub.add_parser("import-static", help="Import inventory/hosts.yml into the registry")
    import_static.add_argument("--inventory", default=str(ROOT / "inventory" / "hosts.yml"))
    import_static.add_argument("--host-vars-dir")
    add_node_output(import_static)
    import_static.set_defaults(func=cmd_node_import_static)

    def cmd_node_import_runtime(args) -> int:
        with connect(args) as conn:
            result = inventory.import_runtime_inventory(conn, args.schema, args.inventory)
            if args.sync:
                result["inventory"] = inventory.sync_inventory(
                    conn, args.schema, args.output_dir, source="runtime-import",
                    note=f"imported {result['imported']} runtime hosts", validate=not args.no_validate,
                )
        emit(result)
        return 0

    import_runtime = node_sub.add_parser("import-runtime", help="Import inventory/runtime_hosts.yml (local-only hosts) into the registry")
    import_runtime.add_argument("--inventory", default=str(ROOT / "inventory" / "runtime_hosts.yml"))
    add_node_output(import_runtime)
    import_runtime.set_defaults(func=cmd_node_import_runtime)

    mon = sub.add_parser("monitor", help="Read-only fleet monitoring (Phase D Part 1; observer only)")
    mon_sub = mon.add_subparsers(dest="monitor_command", required=True)

    m_status = mon_sub.add_parser("status", help="Fleet health summary (stale observations shown as UNKNOWN)")
    add_monitor_conns(m_status)
    m_status.set_defaults(func=cmd_monitor_status)

    m_nodes = mon_sub.add_parser("nodes", help="Latest health per node")
    add_monitor_conns(m_nodes)
    m_nodes.set_defaults(func=cmd_monitor_nodes)

    m_node = mon_sub.add_parser("node", help="Latest health + recent observations for one node")
    add_node_selection(m_node)
    m_node.add_argument("--limit", type=int, default=20)
    add_monitor_conns(m_node)
    m_node.set_defaults(func=cmd_monitor_node)

    m_events = mon_sub.add_parser("events", help="Recent health state-change events")
    m_events.add_argument("--limit", type=int, default=50)
    add_monitor_conns(m_events)
    m_events.set_defaults(func=cmd_monitor_events)

    m_check = mon_sub.add_parser("check", help="On-demand classification/check for one node (sleeping-aware)")
    m_check.add_argument("--node", required=True, help="Node name")
    m_check.add_argument("--os", action="store_true", help="Also collect OS metrics if SSH succeeds")
    m_check.add_argument("--runtime", action="store_true", help="Also collect container-runtime state if SSH succeeds")
    m_check.add_argument("--provider-state", action="store_true", help="Enrich with read-only instabox ls state")
    m_check.add_argument("--tailscale-evidence", action="store_true", help="Enrich with passive Tailscale guest-liveness evidence (never sends traffic to VMs)")
    m_check.add_argument("--connect-timeout", type=int, help="Per-probe SSH connect timeout seconds (default 10)")
    m_check.add_argument("--no-persist", action="store_true", help="Do not write the observation")
    m_check.add_argument("--no-wake", action="store_true",
                         help="Disable auto-pause wake attempts (classify only, no wake lease)")
    m_check.add_argument("--wake-policy", choices=sorted(monitor.WAKE_POLICIES), default="episode",
                         help="Wake policy: episode=legacy automatic wake episodes (default), "
                              "none=never wake, manual=only this explicit one-shot check may wake, "
                              "next_candidate=monitor never wakes (rotation owns candidate wake)")
    m_check.add_argument("--wake-max-attempts", type=int, help="Bounded wake attempts per episode (default 3)")
    m_check.add_argument("--resume-timeout-seconds", type=int, help="Seconds between wake attempts (default 45)")
    m_check.add_argument("--wake-db-url-env", default=leadership.DEFAULT_DB_URL_ENV,
                         help="Env var holding the control DB URL for the per-node wake lease")
    add_monitor_conns(m_check)
    m_check.set_defaults(func=cmd_monitor_check)

    m_run = mon_sub.add_parser("run", help="Monitoring loop (active controller only; requires --active-controller)")
    m_run.add_argument("--active-controller", action="store_true",
                       help="Assert this process is the single active controller (Runner A)")
    m_run.add_argument("--once", action="store_true", help="Run one cycle and exit")
    m_run.add_argument("--no-probe", action="store_true",
                       help="Classify-only mode: no network probes at all (safe soak/audit runs)")
    m_run.add_argument("--provider-state", action="store_true", help="Enrich with read-only instabox ls state each cycle")
    m_run.add_argument("--tailscale-evidence", action="store_true", help="Enrich each cycle with passive Tailscale guest-liveness evidence")
    m_run.add_argument("--ssh-interval", type=int, help="SSH probe interval seconds (default 120)")
    m_run.add_argument("--os-interval", type=int, help="OS metrics interval seconds (default 300)")
    m_run.add_argument("--runtime-interval", type=int, help="Runtime check interval seconds (default 300)")
    m_run.add_argument("--excluded-interval", type=int, help="Excluded/sleeping classification interval seconds (default 300)")
    m_run.add_argument("--stale-after", type=int, help="Seconds after which a latest row is stale/displayed UNKNOWN (default 900)")
    m_run.add_argument("--connect-timeout", type=int, help="Per-probe SSH connect timeout seconds (default 10)")
    m_run.add_argument("--max-workers", type=int, help="Max concurrent probes (default 4)")
    m_run.add_argument("--leadership", action="store_true",
                       help="Hold controller leadership (DB lease scope 'controller') while running; "
                            "heartbeat-fenced, fail-closed if leadership is lost")
    m_run.add_argument("--leadership-ttl", type=int, default=leadership.DEFAULT_TTL_SECONDS,
                       help="Leadership lease TTL seconds (default 300)")
    m_run.add_argument("--leadership-wait", action="store_true",
                       help="Standby mode: with --leadership, wait (poll acquire) until controller "
                            "leadership is held, then start the monitoring loop; no monitoring "
                            "work is done before acquisition")
    m_run.add_argument("--node",
                       help="Restrict the loop to this single node (experiment scope guard); "
                            "default monitors all target nodes")
    m_run.add_argument("--leadership-db-url-env", default=leadership.DEFAULT_DB_URL_ENV,
                       help="Env var holding the control DB URL for the leadership lease")
    m_run.add_argument("--runner-id", help="Leadership identity (default: hostname)")
    m_run.add_argument("--no-wake", action="store_true",
                       help="Disable auto-pause wake attempts (suspected auto-pause stays probable-SLEEPING)")
    m_run.add_argument("--wake-policy", choices=sorted(monitor.WAKE_POLICIES), default="episode",
                       help="Wake policy: episode=legacy automatic wake episodes (default), "
                            "none=never wake any VM, manual=loop never wakes (one-shot check only), "
                            "next_candidate=loop never wakes (rotation owns the single candidate wake)")
    m_run.add_argument("--wake-max-attempts", type=int, help="Bounded wake attempts per episode (default 3)")
    m_run.add_argument("--resume-timeout-seconds", type=int, help="Seconds between wake attempts (default 45)")
    m_run.add_argument("--wake-db-url-env", default=leadership.DEFAULT_DB_URL_ENV,
                       help="Env var holding the control DB URL for the per-node wake lease")
    add_monitor_conns(m_run)
    m_run.set_defaults(func=cmd_monitor_run)

    rec = sub.add_parser("recovery", help="Recovery policy + persistent job queue (Phase E; no execution yet)")
    rec_sub = rec.add_subparsers(dest="recovery_command", required=True)

    def _add_recovery_conns(p):
        p.add_argument("--schema", default=registry.DEFAULT_SCHEMA)
        p.add_argument("--db-url-env", default=registry.DEFAULT_DB_URL_ENV)
        p.add_argument("--monitor-schema", default=monitor.DEFAULT_SCHEMA)
        p.add_argument("--control-schema", default=recovery_jobs.DEFAULT_SCHEMA)
        p.add_argument("--control-db-url-env", default="NEON_LEASE_DATABASE_URL")

    r_status = rec_sub.add_parser("status", help="Job counts by status + recent jobs")
    _add_recovery_conns(r_status)
    r_status.set_defaults(func=cmd_recovery_status)

    r_jobs = rec_sub.add_parser("jobs", help="List recovery jobs")
    r_jobs.add_argument("--status", help="Filter by status (PENDING/CLAIMED/RUNNING/SUCCEEDED/FAILED/CANCELLED)")
    r_jobs.add_argument("--node", help="Filter by node id")
    r_jobs.add_argument("--limit", type=int, default=50)
    _add_recovery_conns(r_jobs)
    r_jobs.set_defaults(func=cmd_recovery_jobs)

    r_eval = rec_sub.add_parser("evaluate", help="Evaluate recovery policy over latest monitoring observations and create jobs")
    r_eval.add_argument("--dry-run", action="store_true", help="Report decisions without creating jobs")
    r_eval.add_argument("--required-failures", type=int, default=3)
    r_eval.add_argument("--stale-seconds", type=int, default=900)
    r_eval.add_argument("--cooldown-seconds", type=int, default=1800)
    _add_recovery_conns(r_eval)
    r_eval.set_defaults(func=cmd_recovery_evaluate)

    r_claim = rec_sub.add_parser("claim", help="Claim next pending job under execution lease (active controller only)")
    r_claim.add_argument("--active-controller", action="store_true", required=True,
                         help="Assert this process is the single active controller")
    r_claim.add_argument("--worker-id", help="Claiming worker id (default: hostname)")
    r_claim.add_argument("--ttl", type=int, default=900, help="Lease/claim TTL seconds")
    r_claim.add_argument("--lease-scope", default="recovery")
    r_claim.add_argument("--leadership", action="store_true",
                         help="Claim under controller leadership generation instead of the "
                              "recovery execution lease (adopts the running leader's session, "
                              "or acquires one held until --ttl expiry)")
    _add_recovery_conns(r_claim)
    r_claim.set_defaults(func=cmd_recovery_claim)

    r_exec = rec_sub.add_parser("execute", help="Execute next claimed job in simulation mode (Phase H minimal, NOOP only)")
    r_exec.add_argument("--active-controller", action="store_true", required=True,
                        help="Assert this process is the single active controller")
    r_exec.add_argument("--simulation", action="store_true",
                        help="Required: run NOOP simulation only; no real recovery actions exist yet")
    r_exec.add_argument("--worker-id", help="Claiming worker id (default: hostname)")
    r_exec.add_argument("--ttl", type=int, default=900, help="Lease/claim TTL seconds")
    r_exec.add_argument("--lease-scope", default="recovery")
    r_exec.add_argument("--leadership", action="store_true",
                        help="Claim+execute under controller leadership generation instead of "
                             "the recovery execution lease")
    r_exec.add_argument("--max-attempts", type=int, default=3, help="Bounded execution attempts before manual intervention")
    _add_recovery_conns(r_exec)
    r_exec.set_defaults(func=cmd_recovery_execute)

    ld = sub.add_parser("leadership", help="Controller leadership (DB lease scope 'controller'; read-only status)")
    ld_sub = ld.add_subparsers(dest="leadership_command", required=True)
    ld_status = ld_sub.add_parser("status", help="Current controller leadership holder/generation (read-only)")
    ld_status.add_argument("--leadership-db-url-env", default=leadership.DEFAULT_DB_URL_ENV,
                           help="Env var holding the control DB URL for the leadership lease")
    ld_status.set_defaults(func=cmd_leadership_status)

    act = sub.add_parser("activity", help="Lightweight CPU/memory activity agent (auto-pause experiment; never auto-started)")
    act_sub = act.add_subparsers(dest="activity_command", required=True)
    a_status = act_sub.add_parser("status", help="Running agent's actual CPU/memory consumption (local state only)")
    a_status.set_defaults(func=cmd_activity_status)
    a_run = act_sub.add_parser("run", help="Run bounded workload in foreground (explicit operator invocation only)")
    a_run.add_argument("--duration-minutes", type=float, default=120.0,
                       help="Bounded duration in minutes, max 180 (default 120)")
    a_run.add_argument("--cpu-percent", type=float, default=2.0,
                       help="CPU percent of one core, max 25 (default 2; 0=disabled)")
    a_run.add_argument("--memory-mb", type=int, default=64,
                       help="Held memory in MiB, max 512 (default 64; 0=disabled)")
    a_run.add_argument("--dry-run", action="store_true", help="Print planned workload/limits and exit")
    a_run.set_defaults(func=cmd_activity_run)
    a_stop = act_sub.add_parser("stop", help="SIGTERM the running activity agent")
    a_stop.set_defaults(func=cmd_activity_stop)

    def _add_rotation_conns(p):
        p.add_argument("--schema", default=registry.DEFAULT_SCHEMA)
        p.add_argument("--db-url-env", default=registry.DEFAULT_DB_URL_ENV)
        p.add_argument("--monitor-schema", default=monitor.DEFAULT_SCHEMA)
        p.add_argument("--monitor-db-url-env", default=monitor.DEFAULT_DB_URL_ENV)
        p.add_argument("--control-schema", default=rotation_mod.DEFAULT_SCHEMA)
        p.add_argument("--control-db-url-env", default=rotation_mod.CONTROL_DB_URL_ENV)
        p.add_argument("--min-interval-seconds", type=int, default=7200)
        p.add_argument("--max-interval-seconds", type=int, default=10800)
        p.add_argument("--wake-policy", choices=["NONE", "NEXT_CANDIDATE", "MANUAL"], default="NONE",
                       help="Rotation wake policy (default NONE: never wake)")
        p.add_argument("--required-capability", default="ANSIBLE_RUNNER",
                       help="Registry capability a candidate must hold (default ANSIBLE_RUNNER)")
        p.add_argument("--transfer-timeout-seconds", type=int, default=120)
        p.add_argument("--schedule-seed", type=int, help="Seed for schedule drawing (only matters when creating the schedule)")
        p.add_argument("--current-node", help="Node ID of the current controller (default: persisted state, else local node)")
        p.add_argument("--candidate", dest="pinned_candidate",
                       help="Pin the rotation candidate to this node ID (must be eligible; "
                            "no fallback to any other candidate)")

    rot = sub.add_parser("rotation", help="Controller rotation experiment (dry-run default; one candidate max)")
    rot_sub = rot.add_subparsers(dest="rotation_command", required=True)
    rot_status = rot_sub.add_parser("status", help="Schedule/leadership/plan/session evidence (read-only, no probes)")
    _add_rotation_conns(rot_status)
    rot_status.set_defaults(func=cmd_rotation_status)
    rot_plan = rot_sub.add_parser("plan", help="Preview the next rotation decision (read-only)")
    _add_rotation_conns(rot_plan)
    rot_plan.add_argument("--dry-run", action="store_true", help="Accepted for clarity; plan is always dry-run")
    rot_plan.set_defaults(func=cmd_rotation_plan)
    rot_candidate = rot_sub.add_parser("candidate", help="Preview candidate selection (read-only)")
    _add_rotation_conns(rot_candidate)
    rot_candidate.set_defaults(func=cmd_rotation_candidate)
    rot_history = rot_sub.add_parser("history", help="Persisted handover history")
    _add_rotation_conns(rot_history)
    rot_history.add_argument("--limit", type=int, default=50)
    rot_history.set_defaults(func=cmd_rotation_history)
    rot_run = rot_sub.add_parser("run", help="Execute one rotation step (dry-run unless --execute)")
    _add_rotation_conns(rot_run)
    rot_run.add_argument("--dry-run", action="store_true", help="Preview only (the default behaviour)")
    rot_run.add_argument("--execute", action="store_true",
                         help="Perform the real step under leadership fencing; "
                              "wake only under --wake-policy NEXT_CANDIDATE, at most one candidate")
    rot_run.set_defaults(func=cmd_rotation_run)

    inv = sub.add_parser("inventory", help="Generate and reconcile inventory")
    inv_sub = inv.add_subparsers(dest="inventory_command", required=True)
    for name, func in (("sync", cmd_inventory_sync), ("pull", cmd_inventory_pull), ("validate", cmd_inventory_validate),
                       ("diff", cmd_inventory_diff), ("status", cmd_inventory_status)):
        cmd = inv_sub.add_parser(name, help=f"{name} inventory")
        cmd.add_argument("--output-dir", default=str(inventory.DEFAULT_OUTPUT_DIR))
        if name != "validate":
            cmd.add_argument("--schema", default=registry.DEFAULT_SCHEMA)
            cmd.add_argument("--db-url-env", default=registry.DEFAULT_DB_URL_ENV)
        if name == "sync":
            cmd.add_argument("--note")
            cmd.add_argument("--no-validate", action="store_true")
        if name == "pull":
            cmd.add_argument("--no-validate", action="store_true")
        if name == "validate":
            cmd.add_argument("--no-ansible", action="store_true")
        cmd.set_defaults(func=func)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "enabled", None) is True and getattr(args, "disabled", False):
        parser.error("--enabled and --disabled are mutually exclusive")
    try:
        return args.func(args)
    except (registry.RegistryError, inventory.InventoryError, OSError, ValueError) as exc:
        print(f"infra: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
