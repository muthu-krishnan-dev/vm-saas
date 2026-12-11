#!/usr/bin/env python3
"""Phase H minimal recovery executor (simulation-first, lease-fenced).

Builds on the Phase E job queue (`recovery_jobs.RecoveryJobsStore`) without
redesigning it. Safety contract:

- Jobs are claimed under the existing execution lease; every state
  transition is fenced on (claimed_by, lease_generation), so a worker whose
  lease was lost/expired cannot act.
- Job freshness, evidence independence, and eligibility are revalidated
  immediately before any action. Stale or guest-alive-contradicted evidence
  fails terminally without touching the VM.
- The only built-in action is NOOP simulation. Unknown actions and actions
  reporting `requires_manual_intervention` end terminally as FAILED with a
  MANUAL_INTERVENTION_REQUIRED marker — never retried via SSH. This
  executor never powers off, reboots, or wakes a VM, and never treats SSH
  failure alone as proof a VM is stopped.
- After an action, an injected verifier (backed by the monitoring
  abstraction in the CLI) must confirm recovery; unverified outcomes follow
  the bounded-retry path (attempts already counted at claim time), ending
  in manual intervention once `max_attempts` is exhausted.
"""
from __future__ import annotations

import json
from datetime import datetime

from recovery_jobs import RecoveryJobsStore

DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_STALE_SECONDS = 900


