#!/usr/bin/env python3
"""Phase E recovery policy: monitoring observations -> job decisions.

Pure decision logic (no DB, no SSH, no mutation). A recovery job is only
proposed for trustworthy, repeated UNAVAILABLE observations on enabled,
eligible, operational nodes. Sleeping (including probable-sleep from SSH
timeouts), SUSPECT, UNKNOWN, stale, maintenance, disabled and deregistered
nodes never produce jobs.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

OPERATIONAL_LIFECYCLES = {"REGISTERED", "AVAILABLE", "BUSY", "SUSPECT", "UNAVAILABLE"}
EXCLUDED_LIFECYCLES = {"MAINTENANCE", "DRAINING", "DISABLED", "DEREGISTERED", "SLEEPING"}


@dataclass
class RecoveryPolicyConfig:
    required_consecutive_failures: int = 3
    stale_seconds: int = 900
    cooldown_seconds: int = 1800
    job_type: str = "NODE_RECOVERY"
    priority: int = 100


def _as_dt(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def evaluate_node(node: dict, latest: dict | None, config: RecoveryPolicyConfig,
                  now: datetime) -> dict:
    """One decision: {node_id, action: create|skip, reason, evidence}."""
    node_id = node.get("nodeId")
    base = {"node_id": node_id, "job_type": config.job_type, "priority": config.priority}
    lifecycle = str(node.get("lifecycleState") or "").upper()

    def skip(reason: str, evidence: dict | None = None) -> dict:
        return {**base, "action": "skip", "reason": reason, "evidence": evidence or {}}

    if node.get("deletedAt") or lifecycle == "DEREGISTERED":
        return skip("deregistered")
    if not node.get("enabled", True):
        return skip("disabled (enabled=false)")
    if lifecycle in EXCLUDED_LIFECYCLES or node.get("maintenanceMode"):
        return skip(f"excluded lifecycle/maintenance: {lifecycle or 'MAINTENANCE'}")
    if lifecycle not in OPERATIONAL_LIFECYCLES:
        return skip(f"non-operational lifecycle: {lifecycle or 'UNKNOWN'}")
    if not node.get("schedulingEligible", True):
        return skip("not scheduling-eligible")
    if not latest:
        return skip("no monitoring observation")
    if latest.get("health_state") == "SLEEPING" or latest.get("failure_category") == "timeout_probable_sleep":
        return skip("sleeping (incl. probable sleep) is not a confirmed failure")
    observed_at = _as_dt(latest.get("observed_at"))
    if observed_at is None:
        return skip("observation has no timestamp")
    if (now - observed_at).total_seconds() > config.stale_seconds:
        return skip("stale observation")
    if latest.get("health_state") != "UNAVAILABLE":
        return skip(f"health is {latest.get('health_state') or 'UNKNOWN'}, not UNAVAILABLE")
    failures = int(latest.get("consecutive_failures") or 0)
    if failures < config.required_consecutive_failures:
        return skip(f"only {failures} consecutive failures (< {config.required_consecutive_failures}); not yet trustworthy")
    evidence = {
        "health_state": latest.get("health_state"),
        "ssh_state": latest.get("ssh_state"),
        "runtime_state": latest.get("runtime_state"),
        "failure_category": latest.get("failure_category"),
        "failure_detail": latest.get("failure_detail"),
        "consecutive_failures": failures,
        "consecutive_timeouts": latest.get("consecutive_timeouts"),
        "observed_at": observed_at.isoformat().replace("+00:00", "Z"),
        "observation_source": latest.get("source"),
        "provider_state": latest.get("provider_state"),
        "guest_evidence": (latest.get("metrics") or {}).get("guest_evidence"),
        "registry_lifecycle_state": lifecycle,
        "policy": f"UNAVAILABLE x{config.required_consecutive_failures}",
    }
    return {
        **base, "action": "create",
        "reason": (f"node {node_id} UNAVAILABLE with {failures} consecutive failures "
                   f"(category={latest.get('failure_category') or 'unknown'}, "
                   f"observed {evidence['observed_at']})"),
        "evidence": evidence,
    }


def evaluate_all(nodes: list[dict], latest_by_node: dict, config: RecoveryPolicyConfig,
                 now: datetime) -> list[dict]:
    return [evaluate_node(n, latest_by_node.get(n.get("nodeId")), config, now) for n in nodes]
