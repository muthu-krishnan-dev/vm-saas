from __future__ import annotations

import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone

DEFAULT_STALE_AFTER_SECONDS = 900
SLEEPING_PROVIDER_STATES = {"paused", "sleeping", "suspended", "idle_paused"}
UNAVAILABLE_PROVIDER_STATES = {"failed", "stopped", "terminated"}
UNHEALTHY_READY_STATES = {"AVAILABLE", "BUSY"}
SLEEPING_HEALTH_STATES = {"SLEEPING", "AUTO_PAUSED", "WAKE_PENDING", "RESUMING"}
HARD_UNHEALTHY_STATES = {"UNAVAILABLE", "DISABLED", "MAINTENANCE"}
INACTIVE_PLACEMENT_STATES = {"NOT_DEPLOYED", "EXITED", "FAILED", "STOPPED", "REMOVED", "UNAVAILABLE"}


class SchedulingError(ValueError):
    pass


@dataclass
class SchedulerConfig:
    stale_after_seconds: int = DEFAULT_STALE_AFTER_SECONDS
    reserved_cpu_fraction: float = 0.15
    reserved_cpu_cores: float = 0.25
    reserved_memory_fraction: float = 0.20
    reserved_memory_mb: int = 512
    reserved_disk_fraction: float = 0.10
    max_workloads_default: int = 32
    readiness_bonus: float = 30.0
    wake_penalty: float = 45.0
    preferred_bonus: float = 25.0
    spread_bonus: float = 12.0
    freshness_bonus: float = 10.0
    load_balance_weight: float = 20.0
    workload_penalty: float = 2.0
    allow_wake: bool = False

    @classmethod
    def from_dict(cls, value: dict | None) -> "SchedulerConfig":
        value = value or {}
        valid = {key: default for key, default in asdict(cls()).items()}
        return cls(**{key: value[key] for key in valid if key in value})


def _upper(value) -> str:
    return str(value or "").strip().upper()


def _value(row: dict, *keys, default=None):
    if not isinstance(row, dict):
        return default
    for key in keys:
        if key in row and row[key] is not None:
            return row[key]
    return default


def _number(value, default: float = 0.0) -> float:
    try:
        if value is None:
            return float(default)
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _integer(value, default: int = 0) -> int:
    return int(_number(value, default))


