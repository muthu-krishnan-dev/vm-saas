from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import infra_registry as registry

DEFAULT_SCHEMA = "infra_control"
ACTIVE_OPERATION_STATUSES = ("PENDING", "CLAIMED", "RUNNING")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _json(value) -> str:
    return json.dumps(value or {}, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _as_dict(value):
    if isinstance(value, str):
        return json.loads(value or "{}")
    return value or {}


def _row(row, kind: str) -> dict:
    result = dict(row)
    for key in ("payload", "result", "alternatives", "candidates",
                "blocking_constraints", "resource_usage", "detail"):
        if key in result:
            result[key] = _as_dict(result[key])
    for key in ("operation_id", "app_id", "decision_id"):
        if key in result and result[key] is not None:
            result[key] = str(result[key])
    for key in ("created_at", "updated_at", "started_at", "finished_at",
                "claim_expires_at", "observed_at", "last_success_at",
                "resolved_at"):
        if key in result:
            result[key] = registry.iso(result[key])
    if kind == "operation":
        result["operationId"] = result.get("operation_id")
        result["appId"] = result.get("app_id")
        result["replicaIndex"] = result.get("replica_index")
        result["nodeId"] = result.get("node_id")
        result["operationType"] = result.get("operation_type")
        result["configHash"] = result.get("config_hash")
        result["idempotencyKey"] = result.get("idempotency_key")
        result["leaderGeneration"] = result.get("leader_generation")
    elif kind == "decision":
        result["decisionId"] = result.get("decision_id")
        result["appId"] = result.get("app_id")
        result["selectedNodeId"] = result.get("selected_node_id")
        result["wakeRequired"] = bool(result.get("wake_required"))
    elif kind == "observation":
        result["observationId"] = result.get("observation_id")
        result["appId"] = result.get("app_id")
        result["replicaIndex"] = result.get("replica_index")
        result["nodeId"] = result.get("node_id")
        result["actualState"] = result.get("actual_state")
        result["healthState"] = result.get("health_state")
        result["observedAt"] = result.get("observed_at")
    elif kind == "reconciliation":
        result["decisionId"] = result.get("decision_id")
        result["appId"] = result.get("app_id")
        result["dedupeKey"] = result.get("dedupe_key")
    elif kind == "event":
        result["eventId"] = result.get("event_id")
        result["appId"] = result.get("app_id")
    return result


class OrchestrationStore:
    def __init__(self, conn, schema: str = DEFAULT_SCHEMA):
        self.conn = conn
        try:
            conn.autocommit = True
        except Exception:
            pass
        self.s = registry.schema_name(schema)

    def create_operation_if_absent(self, decision: dict) -> tuple[dict | None, dict | None]:
        with self.conn.transaction():
            with self.conn.cursor(row_factory=registry.dict_row) as cur:
                cur.execute(
                    f"""
                    INSERT INTO {self.s}.deployment_operations
                      (operation_id, app_id, replica_index, node_id, operation_type,
                       priority, idempotency_key, config_hash, payload, requested_by)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s)
                    ON CONFLICT (idempotency_key) DO NOTHING
                    RETURNING *
                    """,
                    (str(decision.get("operationId") or uuid.uuid4()),
                     str(decision["appId"]), int(decision["replicaIndex"]),
                     decision["nodeId"], decision["operationType"],
                     int(decision.get("priority", 100)), decision["idempotencyKey"],
                     decision["configHash"], _json(decision.get("payload") or {}),
                     decision.get("requestedBy")),
                )
                created = cur.fetchone()
                if created:
                    return _row(created, "operation"), None
                cur.execute(
                    f"SELECT * FROM {self.s}.deployment_operations "
                    "WHERE idempotency_key = %s",
                    (decision["idempotencyKey"],),
                )
                existing = cur.fetchone()
                return None, (_row(existing, "operation") if existing else None)

    def get_operation(self, operation_id: str) -> dict | None:
        with self.conn.cursor(row_factory=registry.dict_row) as cur:
            cur.execute(
                f"SELECT * FROM {self.s}.deployment_operations WHERE operation_id = %s",
                (str(operation_id),),
            )
            row = cur.fetchone()
            return _row(row, "operation") if row else None

    def list_operations(self, *, app_id: str | None = None, status: str | None = None,
                        limit: int = 50) -> list[dict]:
        clauses, params = [], []
        if app_id:
            clauses.append("app_id = %s")
            params.append(str(app_id))
        if status:
            clauses.append("status = %s")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(int(limit), 200)))
        with self.conn.cursor(row_factory=registry.dict_row) as cur:
            cur.execute(
                f"SELECT * FROM {self.s}.deployment_operations {where} "
                "ORDER BY created_at DESC LIMIT %s",
                params,
            )
            return [_row(row, "operation") for row in cur.fetchall()]

    def recover_expired_claims(self, now: datetime) -> int:
        with self.conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE {self.s}.deployment_operations
                   SET status = 'PENDING', claimed_by = NULL, claim_expires_at = NULL,
                       leader_generation = NULL,
                       last_error = 'claim expired; returned to pending', updated_at = %s
                 WHERE status IN ('CLAIMED','RUNNING') AND claim_expires_at IS NOT NULL
                   AND claim_expires_at < %s
                """,
                (now, now),
            )
            return cur.rowcount

    def claim_next(self, worker_id: str, leader_generation: int, ttl_seconds: int,
                   now: datetime | None = None) -> dict | None:
        now = now or utcnow()
        expires = now + timedelta(seconds=int(ttl_seconds))
        with self.conn.transaction():
            self.recover_expired_claims(now)
            with self.conn.cursor(row_factory=registry.dict_row) as cur:
                cur.execute(
                    f"""
                    SELECT operation_id FROM {self.s}.deployment_operations
                     WHERE status = 'PENDING'
                     ORDER BY priority ASC, created_at ASC, operation_id ASC
                     FOR UPDATE SKIP LOCKED
                     LIMIT 1
                    """
                )
                picked = cur.fetchone()
                if not picked:
                    return None
                cur.execute(
                    f"""
                    UPDATE {self.s}.deployment_operations
                       SET status = 'CLAIMED', claimed_by = %s, claim_expires_at = %s,
                           leader_generation = %s, attempts = attempts + 1, updated_at = %s
                     WHERE operation_id = %s AND status = 'PENDING'
                    RETURNING *
                    """,
                    (worker_id, expires, int(leader_generation), now,
                     picked["operation_id"]),
                )
                row = cur.fetchone()
                return _row(row, "operation") if row else None

    def mark_running(self, operation_id: str, worker_id: str,
                     leader_generation: int, now: datetime | None = None) -> bool:
        now = now or utcnow()
        with self.conn.transaction():
            with self.conn.cursor() as cur:
                cur.execute(
                    f"""
                    UPDATE {self.s}.deployment_operations
                       SET status = 'RUNNING', started_at = %s, updated_at = %s
                     WHERE operation_id = %s AND status = 'CLAIMED'
                       AND claimed_by = %s AND leader_generation = %s
                    """,
                    (now, now, str(operation_id), worker_id, int(leader_generation)),
                )
                return cur.rowcount == 1

    def finish_operation(self, operation_id: str, worker_id: str, leader_generation: int,
                         status: str, result: dict | None = None,
                         error: str | None = None) -> bool:
        if status not in ("SUCCEEDED", "FAILED", "CANCELLED"):
            raise ValueError(f"invalid terminal operation status: {status}")
        now = utcnow()
        with self.conn.transaction():
            with self.conn.cursor() as cur:
                cur.execute(
                    f"""
                    UPDATE {self.s}.deployment_operations
                       SET status = %s, finished_at = %s, updated_at = %s,
                           result = %s::jsonb, last_error = %s
                     WHERE operation_id = %s AND status = 'RUNNING'
                       AND claimed_by = %s AND leader_generation = %s
                    """,
                    (status, now, now, _json(result or {}), error[:2000] if error else None,
                     str(operation_id), worker_id, int(leader_generation)),
                )
                return cur.rowcount == 1

    def retry_operation(self, operation_id: str, worker_id: str,
                        leader_generation: int, error: str) -> bool:
        with self.conn.transaction():
            with self.conn.cursor() as cur:
                cur.execute(
                    f"""
                    UPDATE {self.s}.deployment_operations
                       SET status = 'PENDING', claimed_by = NULL, claim_expires_at = NULL,
                           leader_generation = NULL, last_error = %s, updated_at = now()
                     WHERE operation_id = %s AND status IN ('CLAIMED','RUNNING')
                       AND claimed_by = %s AND leader_generation = %s
                    """,
                    (error[:2000], str(operation_id), worker_id, int(leader_generation)),
                )
                return cur.rowcount == 1

    def record_decision(self, decision: dict) -> dict:
        with self.conn.transaction():
            with self.conn.cursor(row_factory=registry.dict_row) as cur:
                cur.execute(
                    f"""
                    INSERT INTO {self.s}.scheduling_decisions
                      (decision_id, app_id, replica_index, selected_node_id, alternatives,
                       candidates, score, wake_required, blocking_constraints,
                       explanation, requested_by, leader_generation)
                    VALUES (%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s,%s::jsonb,%s,%s,%s)
                    RETURNING *
                    """,
                    (str(decision.get("decisionId") or uuid.uuid4()),
                     str(decision["appId"]), int(decision["replicaIndex"]),
                     decision.get("selectedNodeId"),
                     _json(decision.get("alternatives") or []),
                     _json(decision.get("candidates") or []),
                     float(decision.get("score", 0)), bool(decision.get("wakeRequired")),
                     _json(decision.get("blockingConstraints") or []),
                     str(decision.get("explanation") or "")[:4000],
                     decision.get("requestedBy"), decision.get("leaderGeneration")),
                )
                return _row(cur.fetchone(), "decision")

    def list_decisions(self, *, app_id: str | None = None, limit: int = 50) -> list[dict]:
        clauses, params = [], []
        if app_id:
            clauses.append("app_id = %s")
            params.append(str(app_id))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(int(limit), 200)))
        with self.conn.cursor(row_factory=registry.dict_row) as cur:
            cur.execute(
                f"SELECT * FROM {self.s}.scheduling_decisions {where} "
                "ORDER BY created_at DESC LIMIT %s",
                params,
            )
            return [_row(row, "decision") for row in cur.fetchall()]

    def insert_observation(self, observation: dict) -> dict:
        with self.conn.transaction():
            with self.conn.cursor(row_factory=registry.dict_row) as cur:
                cur.execute(
                    f"""
                    INSERT INTO {self.s}.application_observations
                      (app_id, replica_index, node_id, actual_state, health_state,
                       config_hash, image_digest, resource_usage, detail,
                       observed_at, last_success_at, source)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s,%s)
                    RETURNING *
                    """,
                    (str(observation["appId"]), int(observation["replicaIndex"]),
                     observation["nodeId"], observation["actualState"],
                     observation.get("healthState", "UNKNOWN"),
                     observation.get("configHash"), observation.get("imageDigest"),
                     _json(observation.get("resourceUsage") or {}),
                     _json(observation.get("detail") or {}),
                     observation.get("observedAt") or utcnow(),
                     observation.get("lastSuccessAt"),
                     observation.get("source", "worker")),
                )
                return _row(cur.fetchone(), "observation")

    def latest_observations(self, *, app_id: str | None = None,
                            node_id: str | None = None) -> dict[tuple[str, int], dict]:
        clauses, params = [], []
        if app_id:
            clauses.append("app_id = %s")
            params.append(str(app_id))
        if node_id:
            clauses.append("node_id = %s")
            params.append(node_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.conn.cursor(row_factory=registry.dict_row) as cur:
            cur.execute(
                f"""
                SELECT DISTINCT ON (app_id, replica_index) *
                  FROM {self.s}.application_observations {where}
                 ORDER BY app_id, replica_index, observed_at DESC, observation_id DESC
                """,
                params,
            )
            return {(str(row["app_id"]), int(row["replica_index"])): _row(row, "observation")
                    for row in cur.fetchall()}

    def list_observations(self, app_id: str, replica_index: int | None = None,
                          limit: int = 50) -> list[dict]:
        clauses, params = ["app_id = %s"], [str(app_id)]
        if replica_index is not None:
            clauses.append("replica_index = %s")
            params.append(int(replica_index))
        params.append(max(1, min(int(limit), 200)))
        with self.conn.cursor(row_factory=registry.dict_row) as cur:
            cur.execute(
                f"SELECT * FROM {self.s}.application_observations "
                f"WHERE {' AND '.join(clauses)} ORDER BY observed_at DESC LIMIT %s",
                params,
            )
            return [_row(row, "observation") for row in cur.fetchall()]

    def record_reconciliation(self, decision: dict) -> tuple[dict, bool]:
        with self.conn.transaction():
            with self.conn.cursor(row_factory=registry.dict_row) as cur:
                cur.execute(
                    f"""
                    INSERT INTO {self.s}.reconciliation_decisions
                      (app_id, replica_index, difference_class, severity, decision, dedupe_key)
                    VALUES (%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (dedupe_key) DO NOTHING
                    RETURNING *
                    """,
                    (str(decision["appId"]), int(decision["replicaIndex"]),
                     decision["differenceClass"], decision.get("severity", "INFO"),
                     decision["decision"], decision["dedupeKey"]),
                )
                row = cur.fetchone()
                if row:
                    return _row(row, "reconciliation"), True
                cur.execute(
                    f"SELECT * FROM {self.s}.reconciliation_decisions WHERE dedupe_key = %s",
                    (decision["dedupeKey"],),
                )
                return _row(cur.fetchone(), "reconciliation"), False

    def list_reconciliations(self, *, app_id: str | None = None,
                             unresolved_only: bool = False, limit: int = 50) -> list[dict]:
        clauses, params = [], []
        if app_id:
            clauses.append("app_id = %s")
            params.append(str(app_id))
        if unresolved_only:
            clauses.append("resolved_at IS NULL")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(int(limit), 200)))
        with self.conn.cursor(row_factory=registry.dict_row) as cur:
            cur.execute(
                f"SELECT * FROM {self.s}.reconciliation_decisions {where} "
                "ORDER BY created_at DESC LIMIT %s",
                params,
            )
            return [_row(row, "reconciliation") for row in cur.fetchall()]

    def link_reconciliation_operation(self, decision_id: int, operation_id: str) -> bool:
        with self.conn.transaction():
            with self.conn.cursor() as cur:
                cur.execute(
                    f"UPDATE {self.s}.reconciliation_decisions SET operation_id = %s "
                    "WHERE decision_id = %s AND operation_id IS NULL",
                    (str(operation_id), int(decision_id)),
                )
                return cur.rowcount == 1

    def mark_reconciliation_resolved(self, decision_id: int) -> bool:
        with self.conn.transaction():
            with self.conn.cursor() as cur:
                cur.execute(
                    f"UPDATE {self.s}.reconciliation_decisions SET resolved_at = now() "
                    "WHERE decision_id = %s AND resolved_at IS NULL",
                    (int(decision_id),),
                )
                return cur.rowcount == 1

    def record_event(self, *, app_id: str, event: str, replica_index: int | None = None,
                     detail: dict | None = None, actor: str | None = None,
                     leader_generation: int | None = None) -> dict:
        with self.conn.transaction():
            with self.conn.cursor(row_factory=registry.dict_row) as cur:
                cur.execute(
                    f"""
                    INSERT INTO {self.s}.application_events
                      (app_id, replica_index, event, detail, actor, leader_generation)
                    VALUES (%s,%s,%s,%s::jsonb,%s,%s)
                    RETURNING *
                    """,
                    (str(app_id), replica_index, event, _json(detail or {}),
                     actor, leader_generation),
                )
                return _row(cur.fetchone(), "event")

    def list_events(self, *, app_id: str | None = None, limit: int = 50) -> list[dict]:
        clauses, params = [], []
        if app_id:
            clauses.append("app_id = %s")
            params.append(str(app_id))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(int(limit), 200)))
        with self.conn.cursor(row_factory=registry.dict_row) as cur:
            cur.execute(
                f"SELECT * FROM {self.s}.application_events {where} "
                "ORDER BY created_at DESC LIMIT %s",
                params,
            )
            return [_row(row, "event") for row in cur.fetchall()]
