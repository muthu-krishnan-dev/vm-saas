#!/usr/bin/env python3
"""Controller rotation scheduler for the fleet rotation experiment.

Reuses the existing leadership/lease infrastructure (scope ``controller``,
generation fencing, TTL/heartbeat) — this module adds only the rotation
schedule, candidate selection, one-candidate handover preparation, and
history. It never creates or executes recovery jobs, never wakes more than
one candidate, and defaults to dry-run / wake-policy ``NONE``.

Persistence is the ``infra_control.rotation_state`` singleton plus
``rotation_handover_history`` (migration
``db/control_migrations/002_rotation.sql``, not applied live by default).
"""

from __future__ import annotations

import json
import random
import socket
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import fleet_monitor as monitor
import infra_registry as registry
import leadership as leadership_mod
import lease as _lease
from psycopg.rows import dict_row

DEFAULT_SCHEMA = "infra_control"
CONTROL_DB_URL_ENV = "NEON_LEASE_DATABASE_URL"
WAKE_MUTEX_SCOPE = "rotation-wake"
WAKE_MUTEX_TTL_SECONDS = 300

ROTATION_STATES = {"ACTIVE", "HANDOVER_PENDING", "CANDIDATE_PREPARING",
                   "CANDIDATE_READY", "LEADERSHIP_TRANSFER", "HANDOVER_FAILED"}
WAKE_POLICIES = {"NONE", "NEXT_CANDIDATE", "MANUAL"}
INTERRUPTED_STATES = {"HANDOVER_PENDING", "CANDIDATE_PREPARING",
                      "CANDIDATE_READY", "LEADERSHIP_TRANSFER"}
# Safety gate, not eligibility hardcoding: Runner B is never a rotation
# candidate during this experiment, whatever the registry says.
FORBIDDEN_CANDIDATE_IDS = {"vm_lin"}
_NON_OPERATIONAL_LIFECYCLES = {"SLEEPING", "MAINTENANCE", "DRAINING", "DISABLED", "DEREGISTERED"}


class RotationError(registry.RegistryError):
    pass


@dataclass(frozen=True)
class RotationConfig:
    min_interval_seconds: int = 7200
    max_interval_seconds: int = 10800
    wake_policy: str = "NONE"
    # Existing registry capability a controller host must hold. No node
    # carries a dedicated CONTROLLER capability yet; ANSIBLE_RUNNER is the
    # existing runner capability. Operators may require e.g. CONTROLLER
    # after granting it via the registry model — never by editing this list.
    required_capability: str | None = "ANSIBLE_RUNNER"
    candidate_cooldown_seconds: int = 7200
    stale_after_seconds: int = 900
    transfer_timeout_seconds: int = 120
    # Operator pin for a single-candidate experiment: when set, only this
    # node may be selected (still subject to every eligibility exclusion);
    # if it is not eligible, selection fails closed with no fallback.
    pinned_candidate: str | None = None

    def validate(self) -> "RotationConfig":
        if self.min_interval_seconds <= 0 or self.max_interval_seconds < self.min_interval_seconds:
            raise RotationError("rotation interval bounds invalid: need 0 < min <= max")
        if self.wake_policy not in WAKE_POLICIES:
            raise RotationError(f"unknown rotation wake policy: {self.wake_policy!r}")
        if self.candidate_cooldown_seconds < 0 or self.stale_after_seconds <= 0:
            raise RotationError("cooldown/stale bounds invalid")
        if self.transfer_timeout_seconds <= 0:
            raise RotationError("transfer_timeout_seconds must be positive")
        return self


def random_interval(rng: random.Random, config: RotationConfig) -> int:
    """Next rotation interval (seconds), uniformly in [min, max] inclusive."""
    config.validate()
    return rng.randint(config.min_interval_seconds, config.max_interval_seconds)