def _as_dt(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _evidence(job: dict) -> dict:
    ev = job.get("evidence") or {}
    if isinstance(ev, str):
        try:
            ev = json.loads(ev)
        except json.JSONDecodeError:
            ev = {}
    return ev if isinstance(ev, dict) else {}


def noop_action(job: dict) -> dict:
    """Simulation action: records intent, touches nothing."""
    return {"action": "NOOP", "simulated": True,
            "detail": "simulation only; no VM action taken"}


def default_revalidate(job: dict, now: datetime,
                       stale_seconds: int = DEFAULT_STALE_SECONDS) -> tuple[bool, str]:
    """Pre-action revalidation of a CLAIMED job against its stored evidence."""
    evidence = _evidence(job)
    if str(job.get("status") or "").upper() != "CLAIMED":
        return False, f"job status {job.get('status')!r} is not CLAIMED"
    if evidence.get("health_state") != "UNAVAILABLE":
        return False, f"evidence health is {evidence.get('health_state')!r}, not UNAVAILABLE"
    if evidence.get("guest_evidence") == "alive":
        return False, "guest-alive evidence contradicts VM unavailability"
    independent = evidence.get("guest_evidence") == "offline" or \
        str(evidence.get("provider_state") or "").lower() in ("failed", "stopped")
    if not independent:
        return False, "no independent unavailability evidence in job evidence"
    if int(evidence.get("consecutive_failures") or 0) < 3:
        return False, "evidence has fewer than 3 consecutive failures"
    observed_at = _as_dt(evidence.get("observed_at"))
    if observed_at is None:
        return False, "evidence has no observation timestamp"
    if (now - observed_at).total_seconds() > stale_seconds:
        return False, f"evidence is stale (>{stale_seconds}s old)"
    return True, "revalidated"


class RecoveryExecutor:
    def __init__(self, store: RecoveryJobsStore, *, actions: dict | None = None,
                 verifier=None, max_attempts: int = DEFAULT_MAX_ATTEMPTS,
                 stale_seconds: int = DEFAULT_STALE_SECONDS,
                 revalidate=default_revalidate):
        self.store = store
        self.actions = dict(actions or {})
        self.actions.setdefault("NOOP", noop_action)
        self.verifier = verifier
        self.max_attempts = max(1, int(max_attempts))
        self.stale_seconds = int(stale_seconds)
        self.revalidate = revalidate

    # -- internals ---------------------------------------------------------

    def _finish(self, job, worker_id, generation, now, status, result, error, outcome):
        ok = self.store.finish_job(job["job_id"], worker_id, generation, now,
                                   status, result=result, error=error)
        if not ok:
            return {"outcome": "fencing_lost", "job_id": job["job_id"],
                    "detail": "lease generation no longer owns this job; no state changed"}
        return {"outcome": outcome, "job_id": job["job_id"], "node_id": job.get("node_id"),
                "status": status, "result": result, "error": error}

    def _fail(self, job, worker_id, generation, now, error, result=None):
        result = dict(result or {})
        attempts = int(job.get("attempts") or 0)
        if attempts >= self.max_attempts:
            result["manual_intervention"] = True
            result["manual_reason"] = f"attempts exhausted ({attempts}/{self.max_attempts})"
            return self._finish(job, worker_id, generation, now, "FAILED", result,
                                f"MANUAL_INTERVENTION_REQUIRED: {error}", "manual_intervention")
        ok = self.store.retry_job(job["job_id"], worker_id, generation, now, error)
        if not ok:
            return {"outcome": "fencing_lost", "job_id": job["job_id"],
                    "detail": "lease generation no longer owns this job; no state changed"}
        return {"outcome": "retry_pending", "job_id": job["job_id"], "node_id": job.get("node_id"),
                "status": "PENDING", "error": error, "attempts": attempts}

    # -- main entry points ---------------------------------------------------

    def execute_claimed(self, job: dict, worker_id: str, lease_generation: int,
                        now: datetime) -> dict:
        job_id = job.get("job_id")
        if str(job.get("status") or "").upper() != "CLAIMED" \
                or job.get("claimed_by") != worker_id \
                or int(job.get("lease_generation") or -1) != int(lease_generation):
            return {"outcome": "fencing_lost", "job_id": job_id,
                    "detail": "claimed_by/lease_generation/status do not match this worker"}
        if not self.store.mark_running(job_id, worker_id, lease_generation, now):
            return {"outcome": "fencing_lost", "job_id": job_id,
                    "detail": "job could not be marked RUNNING under this lease generation"}

        evidence = _evidence(job)
        ok, reason = self.revalidate(job, now, self.stale_seconds) \
            if self.revalidate is default_revalidate else self.revalidate(job, now)
        if not ok:
            return self._finish(job, worker_id, lease_generation, now, "FAILED",
                                {"revalidation_failed": reason},
                                f"REVALIDATION_FAILED: {reason}", "revalidation_failed")

        action_name = str(evidence.get("recovery_action") or "NOOP")
        action = self.actions.get(action_name)
        if action is None:
            return self._finish(
                job, worker_id, lease_generation, now, "FAILED",
                {"manual_intervention": True,
                 "manual_reason": f"no executor action registered for {action_name!r}; "
                                  "provider/dashboard intervention required"},
                f"MANUAL_INTERVENTION_REQUIRED: unsupported action {action_name!r}",
                "manual_intervention")
        try:
            action_result = action(job) or {}
        except Exception as exc:  # noqa: BLE001 - action failures are job failures
            return self._fail(job, worker_id, lease_generation, now,
                              f"action {action_name} raised {type(exc).__name__}: {exc}")
        if action_result.get("requires_manual_intervention"):
            result = {"action": action_name, "action_result": action_result,
                      "manual_intervention": True,
                      "manual_reason": str(action_result.get("detail") or "action requires manual intervention")}
            return self._finish(job, worker_id, lease_generation, now, "FAILED", result,
                                f"MANUAL_INTERVENTION_REQUIRED: {result['manual_reason']}",
                                "manual_intervention")

        if self.verifier is None:
            verification = {"verified": False, "detail": "no verifier configured; refusing to mark success"}
        else:
            try:
                verification = self.verifier(job, action_result, now) or {}
            except Exception as exc:  # noqa: BLE001
                verification = {"verified": False,
                                "detail": f"verifier raised {type(exc).__name__}: {exc}"}
        result = {"action": action_name, "action_result": action_result,
                  "verification": verification}
        if verification.get("verified"):
            return self._finish(job, worker_id, lease_generation, now, "SUCCEEDED",
                                result, None, "succeeded")
        return self._fail(job, worker_id, lease_generation, now,
                          f"verification failed: {verification.get('detail') or 'not verified'}",
                          result=result)

    def execute_next(self, worker_id: str, lease_generation: int, ttl_seconds: int,
                     now: datetime) -> dict | None:
        job = self.store.claim_next(worker_id, lease_generation, ttl_seconds, now)
        if job is None:
            return None
        return self.execute_claimed(job, worker_id, lease_generation, now)