def _parse_time(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _health_metrics(health: dict | None) -> dict:
    metrics = _value(health or {}, "metrics", default={}) or {}
    if isinstance(metrics, str):
        try:
            metrics = json.loads(metrics)
        except (TypeError, ValueError):
            metrics = {}
    return metrics if isinstance(metrics, dict) else {}


def _active_placements(placements: list[dict] | None) -> list[dict]:
    result = []
    for placement in placements or []:
        state = _upper(_value(placement, "actualState", "actual_state", default="RUNNING"))
        if state not in INACTIVE_PLACEMENT_STATES:
            result.append(placement)
    return result


def _spec_for(workload_specs: dict | None, app_id: str, replica_index: int,
              current_spec: dict) -> dict:
    key = (str(app_id), int(replica_index))
    if workload_specs and key in workload_specs:
        return workload_specs[key] or {}
    if workload_specs and key[0] in workload_specs:
        return workload_specs[key[0]] or {}
    return current_spec or {}


def classify_worker(node: dict, health: dict | None, *, now: datetime,
                    config: SchedulerConfig) -> tuple[str, list[str], dict]:
    reasons: list[str] = []
    node_id = str(_value(node, "nodeId", "node_id", default="unknown"))
    lifecycle = _upper(_value(node, "lifecycleState", "lifecycle_state", default="REGISTERED"))
    health_state = _upper(_value(health, "health_state", "healthState", default="UNKNOWN"))
    provider_state = str(_value(health, "provider_state", "providerState", default="unknown")).strip().lower()
    ssh_state = str(_value(health, "ssh_state", "sshState", default="unknown")).strip().lower()
    metrics = _health_metrics(health)
    guest_evidence = str(metrics.get("guest_evidence") or "").strip().lower() or None
    observed_at = _parse_time(_value(health, "observed_at", "observedAt"))
    age_seconds = max(0.0, (now - observed_at).total_seconds()) if observed_at else None
    details = {
        "nodeId": node_id,
        "healthState": health_state or "UNKNOWN",
        "providerState": provider_state,
        "sshState": ssh_state,
        "guestEvidence": guest_evidence,
        "observedAt": observed_at.isoformat() if observed_at else None,
        "ageSeconds": age_seconds,
    }

    if _value(node, "deletedAt", "deleted_at"):
        return "disabled", ["deleted_node"], details
    if lifecycle in {"DEREGISTERED", "DISABLED"} or node.get("enabled") is False:
        return "disabled", ["registry_disabled"], details
    if lifecycle in {"MAINTENANCE", "DRAINING"} or node.get("maintenanceMode", node.get("maintenance_mode")):
        return "maintenance", ["registry_maintenance"], details
    if not node.get("schedulingEligible", node.get("scheduling_eligible", True)):
        return "unschedulable", ["scheduling_ineligible"], details
    if lifecycle == "SLEEPING" or provider_state in SLEEPING_PROVIDER_STATES:
        return "sleeping", ["worker_sleeping"], details
    if lifecycle in {"UNAVAILABLE", "SUSPECT"} and health_state not in UNHEALTHY_READY_STATES:
        return "unreachable", ["registry_unavailable"], details
    if lifecycle not in {"REGISTERED", "AVAILABLE", "BUSY"}:
        return "unschedulable", ["lifecycle_not_operational"], details

    if not health:
        return "unknown", ["missing_health"], details
    if age_seconds is None:
        return "unknown", ["health_time_missing"], details
    if age_seconds > config.stale_after_seconds:
        return "stale", ["stale_health"], details
    if health_state in SLEEPING_HEALTH_STATES:
        return "sleeping", ["worker_sleeping"], details
    if health_state in HARD_UNHEALTHY_STATES:
        return "unreachable", ["health_" + health_state.lower()], details
    if health_state not in UNHEALTHY_READY_STATES:
        return "unknown", ["health_unknown"], details
    if ssh_state in {"ok", "success", "not_applicable"}:
        return "ready", [], details
    if ssh_state == "skipped" and guest_evidence == "alive":
        return "ready", ["passive_guest_evidence"], details
    if ssh_state in {"timeout", "refused", "failed", "dns_failed", "auth_failed"}:
        return "unreachable", ["ssh_" + ssh_state], details
    return "unknown", ["ssh_unverified"], details


def worker_resources(node: dict, health: dict | None, placements: list[dict],
                     workload_specs: dict | None, app_id: str, replica_index: int,
                     config: SchedulerConfig) -> dict:
    node_resources = _value(node, "resources", default={}) or {}
    metrics = _health_metrics(health)
    total_cpu = _number(_value(node_resources, "cpuCores", "cpu_cores",
                               default=_value(metrics, "cpu_cores", "cpu_cores_total")))
    total_memory_mb = _number(_value(node_resources, "memoryMb", "memory_mb",
                                     default=_value(metrics, "memory_total_mb",
                                                    "memory_mb_total")))
    total_disk_gb = _number(_value(node_resources, "dataDiskGb", "data_disk_gb",
                                   default=_value(metrics, "data_disk_gb", "data_disk_total_gb")))
    if not total_disk_gb:
        total_disk_gb = _number(_value(node_resources, "rootDiskGb", "root_disk_gb",
                                       default=_value(metrics, "root_disk_gb", "root_fs_total_gb")))

    reserved_cpu = total_cpu * config.reserved_cpu_fraction + config.reserved_cpu_cores
    reserved_memory_mb = total_memory_mb * config.reserved_memory_fraction + config.reserved_memory_mb
    reserved_disk_gb = total_disk_gb * config.reserved_disk_fraction

    allocated_cpu = allocated_memory_mb = allocated_disk_mb = 0.0
    for placement in placements:
        p_app_id = str(_value(placement, "appId", "app_id", default=""))
        p_replica = _integer(_value(placement, "replicaIndex", "replica_index", default=-1))
        spec = _spec_for(workload_specs, p_app_id, p_replica, {})
        requested = (spec.get("resources") or {}) if isinstance(spec, dict) else {}
        allocated_cpu += _number(requested.get("cpuCores", requested.get("cpu_cores")))
        allocated_memory_mb += _number(requested.get("memoryMb", requested.get("memory_mb")))
        allocated_disk_mb += _number(requested.get("diskMb", requested.get("disk_mb")))

    available_cpu = max(0.0, total_cpu - reserved_cpu - allocated_cpu)
    available_memory_mb = max(0.0, total_memory_mb - reserved_memory_mb - allocated_memory_mb)
    available_disk_mb = max(0.0, total_disk_gb * 1024 - reserved_disk_gb * 1024 - allocated_disk_mb)

    current_spec = _spec_for(workload_specs, app_id, replica_index, {})
    requested = (current_spec.get("resources") or {}) if isinstance(current_spec, dict) else {}
    required_cpu = _number(requested.get("cpuCores", requested.get("cpu_cores")), 0.25)
    required_memory_mb = _number(requested.get("memoryMb", requested.get("memory_mb")), 128)
    required_disk_mb = _number(requested.get("diskMb", requested.get("disk_mb")), 0)

    return {
        "totalCpuCores": round(total_cpu, 3),
        "totalMemoryMb": round(total_memory_mb, 1),
        "totalDiskGb": round(total_disk_gb, 2),
        "reservedCpuCores": round(reserved_cpu, 3),
        "reservedMemoryMb": round(reserved_memory_mb, 1),
        "reservedDiskGb": round(reserved_disk_gb, 2),
        "allocatedCpuCores": round(allocated_cpu, 3),
        "allocatedMemoryMb": round(allocated_memory_mb, 1),
        "allocatedDiskMb": round(allocated_disk_mb, 1),
        "availableCpuCores": round(available_cpu, 3),
        "availableMemoryMb": round(available_memory_mb, 1),
        "availableDiskMb": round(available_disk_mb, 1),
        "requiredCpuCores": round(required_cpu, 3),
        "requiredMemoryMb": round(required_memory_mb, 1),
        "requiredDiskMb": round(required_disk_mb, 1),
        "cpuFit": round(available_cpu / required_cpu, 3) if required_cpu else 1.0,
        "memoryFit": round(available_memory_mb / required_memory_mb, 3) if required_memory_mb else 1.0,
    }


def _labels_match(node: dict, required: dict) -> list[str]:
    labels = _value(node, "labels", default={}) or {}
    return sorted(f"{key}={value}" for key, value in (required or {}).items()
                  if labels.get(key) != value)


def _capabilities_missing(node: dict, required: list[str]) -> list[str]:
    present = {str(item) for item in (_value(node, "capabilities", default=[]) or [])}
    return sorted(str(item) for item in (required or []) if str(item) not in present)


def schedule(app: dict, replica_index: int, nodes: list[dict], *,
             health_by_node: dict | None = None, placements: list[dict] | None = None,
             workload_specs: dict | None = None, config: SchedulerConfig | None = None,
             now: datetime | None = None, requested_by: str | None = None,
             leader_generation: int | None = None) -> dict:
    config = config or SchedulerConfig()
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    health_by_node = health_by_node or {}
    placements = placements or []
    active = _active_placements(placements)
    app_id = str(_value(app, "appId", "app_id", default=""))
    spec = _value(app, "spec", default={}) or {}
    placement = spec.get("placement") or {}
    effective_specs = dict(workload_specs or {})
    current_spec = _spec_for(workload_specs, app_id, replica_index, spec)
    effective_specs[(app_id, int(replica_index))] = current_spec
    workload_specs = effective_specs
    resources_spec = (current_spec.get("resources") or {}) if isinstance(current_spec, dict) else {}
    storage = (current_spec.get("storage") or {}) if isinstance(current_spec, dict) else {}
    required_node = placement.get("requiredNodeId")
    preferred_node = placement.get("preferredNodeId")
    excluded_nodes = {str(item) for item in (placement.get("excludedNodeIds") or [])}
    required_labels = placement.get("requiredLabels") or {}
    required_capabilities = placement.get("requiredCapabilities") or []
    max_workloads = _integer(placement.get("maxWorkloadCount"), config.max_workloads_default)
    separation = max(1, _integer(placement.get("minWorkerSeparation"), 1))
    spread = str(placement.get("mode") or "SPREAD").upper() == "SPREAD" or separation > 1
    persistent_local = bool(storage.get("persistent")) and str(storage.get("portability", "worker-local")) == "worker-local"

    prior = next((p for p in (placements or [])
                  if str(_value(p, "appId", "app_id", default="")) == app_id
                  and _integer(_value(p, "replicaIndex", "replica_index", default=-1)) == int(replica_index)), None)
    prior_node = str(_value(prior, "nodeId", "node_id", default="")) if prior else None
    storage_owner = str(_value(prior or {}, "storageOwnerNodeId", "storage_owner_node_id",
                               default=prior_node or ""))
    existing_app_nodes = {
        str(_value(p, "nodeId", "node_id", default="")) for p in active
        if str(_value(p, "appId", "app_id", default="")) == app_id
        and _integer(_value(p, "replicaIndex", "replica_index", default=-1)) != int(replica_index)
    }

    candidates: list[dict] = []
    blockers: dict[str, int] = {}
    for node in nodes:
        node_id = str(_value(node, "nodeId", "node_id", default=""))
        health = health_by_node.get(node_id)
        state, state_reasons, health_detail = classify_worker(
            node, health, now=now, config=config)
        reasons = [] if state == "sleeping" and config.allow_wake else list(state_reasons)
        if required_node and node_id != str(required_node):
            reasons.append("required_node_mismatch")
        if node_id in excluded_nodes:
            reasons.append("excluded_node")
        reasons.extend("missing_label:" + item for item in _labels_match(node, required_labels))
        reasons.extend("missing_capability:" + item
                       for item in _capabilities_missing(node, required_capabilities))
        if state == "sleeping" and not config.allow_wake:
            reasons.append("wake_disabled")
        if persistent_local and storage_owner and node_id != storage_owner:
            reasons.append("unsafe_local_storage_move")

        here = [p for p in active
                if str(_value(p, "nodeId", "node_id", default="")) == node_id]
        if len(here) >= max_workloads:
            reasons.append("workload_limit")
        node_resources = worker_resources(
            node, health, here, workload_specs, app_id, replica_index, config)
        if node_resources["requiredCpuCores"] > node_resources["availableCpuCores"]:
            reasons.append("insufficient_cpu")
        if node_resources["requiredMemoryMb"] > node_resources["availableMemoryMb"]:
            reasons.append("insufficient_memory")
        if node_resources["requiredDiskMb"] > node_resources["availableDiskMb"]:
            reasons.append("insufficient_disk")

        candidates.append({
            "nodeId": node_id,
            "eligible": not reasons,
            "state": state,
            "score": 0.0,
            "reasons": reasons,
            "wakeRequired": state == "sleeping",
            "health": health_detail,
            "resources": node_resources,
            "workloadCount": len(here),
            "sameAppReplica": node_id in existing_app_nodes,
            "storageOwnerNodeId": storage_owner or None,
        })

    eligible = [c for c in candidates if c["eligible"]]
    clean_needed = max(1, separation - 1)
    if spread and len(eligible) > 1 and len([c for c in eligible if not c["sameAppReplica"]]) >= clean_needed:
        for candidate in eligible:
            if candidate["sameAppReplica"]:
                candidate["eligible"] = False
                candidate["reasons"].extend(["same_app_replica", "spread_separation"])
        eligible = [c for c in eligible if c["eligible"]]

    for candidate in eligible:
        node = next(n for n in nodes
                    if str(_value(n, "nodeId", "node_id", default="")) == candidate["nodeId"])
        score = 0.0
        if candidate["state"] == "ready":
            score += config.readiness_bonus
        else:
            score -= config.wake_penalty
        if preferred_node and candidate["nodeId"] == str(preferred_node):
            score += config.preferred_bonus
        if spread and not candidate["sameAppReplica"]:
            score += config.spread_bonus
        age = (candidate["health"] or {}).get("ageSeconds")
        if age is not None and config.stale_after_seconds:
            score += config.freshness_bonus * max(0.0, 1.0 - float(age) / config.stale_after_seconds)
        cpu_fraction = (candidate["resources"] or {}).get("cpuFit", 0.0)
        memory_fraction = (candidate["resources"] or {}).get("memoryFit", 0.0)
        score += config.load_balance_weight * min(1.0, (float(cpu_fraction) + float(memory_fraction)) / 2)
        score -= config.workload_penalty * candidate["workloadCount"]
        candidate["score"] = round(score, 4)

    eligible.sort(key=lambda item: (-item["score"], item["nodeId"]))
    for candidate in candidates:
        if not candidate["eligible"]:
            for reason in candidate["reasons"]:
                blockers[reason] = blockers.get(reason, 0) + 1

    if not eligible:
        explanation = "no eligible worker: " + ", ".join(
            f"{reason}({count})" for reason, count in sorted(blockers.items())) or "no eligible worker"
        return {
            "decisionId": str(uuid.uuid4()),
            "appId": app_id,
            "replicaIndex": int(replica_index),
            "selectedNodeId": None,
            "selected": None,
            "candidates": candidates,
            "alternatives": [],
            "score": 0.0,
            "wakeRequired": False,
            "blockingConstraints": sorted(blockers),
            "explanation": explanation[:4000],
            "requestedBy": requested_by,
            "leaderGeneration": leader_generation,
        }

    selected = eligible[0]
    alternatives = [dict(candidate) for candidate in eligible[1:4]]
    explanation = (f"selected {selected['nodeId']} score={selected['score']} "
                   f"state={selected['state']} eligible={len(eligible)} "
                   f"rejected={len(candidates) - len(eligible)}")
    if selected["wakeRequired"]:
        explanation += "; controlled wake required before execution"
    if selected["state"] != "ready":
        explanation += "; not selected from health alone (resource and quality scoring applied)"
    return {
        "decisionId": str(uuid.uuid4()),
        "appId": app_id,
        "replicaIndex": int(replica_index),
        "selectedNodeId": selected["nodeId"],
        "selected": selected,
        "candidates": candidates,
        "alternatives": alternatives,
        "score": selected["score"],
        "wakeRequired": bool(selected["wakeRequired"]),
        "blockingConstraints": sorted(blockers),
        "explanation": explanation[:4000],
        "requestedBy": requested_by,
        "leaderGeneration": leader_generation,
    }