def _aware(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return None


def candidate_exclusion_reasons(node: dict, config: RotationConfig, *,
                                current_controller_id: str | None,
                                now: datetime,
                                last_failed_candidate: str | None = None,
                                last_failed_at=None) -> list[str]:
    """All reasons `node` cannot be a rotation candidate right now ([] = eligible)."""
    config.validate()
    reasons: list[str] = []
    node_id = node.get("nodeId")
    if node_id in FORBIDDEN_CANDIDATE_IDS:
        reasons.append("runner_b_forbidden")
    if node.get("deletedAt"):
        reasons.append("deleted")
    if current_controller_id and node_id == current_controller_id:
        reasons.append("current_controller")
    if monitor.is_local_node(node):
        reasons.append("local_node")
    if not node.get("enabled", True):
        reasons.append("disabled")
    if node.get("maintenanceMode"):
        reasons.append("maintenance_mode")
    lifecycle = str(node.get("lifecycleState") or "").upper()
    if lifecycle in _NON_OPERATIONAL_LIFECYCLES or lifecycle == "DISABLED":
        reasons.append(f"lifecycle_not_operational:{lifecycle or 'missing'}")
    if not node.get("schedulingEligible", True):
        reasons.append("scheduling_ineligible")
    if not node.get("controllerEligible", False):
        reasons.append("not_controller_eligible")
    if config.required_capability and config.required_capability not in (node.get("capabilities") or []):
        reasons.append(f"missing_capabilities:{config.required_capability}")
    conn = node.get("connection") or {}
    if conn.get("ansibleConnection") != "ssh":
        reasons.append("connection_not_ssh")
    else:
        for field, label in (("ansibleHost", "host"), ("ansibleUser", "user"),
                             ("privateKeyRef", "private_key_ref")):
            if not conn.get(field):
                reasons.append(f"incomplete_connection:{label}")
    failed_at = _aware(last_failed_at)
    if (node_id == last_failed_candidate and failed_at is not None
            and now - failed_at < timedelta(seconds=config.candidate_cooldown_seconds)):
        reasons.append("candidate_cooldown")
    return reasons


def evaluate_candidates(nodes: list[dict], config: RotationConfig, *,
                        current_controller_id: str | None, now: datetime,
                        last_failed_candidate: str | None = None,
                        last_failed_at=None) -> tuple[list[dict], dict[str, list[str]]]:
    eligible, excluded = [], {}
    for node in nodes:
        reasons = candidate_exclusion_reasons(
            node, config, current_controller_id=current_controller_id, now=now,
            last_failed_candidate=last_failed_candidate, last_failed_at=last_failed_at)
        if reasons:
            excluded[node.get("nodeId")] = reasons
        else:
            eligible.append(node)
    return eligible, excluded


def select_candidate(nodes: list[dict], config: RotationConfig, *,
                     current_controller_id: str | None, now: datetime,
                     last_candidate: str | None = None,
                     last_failed_candidate: str | None = None, last_failed_at=None,
                     history_counts: dict[str, int] | None = None,
                     rng: random.Random | None = None) -> tuple[dict | None, dict[str, list[str]]]:
    """Pick one candidate: least past handovers, avoiding an immediate repeat."""
    rng = rng or random.Random()
    counts = history_counts or {}
    eligible, excluded = evaluate_candidates(
        nodes, config, current_controller_id=current_controller_id, now=now,
        last_failed_candidate=last_failed_candidate, last_failed_at=last_failed_at)
    if not eligible:
        return None, excluded
    if config.pinned_candidate:
        for n in eligible:
            if n.get("nodeId") == config.pinned_candidate:
                return n, excluded
        return None, excluded
    pool = eligible
    if last_candidate and len(eligible) > 1:
        non_repeat = [n for n in eligible if n.get("nodeId") != last_candidate]
        if non_repeat:
            pool = non_repeat
    least = min(counts.get(n.get("nodeId"), 0) for n in pool)
    tied = sorted((n for n in pool if counts.get(n.get("nodeId"), 0) == least),
                  key=lambda n: n.get("nodeId") or "")
    return rng.choice(tied), excluded


def readiness(latest: dict | None, *, now: datetime, stale_after_seconds: int) -> tuple[bool, str]:
    """(ready, reason) from persisted evidence only — never probes.

    Reasons distinguish the states rotation must treat differently:
    ``ready``, ``no_observation(No_time)``, ``stale_evidence``,
    ``provider_stopped`` (never wake-retried), ``ssh_auth_or_config_failure``,
    ``sleeping_auto_paused``, ``auto_paused_wake_in_progress``, else
    ``health_<STATE>``.
    """
    if not latest:
        return False, "no_observation"
    observed = _aware(latest.get("observed_at") or latest.get("observedAt"))
    if observed is None:
        return False, "no_observation_time"
    if now - observed > timedelta(seconds=stale_after_seconds):
        return False, "stale_evidence"
    if latest.get("provider_state") in ("stopped", "failed") or latest.get("ssh_state") == "provider_stopped":
        return False, "provider_stopped"
    if latest.get("ssh_state") in ("auth_failed", "config_error"):
        return False, "ssh_auth_or_config_failure"
    if latest.get("ssh_state") == "skipped":
        # Passive-evidence-only row (e.g. Tailscale in no-probe mode):
        # control-plane presence can lag a guest freeze by a long time,
        # so it cannot prove the candidate can take over. Rotation must
        # wake-probe the candidate (one SSH) before any transfer.
        return False, "tailscale_only_evidence"
    health = latest.get("health_state") or latest.get("healthState")
    if health in ("AVAILABLE", "BUSY"):
        return True, "ready"
    if health in monitor.WAKE_HEALTH_STATES:
        return False, "auto_paused_wake_in_progress"
    if health == "SLEEPING":
        return False, "sleeping_auto_paused"
    return False, f"health_{health or 'unknown'}"


def plan_rotation(state: dict | None, nodes: list[dict], latest_by_id: dict, *,
                  now: datetime, config: RotationConfig,
                  current_controller_id: str | None = None,
                  last_candidate: str | None = None, history_counts: dict | None = None,
                  rng: random.Random | None = None) -> dict:
    """Pure planning decision (no writes, no wake, no leadership action)."""
    config.validate()
    if state is None:
        preview_rng = rng or random.Random(0)
        nxt = now + timedelta(seconds=random_interval(preview_rng, config))
        return {"action": "schedule_preview", "due": False, "state": "ACTIVE",
                "candidate_id": None, "next_handover_at": nxt.isoformat(),
                "note": "no persisted schedule; preview only (dry-run writes nothing)"}
    state_name = state.get("state") or "ACTIVE"
    next_at = _aware(state.get("next_handover_at"))
    current_id = current_controller_id or state.get("current_controller")
    if state_name in INTERRUPTED_STATES:
        return {"action": "recover_interrupted", "due": True, "state": state_name,
                "candidate_id": state.get("next_candidate"),
                "next_handover_at": next_at.isoformat() if next_at else None,
                "note": "a previous handover was interrupted; execute_rotation recovers it first"}
    if next_at is not None and now < next_at:
        return {"action": "wait", "due": False, "state": state_name,
                "candidate_id": None, "next_handover_at": next_at.isoformat(),
                "seconds_until_due": (next_at - now).total_seconds()}
    candidate, excluded = select_candidate(
        nodes, config, current_controller_id=current_id, now=now,
        last_candidate=last_candidate or state.get("last_candidate"),
        last_failed_candidate=state.get("last_candidate_failed_candidate") or state.get("last_candidate"),
        last_failed_at=state.get("last_candidate_failed_at"),
        history_counts=history_counts, rng=rng)
    if candidate is None:
        return {"action": "abort", "due": True, "state": state_name, "candidate_id": None,
                "reason": "no_eligible_candidate", "excluded": excluded,
                "next_handover_at": next_at.isoformat() if next_at else None}
    cand_id = candidate.get("nodeId")
    ready, reason = readiness(latest_by_id.get(cand_id), now=now,
                              stale_after_seconds=config.stale_after_seconds)
    wakeable_reason = reason in ("sleeping_auto_paused", "auto_paused_wake_in_progress",
                                 "stale_evidence", "no_observation", "no_observation_time")
    base = {"due": True, "state": state_name, "candidate_id": cand_id,
            "candidate_readiness": reason, "excluded": excluded,
            "next_handover_at": next_at.isoformat() if next_at else None}
    if ready:
        return {**base, "action": "prepare", "wake_required": False, "wake_permitted": False,
                "reason": "candidate_ready_no_wake_needed"}
    if reason == "provider_stopped":
        return {**base, "action": "abort", "wake_required": False, "wake_permitted": False,
                "reason": "candidate_provider_stopped: never wake-retried; dashboard/operator handling required"}
    if config.wake_policy == "NEXT_CANDIDATE" and monitor._wake_eligible(candidate):
        return {**base, "action": "prepare", "wake_required": bool(wakeable_reason),
                "wake_permitted": True,
                "reason": f"candidate_not_ready:{reason}; one bounded wake permitted"}
    return {**base, "action": "abort", "wake_required": bool(wakeable_reason),
            "wake_permitted": False,
            "reason": f"candidate_not_ready:{reason}; wake_policy={config.wake_policy} permits no wake"}


class RotationStore:
    """Control-schema rotation state/history (existing lease role compatible)."""

    _STATE_FIELDS = ("state", "current_controller", "next_candidate", "next_handover_at",
                     "leadership_generation", "last_candidate", "last_candidate_failed_at",
                     "min_interval_seconds", "max_interval_seconds", "wake_policy")

    def __init__(self, conn, schema: str = DEFAULT_SCHEMA):
        self.conn = conn
        self.schema = registry.schema_name(schema)
        try:
            self.conn.autocommit = True
        except Exception:
            pass

    def load_state(self) -> dict | None:
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(f"SELECT * FROM {self.schema}.rotation_state WHERE id = 1")
            row = cur.fetchone()
        return _row_dict(row) if row else None

    def save_state(self, fields: dict) -> dict:
        unknown = set(fields) - set(self._STATE_FIELDS)
        if unknown:
            raise RotationError(f"unknown rotation_state fields: {sorted(unknown)}")
        cols = [c for c in self._STATE_FIELDS if c in fields]
        if not cols:
            raise RotationError("save_state needs at least one field")
        values = [fields[c] for c in cols]
        updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols)
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"INSERT INTO {self.schema}.rotation_state (id, {', '.join(cols)}, updated_at) "
                f"VALUES (1, {', '.join(['%s'] * len(cols))}, now()) "
                f"ON CONFLICT (id) DO UPDATE SET {updates}, updated_at = now()",
                values)
        return self.load_state()

    def ensure_schedule(self, now: datetime, rng: random.Random, config: RotationConfig,
                        current_controller: str | None = None) -> tuple[dict, bool]:
        """Create the schedule exactly once; later calls return the persisted row."""
        state = self.load_state()
        if state is not None:
            return state, False
        config.validate()
        fields = {"state": "ACTIVE", "current_controller": current_controller,
                  "next_candidate": None,
                  "next_handover_at": now + timedelta(seconds=random_interval(rng, config)),
                  "leadership_generation": None, "last_candidate": None,
                  "last_candidate_failed_at": None,
                  "min_interval_seconds": config.min_interval_seconds,
                  "max_interval_seconds": config.max_interval_seconds,
                  "wake_policy": config.wake_policy}
        return self.save_state(fields), True

    def append_history(self, *, outcome: str, from_controller=None, to_candidate=None,
                       generation_before=None, generation_after=None,
                       wake_attempted: bool = False, detail: dict | None = None) -> dict:
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"INSERT INTO {self.schema}.rotation_handover_history "
                "(from_controller, to_candidate, outcome, leadership_generation_before, "
                " leadership_generation_after, wake_attempted, detail) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb) RETURNING *",
                (from_controller, to_candidate, outcome, generation_before,
                 generation_after, wake_attempted, json.dumps(detail or {})))
            row = cur.fetchone()
        return _row_dict(row)

    def list_history(self, limit: int = 50) -> list[dict]:
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"SELECT * FROM {self.schema}.rotation_handover_history "
                "ORDER BY occurred_at DESC, id DESC LIMIT %s", (limit,))
            rows = cur.fetchall()
        return [_row_dict(r) for r in rows]

    def counts_by_candidate(self) -> dict[str, int]:
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"SELECT to_candidate, count(*) FROM {self.schema}.rotation_handover_history "
                "WHERE outcome = 'succeeded' AND to_candidate IS NOT NULL GROUP BY to_candidate")
            rows = cur.fetchall()
        return {r["to_candidate"]: int(r["count"]) for r in rows}

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass


def _row_dict(row) -> dict:
    return dict(row)


class RotationWakeMutex:
    """Global one-concurrent-rotation-wake guard on the existing lease table."""

    def __init__(self, owner: str | None = None, db_url_env: str = CONTROL_DB_URL_ENV,
                 ttl_seconds: int = WAKE_MUTEX_TTL_SECONDS, lease_client=None):
        self.owner = owner or socket.gethostname()
        self.db_url_env = db_url_env
        self.ttl_seconds = ttl_seconds
        self._lease = lease_client or _lease
        self.job_id = str(uuid.uuid4())
        self.generation: int | None = None

    def acquire(self) -> dict:
        try:
            result = self._lease.acquire(WAKE_MUTEX_SCOPE, self.job_id, self.owner,
                                         self.owner, self.ttl_seconds, db_url_env=self.db_url_env)
        except Exception as exc:  # fail closed: DB error = no wake
            return {"ok": False, "reason": f"database_error:{exc}"}
        if result.get("ok"):
            self.generation = int(result["generation"])
        return result

    def release(self) -> dict:
        if self.generation is None:
            return {"ok": False, "reason": "not_acquired"}
        try:
            result = self._lease.release(WAKE_MUTEX_SCOPE, self.job_id, self.owner,
                                         self.generation, db_url_env=self.db_url_env)
        except Exception as exc:
            return {"ok": False, "reason": f"database_error:{exc}"}
        if result.get("ok"):
            self.generation = None
        return result


