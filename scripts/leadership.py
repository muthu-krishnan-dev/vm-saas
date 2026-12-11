#!/usr/bin/env python3
"""Controller leadership: single-leader election + fencing over the execution lease.

Wraps ``scripts/lease.py`` with the fixed scope ``controller``. The lease
table holds one row per scope, which gives DB-level single-leader
semantics without any consensus protocol (see
``docs/controller-resilience.md``):

- ``acquire`` succeeds only when the previous lease is released, expired,
  or failed; every takeover increments ``generation`` monotonically.
- ``renew`` (heartbeat) is fenced on (job_id, owner, generation): a stale
  leader whose lease was taken over cannot extend or act.
- Downstream consumers (monitor loop, recovery claim/execution) record
  and check the leadership generation, so a fenced-out ex-leader cannot
  write observations or move recovery jobs (see
  ``recovery_jobs.RecoveryJobsStore`` transitions).

Failure mode is fail-closed: if the lease DB is unreachable, acquire and
renew report failure and callers must stop. Runner B stays a standby —
it becomes leader only by explicitly acquiring after Runner A's lease
expires; nothing activates it automatically.

This module holds no long-running state of its own beyond one session
identity (job_id + generation); ``ensure_leadership`` lets one-shot CLIs
on the leader host adopt the session a running leader already holds.
"""
from __future__ import annotations

import socket
import uuid

import lease as _lease

SCOPE = "controller"
DEFAULT_TTL_SECONDS = 300
DEFAULT_DB_URL_ENV = "NEON_LEASE_DATABASE_URL"


def _guarded(fn, *args, **kwargs):
    """Call a lease function, converting DB/connection errors to a result dict."""
    try:
        return fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - fail closed with a structured reason
        return {"ok": False, "reason": "database_error", "error": type(exc).__name__}


class ControllerLeadership:
    """One leadership session: identity (owner/job_id) plus fencing generation."""

    def __init__(self, owner: str | None = None, runner_id: str | None = None,
                 ttl_seconds: int = DEFAULT_TTL_SECONDS, scope: str = SCOPE,
                 db_url_env: str = DEFAULT_DB_URL_ENV, lease_client=None,
                 job_id: str | None = None):
        self.owner = owner or socket.gethostname()
        self.runner_id = runner_id or self.owner
        self.ttl_seconds = int(ttl_seconds)
        self.scope = scope
        self.db_url_env = db_url_env
        self._lease = lease_client or _lease
        self.job_id = job_id or str(uuid.uuid4())
        self.generation: int | None = None
        self.expires_at: str | None = None
        self.lost = False

    # -- state ------------------------------------------------------------
    @property
    def is_leader(self) -> bool:
        return self.generation is not None and not self.lost

    @property
    def fencing_generation(self) -> int | None:
        return self.generation if self.is_leader else None

    def _adopt_result(self, result: dict) -> dict:
        if result.get("ok"):
            self.generation = int(result["generation"])
            self.expires_at = result.get("expires_at")
            self.lost = False
        return result

    # -- lifecycle ----------------------------------------------------------
    def acquire(self, ttl_seconds: int | None = None) -> dict:
        result = _guarded(
            self._lease.acquire, self.scope, self.job_id, self.runner_id,
            self.owner, int(ttl_seconds or self.ttl_seconds),
            db_url_env=self.db_url_env)
        if not result.get("ok"):
            self.lost = True
            return result
        return self._adopt_result(result)

    def heartbeat(self, ttl_seconds: int | None = None) -> dict:
        if not self.is_leader:
            return {"ok": False, "reason": "not_leader"}
        result = _guarded(
            self._lease.renew, self.scope, self.job_id, self.owner,
            self.generation, int(ttl_seconds or self.ttl_seconds),
            db_url_env=self.db_url_env)
        if not result.get("ok"):
            self.lost = True
            return result
        return self._adopt_result(result)

    def reacquire(self, ttl_seconds: int | None = None) -> dict:
        """Start a fresh session (new job_id). Generation increases on takeover."""
        self.job_id = str(uuid.uuid4())
        self.generation = None
        self.expires_at = None
        self.lost = False
        return self.acquire(ttl_seconds)

    def release(self) -> dict:
        if not self.is_leader:
            return {"ok": False, "reason": "not_leader"}
        result = _guarded(
            self._lease.release, self.scope, self.job_id, self.owner,
            self.generation, db_url_env=self.db_url_env)
        if result.get("ok"):
            self.generation = None
            self.expires_at = None
            self.lost = False
        else:
            self.lost = True
        return result

    def status(self) -> dict:
        return _guarded(self._lease.status, self.scope, db_url_env=self.db_url_env)

    def describe(self) -> dict:
        return {"scope": self.scope, "owner": self.owner, "runner_id": self.runner_id,
                "job_id": self.job_id, "generation": self.generation,
                "expires_at": self.expires_at, "is_leader": self.is_leader,
                "lost": self.lost, "ttl_seconds": self.ttl_seconds}


