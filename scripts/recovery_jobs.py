#!/usr/bin/env python3
"""Persistent recovery job store + concurrency-safe claiming.

Jobs live in infra_control.recovery_jobs (migration
db/control_migrations/001_recovery_jobs.sql). Claiming happens inside a
single transaction: expired claims are recovered, then the oldest PENDING
job is selected FOR UPDATE SKIP LOCKED and marked CLAIMED with the
caller's execution-lease generation. Two workers therefore cannot claim
the same job. This module never executes jobs — execution is Phase H.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import infra_registry as registry

DEFAULT_SCHEMA = "infra_control"
ACTIVE_STATUSES = ("PENDING", "CLAIMED", "RUNNING")


class RecoveryJobsStore:
    def __init__(self, conn, schema: str = DEFAULT_SCHEMA):
        self.conn = conn
        # Dedicated connection: autocommit so read transactions cannot turn
        # the write savepoint into an outer rollback on close (same pattern
        # as MonitoringStore). Writes still use explicit transactions.
        try:
            conn.autocommit = True
        except Exception:
            pass
        self.s = registry.schema_name(schema)

    # -- creation -------------------------------------------------------
    def create_job_if_absent(self, decision: dict) -> tuple[dict | None, dict | None]:
        """Insert unless an active job exists for (node, type).

        Returns (created_row_or_None, existing_active_or_None). The partial
        unique index enforces the invariant at the DB level; ON CONFLICT
        DO NOTHING turns a race into a clean 'already exists'.
        """
        s = self.s
        from psycopg.rows import dict_row
        with self.conn.transaction():
            with self.conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    f"""
                    INSERT INTO {s}.recovery_jobs (node_id, job_type, priority, reason, evidence)
                    VALUES (%s, %s, %s, %s, %s::jsonb)
                    ON CONFLICT (node_id, job_type) WHERE status IN ('PENDING','CLAIMED','RUNNING')
                    DO NOTHING
                    RETURNING *
                    """,
                    (decision["node_id"], decision.get("job_type", "NODE_RECOVERY"),
                     int(decision.get("priority", 100)), decision["reason"],
                     json.dumps(decision.get("evidence") or {})),
                )
                created = cur.fetchone()
                if created:
                    return dict(created), None
                cur.execute(
                    f"SELECT * FROM {s}.recovery_jobs WHERE node_id = %s AND job_type = %s "
                    "AND status IN ('PENDING','CLAIMED','RUNNING') ORDER BY created_at DESC LIMIT 1",
                    (decision["node_id"], decision.get("job_type", "NODE_RECOVERY")),
                )
                existing = cur.fetchone()
                return None, (dict(existing) if existing else None)

    def last_job_at(self, node_id: str, job_type: str) -> datetime | None:
        with self.conn.cursor() as cur:
            cur.execute(
                f"SELECT max(created_at) FROM {self.s}.recovery_jobs WHERE node_id = %s AND job_type = %s",
                (node_id, job_type),
            )
            row = cur.fetchone()
            return row[0] if row and row[0] else None

    # -- queries --------------------------------------------------------
    def list_jobs(self, status: str | None = None, node_id: str | None = None,
                  limit: int = 50) -> list[dict]:
        from psycopg.rows import dict_row
        clauses, params = [], []
        if status:
            clauses.append("status = %s"); params.append(status)
        if node_id:
            clauses.append("node_id = %s"); params.append(node_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"SELECT * FROM {self.s}.recovery_jobs {where} ORDER BY created_at DESC LIMIT %s",
                (*params, max(1, min(int(limit), 500))),
            )
            return [dict(r) for r in cur.fetchall()]

    def counts_by_status(self) -> dict[str, int]:
        with self.conn.cursor() as cur:
            cur.execute(f"SELECT status, count(*) FROM {self.s}.recovery_jobs GROUP BY status")
            return {row[0]: int(row[1]) for row in cur.fetchall()}

    # -- claiming -------------------------------------------------------
    def recover_expired_claims(self, now: datetime) -> int:
        """Return expired CLAIMED/RUNNING jobs to PENDING (cursor inside caller's tx)."""
        with self.conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE {self.s}.recovery_jobs
                   SET status = 'PENDING', claimed_by = NULL, claim_expires_at = NULL,
                       lease_generation = NULL,
                       last_error = 'claim expired; returned to pending',
                       updated_at = %s
                 WHERE status IN ('CLAIMED','RUNNING') AND claim_expires_at IS NOT NULL
                   AND claim_expires_at < %s
                """,
                (now, now),
            )
            return cur.rowcount

    def claim_next(self, worker_id: str, lease_generation: int, ttl_seconds: int,
                   now: datetime) -> dict | None:
        """Atomically claim the oldest PENDING job. Safe under concurrency:
        SELECT … FOR UPDATE SKIP LOCKED inside one transaction."""
        from psycopg.rows import dict_row
        s = self.s
        expires = now + timedelta(seconds=int(ttl_seconds))
        with self.conn.transaction():
            self.recover_expired_claims(now)
            with self.conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    f"""
                    SELECT job_id FROM {s}.recovery_jobs
                     WHERE status = 'PENDING'
                     ORDER BY priority ASC, created_at ASC, job_id ASC
                     FOR UPDATE SKIP LOCKED
                     LIMIT 1
                    """
                )
                picked = cur.fetchone()
                if not picked:
                    return None
                cur.execute(
                    f"""
                    UPDATE {s}.recovery_jobs
                       SET status = 'CLAIMED', claimed_by = %s, claim_expires_at = %s,
                           lease_generation = %s, attempts = attempts + 1, updated_at = %s
                     WHERE job_id = %s AND status = 'PENDING'
                    RETURNING *
                    """,
                    (worker_id, expires, int(lease_generation), now, picked["job_id"]),
                )
                row = cur.fetchone()
                return dict(row) if row else None

    # -- execution transitions (Phase H, lease-fenced) -------------------
    # Every transition is fenced on (claimed_by, lease_generation): a worker
    # whose lease generation no longer matches cannot move the job, which
    # makes a lost/expired lease safe even if the old worker resumes later.

    def mark_running(self, job_id, worker_id: str, lease_generation: int, now: datetime) -> bool:
        with self.conn.transaction():
            with self.conn.cursor() as cur:
                cur.execute(
                    f"""
                    UPDATE {self.s}.recovery_jobs
                       SET status = 'RUNNING', started_at = %s, updated_at = %s
                     WHERE job_id = %s AND status = 'CLAIMED'
                       AND claimed_by = %s AND lease_generation = %s
                    """,
                    (now, now, job_id, worker_id, int(lease_generation)),
                )
                return cur.rowcount == 1

    def finish_job(self, job_id, worker_id: str, lease_generation: int, now: datetime,
                   status: str, result: dict | None = None, error: str | None = None) -> bool:
        """Terminal transition RUNNING -> SUCCEEDED/FAILED/CANCELLED (fenced)."""
        if status not in ("SUCCEEDED", "FAILED", "CANCELLED"):
            raise ValueError(f"invalid terminal status: {status}")
        with self.conn.transaction():
            with self.conn.cursor() as cur:
                cur.execute(
                    f"""
                    UPDATE {self.s}.recovery_jobs
                       SET status = %s, finished_at = %s, updated_at = %s,
                           result = %s::jsonb, last_error = %s
                     WHERE job_id = %s AND status = 'RUNNING'
                       AND claimed_by = %s AND lease_generation = %s
                    """,
                    (status, now, now, json.dumps(result or {}), error,
                     job_id, worker_id, int(lease_generation)),
                )
                return cur.rowcount == 1

    def retry_job(self, job_id, worker_id: str, lease_generation: int, now: datetime,
                  error: str) -> bool:
        """Return a fenced CLAIMED/RUNNING job to PENDING for a bounded retry."""
        with self.conn.transaction():
            with self.conn.cursor() as cur:
                cur.execute(
                    f"""
                    UPDATE {self.s}.recovery_jobs
                       SET status = 'PENDING', claimed_by = NULL, claim_expires_at = NULL,
                           lease_generation = NULL, last_error = %s, updated_at = %s
                     WHERE job_id = %s AND status IN ('CLAIMED', 'RUNNING')
                       AND claimed_by = %s AND lease_generation = %s
                    """,
                    (error, now, job_id, worker_id, int(lease_generation)),
                )
                return cur.rowcount == 1