class LeaseLeadershipOps:
    """Leadership operations for execute_rotation over the real lease table."""

    def __init__(self, owner: str | None = None, runner_id: str | None = None,
                 ttl_seconds: int = leadership_mod.DEFAULT_TTL_SECONDS,
                 db_url_env: str = CONTROL_DB_URL_ENV, lease_client=None,
                 poll_interval_seconds: float = 2.0, *, sleep=time.sleep, monotonic=time.monotonic):
        self.owner = owner or socket.gethostname()
        self.runner_id = runner_id or self.owner
        self.ttl_seconds = ttl_seconds
        self.db_url_env = db_url_env
        self._lease_client = lease_client
        self._poll = poll_interval_seconds
        self._sleep = sleep
        self._monotonic = monotonic
        self._leader = None

    def _status(self) -> dict:
        return leadership_mod.leadership_status(db_url_env=self.db_url_env,
                                                lease_client=self._lease_client)

    def ensure_current(self) -> dict:
        leader, result, mode = leadership_mod.ensure_leadership(
            owner=self.owner, runner_id=self.runner_id, ttl_seconds=self.ttl_seconds,
            db_url_env=self.db_url_env, lease_client=self._lease_client)
        self._leader = leader
        generation = leader.generation if leader is not None else result.get("generation")
        return {"ok": leader is not None, "generation": generation, "owner": self.owner,
                "mode": mode, "result": result}

    def current_generation(self):
        status = self._status()
        return status.get("generation") if status.get("leader_active") else None

    def release_current(self) -> dict:
        if self._leader is None:
            ensured = self.ensure_current()
            if not ensured.get("ok"):
                return {"ok": False, "reason": "not_leader"}
        return self._leader.release()

    def wait_for_takeover(self, generation_before, timeout_seconds: float) -> dict:
        deadline = self._monotonic() + timeout_seconds
        while True:
            status = self._status()
            if (status.get("leader_active") and status.get("generation") is not None
                    and generation_before is not None
                    and int(status["generation"]) > int(generation_before)
                    and status.get("holder") != self.owner):
                return {"ok": True, "generation": int(status["generation"]),
                        "holder": status.get("holder")}
            if self._monotonic() >= deadline:
                return {"ok": False, "reason": "takeover_timeout", "status": status}
            self._sleep(self._poll)

    def reacquire_self(self) -> dict:
        if self._leader is not None:
            result = self._leader.reacquire()
            if result.get("ok"):
                return {"ok": True, "generation": self._leader.generation}
            return {"ok": False, "result": result}
        ensured = self.ensure_current()
        return {"ok": bool(ensured.get("ok")), "generation": ensured.get("generation")}