def leadership_status(db_url_env: str = DEFAULT_DB_URL_ENV, lease_client=None) -> dict:
    """Read-only leadership status (never acquires or renews)."""
    client = lease_client or _lease
    result = _guarded(client.status, SCOPE, db_url_env=db_url_env)
    if not result.get("ok"):
        return {"ok": False, "scope": SCOPE, "leader_active": False, **result}
    active = bool(result.get("found") and result.get("effective_state") == "active")
    return {"ok": True, "scope": SCOPE, "leader_active": active,
            "holder": result.get("owner") if active else None,
            "generation": result.get("generation") if active else None,
            "expires_at": result.get("expires_at") if active else None,
            "lease": result}


def ensure_leadership(owner: str | None = None, runner_id: str | None = None,
                      ttl_seconds: int = DEFAULT_TTL_SECONDS,
                      db_url_env: str = DEFAULT_DB_URL_ENV, lease_client=None,
                      allow_acquire: bool = True):
    """Return (leader_or_None, result, mode) for one-shot leader-host CLIs.

    - Active lease owned by ``owner``: adopt that session and renew it
      (mode ``adopted``; generation unchanged, so jobs claimed earlier
      under this generation stay executable).
    - Active lease owned by someone else: refuse (mode ``held_by_other``).
    - No active lease: acquire a fresh session (mode ``acquired``), unless
      ``allow_acquire`` is false (mode ``not_active``).
    """
    owner = owner or socket.gethostname()
    runner_id = runner_id or owner
    client = lease_client or _lease
    st = _guarded(client.status, SCOPE, db_url_env=db_url_env)
    if st.get("ok") and st.get("found") and st.get("effective_state") == "active":
        if st.get("owner") != owner:
            return None, {"ok": False, "reason": "leadership_held",
                          "holder": st.get("owner"),
                          "generation": st.get("generation"),
                          "expires_at": st.get("expires_at")}, "held_by_other"
        leader = ControllerLeadership(
            owner=owner, runner_id=st.get("runner_id") or runner_id,
            ttl_seconds=ttl_seconds, db_url_env=db_url_env,
            lease_client=client, job_id=str(st["job_id"]))
        leader.generation = int(st["generation"])
        leader.expires_at = st.get("expires_at")
        result = leader.heartbeat()
        return (leader if result.get("ok") else None), result, \
            ("adopted" if result.get("ok") else "adopt_failed")
    if not allow_acquire:
        return None, {"ok": False, "reason": "leadership_not_active"}, "not_active"
    leader = ControllerLeadership(owner=owner, runner_id=runner_id,
                                  ttl_seconds=ttl_seconds, db_url_env=db_url_env,
                                  lease_client=client)
    result = leader.acquire()
    return (leader if result.get("ok") else None), result, \
        ("acquired" if result.get("ok") else "acquire_failed")
