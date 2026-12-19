from __future__ import annotations

import copy
import json
import uuid
from datetime import datetime, timezone

import infra_registry as registry
from orchestration_validation import (
    DESIRED_STATES,
    ValidationError,
    config_hash,
    redact_application,
    validate_application,
    validate_actual_state,
)

DEFAULT_SCHEMA = registry.DEFAULT_SCHEMA


class ApplicationError(registry.RegistryError):
    pass


class DuplicateApplication(ApplicationError):
    pass


class ConfigVersionConflict(ApplicationError):
    pass


class ApplicationNotFound(ApplicationError):
    pass


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _json(value: dict) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _row_to_application(row: dict) -> dict:
    result = dict(row)
    for key in ("spec", "secret_refs"):
        value = result.get(key)
        if isinstance(value, str):
            value = json.loads(value)
        result[key] = value or {}
    result["appId"] = str(result["app_id"])
    result["appType"] = result.get("app_type")
    result["desiredState"] = result.get("desired_state")
    result["configVersion"] = result.get("config_version")
    result["createdAt"] = registry.iso(result.get("created_at"))
    result["updatedAt"] = registry.iso(result.get("updated_at"))
    result["deletedAt"] = registry.iso(result.get("deleted_at"))
    return result


def _row_to_placement(row: dict) -> dict:
    result = dict(row)
    result["placementId"] = str(result["placement_id"])
    result["appId"] = str(result["app_id"])
    result["replicaIndex"] = result.get("replica_index")
    result["nodeId"] = result.get("node_id")
    result["placementMode"] = result.get("placement_mode")
    result["storageOwnerNodeId"] = result.get("storage_owner_node_id")
    result["portable"] = bool(result.get("portable"))
    result["actualState"] = result.get("actual_state")
    return result


def public_application(application: dict) -> dict:
    return redact_application(application)


def connect(db_url_env: str = registry.DEFAULT_DB_URL_ENV, url: str | None = None):
    return registry.connect(db_url_env, url)