def _abort(store: RotationStore, state: dict, *, outcome: str, now: datetime,
           rng: random.Random, config: RotationConfig, candidate_id=None,
           generation_before=None, wake_attempted: bool = False, detail: dict | None = None) -> dict:
    fields = {"state": "ACTIVE", "next_candidate": None,
              "next_handover_at": now + timedelta(seconds=random_interval(rng, config)),
              "leadership_generation": generation_before}
    if candidate_id:
        fields["last_candidate"] = candidate_id
        fields["last_candidate_failed_at"] = now
    saved = store.save_state(fields)
    history = store.append_history(
        outcome=outcome, from_controller=state.get("current_controller"),
        to_candidate=candidate_id, generation_before=generation_before,
        wake_attempted=wake_attempted, detail=detail or {})
    return {"ok": False, "outcome": outcome, "candidate_id": candidate_id,
            "wake_attempted": wake_attempted, "state": saved, "history": history,
            "detail": detail or {}}


def _recover_interrupted(store: RotationStore, state: dict, ops, *,
                         now: datetime, rng: random.Random, config: RotationConfig) -> dict:
    recorded_gen = state.get("leadership_generation")
    status = ops._status() if hasattr(ops, "_status") else {}
    holder, generation = status.get("holder"), status.get("generation")
    cand_id = state.get("next_candidate")
    if (status.get("leader_active") and generation is not None and recorded_gen is not None
            and int(generation) > int(recorded_gen)):
        history = store.append_history(
            outcome="succeeded", from_controller=state.get("current_controller"),
            to_candidate=cand_id, generation_before=recorded_gen,
            generation_after=int(generation), detail={"recovered": True})
        saved = store.save_state({
            "state": "ACTIVE", "current_controller": cand_id, "next_candidate": None,
            "next_handover_at": now + timedelta(seconds=random_interval(rng, config)),
            "leadership_generation": int(generation), "last_candidate": cand_id})
        return {"ok": True, "outcome": "succeeded", "recovered": True,
                "candidate_id": cand_id, "state": saved, "history": history}
    restored = ops.reacquire_self()
    if restored.get("ok"):
        history = store.append_history(
            outcome="aborted_interrupted", from_controller=state.get("current_controller"),
            to_candidate=cand_id, generation_before=recorded_gen,
            generation_after=restored.get("generation"),
            detail={"recovered": True, "restored_generation": restored.get("generation")})
        saved = store.save_state({
            "state": "ACTIVE", "next_candidate": None,
            "next_handover_at": now + timedelta(seconds=random_interval(rng, config)),
            "leadership_generation": restored.get("generation")})
        return {"ok": False, "outcome": "aborted_interrupted", "recovered": True,
                "candidate_id": cand_id, "state": saved, "history": history}
    saved = store.save_state({"state": "HANDOVER_FAILED"})
    return {"ok": False, "outcome": "failed_leadership", "recovered": True,
            "candidate_id": cand_id, "state": saved, "detail": {"restore": restored}}


def execute_rotation(store: RotationStore, *, nodes: list[dict], latest_by_id: dict,
                     now: datetime, config: RotationConfig,
                     current_controller_id: str | None = None,
                     leadership_ops=None, wake_fn=None, wake_mutex=None,
                     dry_run: bool = True, rng: random.Random | None = None) -> dict:
    """Plan (dry-run, default) or execute one rotation step.

    Real execution requires leadership_ops (verified leadership first),
    persists every transition, wakes at most one candidate at most once
    (only under NEXT_CANDIDATE, under the global wake mutex), and never
    touches recovery jobs.
    """
    config.validate()
    rng = rng or random.Random()
    counts = store.counts_by_candidate()
    state = store.load_state()
    if dry_run:
        plan = plan_rotation(state, nodes, latest_by_id, now=now, config=config,
                             current_controller_id=current_controller_id,
                             history_counts=counts, rng=rng)
        return {"ok": True, "dry_run": True, "plan": plan}
    if leadership_ops is None:
        raise RotationError("real rotation execution requires leadership_ops")
    ensured = leadership_ops.ensure_current()
    if not ensured.get("ok"):
        return {"ok": False, "outcome": "failed_leadership",
                "reason": "not_leader", "leadership": ensured}
    gen_before = ensured.get("generation")
    current_id = current_controller_id or (state or {}).get("current_controller")
    if state is None:
        state, _created = store.ensure_schedule(now, rng, config, current_controller=current_id)
    if state.get("state") in INTERRUPTED_STATES:
        return _recover_interrupted(store, state, leadership_ops, now=now, rng=rng, config=config)
    next_at = _aware(state.get("next_handover_at"))
    if next_at is not None and now < next_at:
        return {"ok": True, "outcome": "wait", "seconds_until_due": (next_at - now).total_seconds(),
                "state": state}
    candidate, _excluded = select_candidate(
        nodes, config, current_controller_id=current_id, now=now,
        last_candidate=state.get("last_candidate"),
        last_failed_candidate=state.get("last_candidate"),
        last_failed_at=state.get("last_candidate_failed_at"),
        history_counts=counts, rng=rng)
    if candidate is None:
        return _abort(store, state, outcome="failed_no_candidate", now=now, rng=rng,
                      config=config, generation_before=gen_before,
                      detail={"excluded": _excluded})
    cand_id = candidate.get("nodeId")
    state = store.save_state({"state": "CANDIDATE_PREPARING", "current_controller": current_id,
                              "next_candidate": cand_id, "last_candidate": cand_id,
                              "leadership_generation": gen_before})
    row = latest_by_id.get(cand_id)
    ready, reason = readiness(row, now=now, stale_after_seconds=config.stale_after_seconds)
    wake_attempted = False
    if not ready:
        if reason == "provider_stopped":
            return _abort(store, state, outcome="failed_not_ready", now=now, rng=rng,
                          config=config, candidate_id=cand_id, generation_before=gen_before,
                          detail={"reason": reason, "provider_stopped": True,
                                  "note": "provider-stopped candidates are never wake-retried"})
        if config.wake_policy != "NEXT_CANDIDATE":
            return _abort(store, state, outcome="failed_not_ready", now=now, rng=rng,
                          config=config, candidate_id=cand_id, generation_before=gen_before,
                          detail={"reason": reason, "wake_policy": config.wake_policy})
        if wake_fn is None or not monitor._wake_eligible(candidate):
            return _abort(store, state, outcome="failed_not_ready", now=now, rng=rng,
                          config=config, candidate_id=cand_id, generation_before=gen_before,
                          detail={"reason": reason, "wake_eligible": False})
        if wake_mutex is not None:
            acquired = wake_mutex.acquire()
            if not acquired.get("ok"):
                return _abort(store, state, outcome="failed_wake", now=now, rng=rng,
                              config=config, candidate_id=cand_id,
                              generation_before=gen_before,
                              detail={"reason": "wake_mutex_held", "mutex": acquired})
        try:
            woken_row = wake_fn(candidate, row)
            wake_attempted = True
        except Exception as exc:
            return _abort(store, state, outcome="failed_wake", now=now, rng=rng,
                          config=config, candidate_id=cand_id,
                          generation_before=gen_before, wake_attempted=True,
                          detail={"reason": f"wake_error:{exc}"})
        finally:
            if wake_mutex is not None and wake_attempted:
                wake_mutex.release()
        ready, reason = readiness(woken_row, now=now,
                                  stale_after_seconds=config.stale_after_seconds)
        if not ready:
            return _abort(store, state, outcome="failed_wake", now=now, rng=rng,
                          config=config, candidate_id=cand_id, generation_before=gen_before,
                          wake_attempted=True, detail={"reason": reason})
    store.save_state({"state": "CANDIDATE_READY"})
    store.save_state({"state": "LEADERSHIP_TRANSFER"})
    released = leadership_ops.release_current()
    if not released.get("ok"):
        return _abort(store, state, outcome="failed_leadership", now=now, rng=rng,
                      config=config, candidate_id=cand_id, generation_before=gen_before,
                      wake_attempted=wake_attempted, detail={"release": released})
    takeover = leadership_ops.wait_for_takeover(gen_before, config.transfer_timeout_seconds)
    if not takeover.get("ok"):
        restored = leadership_ops.reacquire_self()
        return _abort(store, state, outcome="failed_leadership", now=now, rng=rng,
                      config=config, candidate_id=cand_id, generation_before=gen_before,
                      wake_attempted=wake_attempted,
                      detail={"takeover": takeover, "restored": restored})
    gen_after = takeover.get("generation")
    # With standby loops on every host, any standby can win the released
    # lease — not necessarily the selected candidate. Persist the actual
    # holder as current controller so the next tick's driver/current-node
    # stay consistent; history records both selected and actual.
    holder = takeover.get("holder")
    actual_id = cand_id
    holder_names = {holder, str(holder).removeprefix("instabox-")}
    for n in nodes:
        md = n.get("metadata") or {}
        names = {md.get("instabox_name"), md.get("instabox_id"),
                 n.get("nodeId"), n.get("name"), n.get("hostName")}
        names |= {str(x).removeprefix("instabox-") for x in names if x}
        if holder_names & names:
            actual_id = n.get("nodeId") or cand_id
            break
    history = store.append_history(
        outcome="succeeded", from_controller=current_id, to_candidate=cand_id,
        generation_before=gen_before, generation_after=gen_after,
        wake_attempted=wake_attempted,
        detail={"new_holder": holder, "selected_candidate": cand_id,
                "actual_controller": actual_id})
    saved = store.save_state({
        "state": "ACTIVE", "current_controller": actual_id, "next_candidate": None,
        "next_handover_at": now + timedelta(seconds=random_interval(rng, config)),
        "leadership_generation": gen_after, "last_candidate": cand_id,
        "last_candidate_failed_at": None})
    return {"ok": True, "outcome": "succeeded", "candidate_id": cand_id,
            "wake_attempted": wake_attempted, "generation_before": gen_before,
            "generation_after": gen_after, "state": saved, "history": history}