class ApplicationRegistry:
    def __init__(self, conn, schema: str = DEFAULT_SCHEMA):
        self.conn = conn
        self.s = registry.schema_name(schema)

    def register(self, data: dict) -> dict:
        normalized = validate_application(data)
        app_id = normalized["appId"] or str(uuid.uuid4())
        digest = config_hash(normalized["spec"])
        with self.conn.transaction():
            with self.conn.cursor(row_factory=registry.dict_row) as cur:
                cur.execute(
                    f"""
                    INSERT INTO {self.s}.applications
                      (app_id, environment, name, description, app_type, image, spec,
                       config_hash, secret_refs, desired_state)
                    VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s::jsonb,%s)
                    ON CONFLICT (environment, name) WHERE deleted_at IS NULL
                    DO NOTHING
                    RETURNING *
                    """,
                    (app_id, normalized["environment"], normalized["name"],
                     normalized["description"], normalized["appType"], normalized["image"],
                     _json(normalized["spec"]), digest,
                     _json(normalized["spec"]["secretRefs"]), normalized["desiredState"]),
                )
                row = cur.fetchone()
                if row:
                    return _row_to_application(dict(row))
                cur.execute(
                    f"SELECT * FROM {self.s}.applications "
                    "WHERE environment = %s AND name = %s AND deleted_at IS NULL",
                    (normalized["environment"], normalized["name"]),
                )
                existing = dict(cur.fetchone() or {})
                if existing and existing.get("config_hash") == digest:
                    return _row_to_application(existing)
                raise DuplicateApplication(f"application name already exists: {normalized['name']}")

    def get(self, app_id: str, include_deleted: bool = True) -> dict | None:
        where = "" if include_deleted else "AND deleted_at IS NULL"
        with self.conn.cursor(row_factory=registry.dict_row) as cur:
            cur.execute(
                f"SELECT * FROM {self.s}.applications WHERE app_id = %s {where}",
                (str(app_id),),
            )
            row = cur.fetchone()
            return _row_to_application(dict(row)) if row else None

    def get_by_name(self, name: str, environment: str = "default") -> dict | None:
        with self.conn.cursor(row_factory=registry.dict_row) as cur:
            cur.execute(
                f"SELECT * FROM {self.s}.applications "
                "WHERE environment = %s AND name = %s AND deleted_at IS NULL",
                (environment, name),
            )
            row = cur.fetchone()
            return _row_to_application(dict(row)) if row else None

    def list(self, *, environment: str | None = None, app_type: str | None = None,
             desired_state: str | None = None, include_deleted: bool = False,
             limit: int = 50, offset: int = 0) -> list[dict]:
        clauses, params = [], []
        if not include_deleted:
            clauses.append("deleted_at IS NULL")
        if environment:
            clauses.append("environment = %s")
            params.append(environment)
        if app_type:
            clauses.append("app_type = %s")
            params.append(app_type)
        if desired_state:
            clauses.append("desired_state = %s")
            params.append(desired_state)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend((max(1, min(int(limit), 200)), max(0, int(offset))))
        with self.conn.cursor(row_factory=registry.dict_row) as cur:
            cur.execute(
                f"SELECT * FROM {self.s}.applications {where} "
                "ORDER BY updated_at DESC, app_id ASC LIMIT %s OFFSET %s",
                params,
            )
            return [_row_to_application(dict(row)) for row in cur.fetchall()]

    def update(self, app_id: str, patch: dict, expected_config_version: int | None = None) -> dict:
        current = self.get(app_id)
        if not current or current.get("deletedAt"):
            raise ApplicationNotFound(f"application not found: {app_id}")
        if expected_config_version is not None and current.get("configVersion") != int(expected_config_version):
            raise ConfigVersionConflict("application config version changed")

        merged = copy.deepcopy(current)
        patch = copy.deepcopy(patch)
        spec_patch = patch.pop("spec", None)
        merged.pop("createdAt", None)
        merged.pop("updatedAt", None)
        merged.pop("deletedAt", None)
        merged["appId"] = str(app_id)
        merged.update(patch)
        if isinstance(spec_patch, dict):
            spec = copy.deepcopy(merged.get("spec") or {})
            spec.update(spec_patch)
            merged["spec"] = spec
        normalized = validate_application(merged)
        normalized["appId"] = str(app_id)
        digest = config_hash(normalized["spec"])

        with self.conn.transaction():
            with self.conn.cursor(row_factory=registry.dict_row) as cur:
                cur.execute(
                    f"""
                    UPDATE {self.s}.applications
                       SET environment = %s, name = %s, description = %s, app_type = %s,
                           image = %s, spec = %s::jsonb, config_hash = %s,
                           secret_refs = %s::jsonb, config_version = config_version + 1,
                           updated_at = now()
                     WHERE app_id = %s AND config_version = %s AND deleted_at IS NULL
                    RETURNING *
                    """,
                    (normalized["environment"], normalized["name"], normalized["description"],
                     normalized["appType"], normalized["image"], _json(normalized["spec"]),
                     digest, _json(normalized["spec"]["secretRefs"]), str(app_id),
                     current["configVersion"]),
                )
                row = cur.fetchone()
                if not row:
                    raise ConfigVersionConflict("application config version changed")
                return _row_to_application(dict(row))

    def set_desired_state(self, app_id: str, desired_state: str) -> dict:
        if desired_state not in DESIRED_STATES:
            raise ValidationError([f"desiredState {desired_state!r} is invalid"])
        with self.conn.transaction():
            with self.conn.cursor(row_factory=registry.dict_row) as cur:
                cur.execute(
                    f"""
                    UPDATE {self.s}.applications
                       SET desired_state = %s, config_version = config_version + 1,
                           updated_at = now()
                     WHERE app_id = %s AND deleted_at IS NULL
                    RETURNING *
                    """,
                    (desired_state, str(app_id)),
                )
                row = cur.fetchone()
                if not row:
                    raise ApplicationNotFound(f"application not found: {app_id}")
                return _row_to_application(dict(row))

    def soft_delete(self, app_id: str) -> dict:
        with self.conn.transaction():
            with self.conn.cursor(row_factory=registry.dict_row) as cur:
                cur.execute(
                    f"""
                    UPDATE {self.s}.applications
                       SET deleted_at = now(), desired_state = 'REMOVED',
                           config_version = config_version + 1, updated_at = now()
                     WHERE app_id = %s AND deleted_at IS NULL
                    RETURNING *
                    """,
                    (str(app_id),),
                )
                row = cur.fetchone()
                if not row:
                    raise ApplicationNotFound(f"application not found: {app_id}")
                return _row_to_application(dict(row))

    def list_placements(self, app_id: str | None = None, node_id: str | None = None) -> list[dict]:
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
                f"SELECT * FROM {self.s}.application_placements {where} "
                "ORDER BY app_id, replica_index",
                params,
            )
            return [_row_to_placement(dict(row)) for row in cur.fetchall()]

    def upsert_placement(self, app_id: str, replica_index: int, node_id: str, *,
                         placement_mode: str = "AUTOMATIC", storage_owner_node_id: str | None = None,
                         portable: bool = False, actual_state: str = "NOT_DEPLOYED") -> dict:
        validate_actual_state(actual_state)
        with self.conn.transaction():
            with self.conn.cursor(row_factory=registry.dict_row) as cur:
                cur.execute(
                    f"""
                    INSERT INTO {self.s}.application_placements
                      (placement_id, app_id, replica_index, node_id, placement_mode,
                       storage_owner_node_id, portable, actual_state)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (app_id, replica_index) DO UPDATE SET
                      node_id = EXCLUDED.node_id,
                      placement_mode = EXCLUDED.placement_mode,
                      storage_owner_node_id = COALESCE(EXCLUDED.storage_owner_node_id,
                                                       application_placements.storage_owner_node_id),
                      portable = EXCLUDED.portable,
                      actual_state = EXCLUDED.actual_state,
                      updated_at = now()
                    RETURNING *
                    """,
                    (str(uuid.uuid4()), str(app_id), int(replica_index), node_id,
                     placement_mode, storage_owner_node_id, bool(portable), actual_state),
                )
                return _row_to_placement(dict(cur.fetchone()))

    def set_placement_state(self, app_id: str, replica_index: int, actual_state: str) -> dict | None:
        validate_actual_state(actual_state)
        with self.conn.transaction():
            with self.conn.cursor(row_factory=registry.dict_row) as cur:
                cur.execute(
                    f"""
                    UPDATE {self.s}.application_placements
                       SET actual_state = %s, updated_at = now()
                     WHERE app_id = %s AND replica_index = %s
                    RETURNING *
                    """,
                    (actual_state, str(app_id), int(replica_index)),
                )
                row = cur.fetchone()
                return _row_to_placement(dict(row)) if row else None