def session_summary(node_id: str, latest: dict | None) -> dict:
    """Honest per-node session evidence sourced only from existing observations."""
    if not latest:
        return {"node_id": node_id, "health": None, "observed_at": None,
                "last_provider_state": None, "last_successful_ssh_at": None,
                "guest_uptime_seconds": None, "session_expiry_estimate": None,
                "session_expiry_note": "not_evidenced"}
    metrics = latest.get("metrics") or {}
    if isinstance(metrics, str):
        try:
            metrics = json.loads(metrics)
        except ValueError:
            metrics = {}
    uptime = None
    for key in ("uptime_seconds", "guest_uptime_seconds"):
        if isinstance(metrics, dict) and metrics.get(key) is not None:
            try:
                uptime = float(metrics[key])
            except (TypeError, ValueError):
                uptime = None
    last_success = latest.get("last_success_at") or latest.get("lastSuccessAt")
    return {"node_id": node_id,
            "health": latest.get("health_state") or latest.get("healthState"),
            "ssh_state": latest.get("ssh_state"),
            "observed_at": str(latest.get("observed_at")) if latest.get("observed_at") else None,
            "last_provider_state": latest.get("provider_state"),
            "last_successful_ssh_at": str(last_success) if last_success else None,
            "guest_uptime_seconds": uptime,
            "activity_agent_heartbeat": "not_recorded_in_monitoring (local to the agent host)",
            "session_expiry_estimate": None,
            "session_expiry_note": "not_evidenced: ~8h provider session limit is unvalidated"}
