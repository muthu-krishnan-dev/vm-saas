#!/usr/bin/env python3
"""Application deployment platform service layer (Phase 1+).

Persists desired state/requests in Neon schemas via psycopg. This module
does NOT execute deployments, touch VMs, or call Cloudflare/DNS APIs.
The elected leader/controller consumes persisted requests.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any

import infra_registry as registry
from psycopg.rows import dict_row

REGISTRY_SCHEMA = registry.DEFAULT_SCHEMA
CONTROL_SCHEMA = "infra_control"

HOSTNAME_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,61}[a-z0-9]?$")
DEPLOYMENT_STATUSES = {
    "PENDING","CLAIMED","BUILDING","DEPLOYING","STARTING","HEALTH_CHECKING",
    "SUCCESS","FAILED","CANCELLED","ROLLING_BACK","ROLLED_BACK","INTERRUPTED",
}
DEPLOYMENT_TRANSITIONS = {
    "PENDING": {"CLAIMED","CANCELLED","FAILED"},
    "CLAIMED": {"BUILDING","DEPLOYING","FAILED","CANCELLED","INTERRUPTED"},
    "BUILDING": {"DEPLOYING","FAILED","CANCELLED","INTERRUPTED"},
    "DEPLOYING": {"STARTING","FAILED","CANCELLED","INTERRUPTED","ROLLING_BACK"},
    "STARTING": {"HEALTH_CHECKING","SUCCESS","FAILED","INTERRUPTED","ROLLING_BACK"},
    "HEALTH_CHECKING": {"SUCCESS","FAILED","ROLLING_BACK","INTERRUPTED"},
    "FAILED": {"PENDING","ROLLING_BACK"},
    "SUCCESS": {"ROLLING_BACK"},
    "ROLLING_BACK": {"ROLLED_BACK","FAILED","INTERRUPTED"},
    "ROLLED_BACK": {"PENDING"},
    "INTERRUPTED": {"PENDING","FAILED","CANCELLED"},
    "CANCELLED": set(),
}


class PlatformError(RuntimeError):
    pass


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _json(value: Any) -> str:
    return json.dumps(value or {}, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _row(row: dict | None) -> dict | None:
    if row is None:
        return None
    out = dict(row)
    for k in ("request_id","app_id","environment_id","source_id","event_id","domain_id","route_id","secret_id","delivery_id","operation_id"):
        if k in out and out[k] is not None:
            out[k] = str(out[k])
    for k in ("created_at","updated_at","started_at","finished_at","received_at","processed_at","deleted_at","claim_expires_at"):
        if k in out:
            out[k] = registry.iso(out[k])
    for k in ("payload","config","detail","resource_usage","result"):
        if k in out and isinstance(out[k], str):
            out[k] = json.loads(out[k])
    return out


def normalize_hostname(hostname: str) -> str:
    host = str(hostname or "").strip().lower().rstrip('.')
    if not HOSTNAME_RE.fullmatch(host):
        raise PlatformError(f"invalid hostname: {hostname!r}")
    return host


def generate_subdomain(app_name: str, base_domain: str, environment: str = "default") -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", app_name.lower()).strip('-')[:40] or "app"
    env = re.sub(r"[^a-z0-9-]+", "-", environment.lower()).strip('-')[:20]
    label = slug if env in ("", "default", "production", "prod") else f"{slug}-{env}"
    label = label[:63].strip('-')
    if not NAME_RE.fullmatch(label):
        label = "app-" + hashlib.sha256(app_name.encode()).hexdigest()[:8]
    return normalize_hostname(f"{label}.{normalize_hostname(base_domain)}")


def verify_github_signature(payload_body: bytes, signature_header: str | None, secret: str) -> bool:
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), payload_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def validate_deployment_transition(current: str, target: str) -> None:
    if current == target:
        return
    allowed = DEPLOYMENT_TRANSITIONS.get(current)
    if allowed is None:
        raise PlatformError(f"unknown deployment status: {current}")
    if target not in allowed:
        raise PlatformError(f"invalid deployment transition: {current} -> {target}")


def deployment_idempotency_key(app_id: str, environment: str, commit_sha: str | None, source: str, nonce: str | None = None) -> str:
    base = f"{app_id}|{environment}|{commit_sha or ''}|{source}|{nonce or ''}"
    return hashlib.sha256(base.encode("utf-8")).hexdigest()


class PlatformStore:
    def __init__(self, conn, registry_schema: str = REGISTRY_SCHEMA, control_schema: str = CONTROL_SCHEMA):
        self.conn = conn
        self.rs = registry.schema_name(registry_schema)
        self.cs = registry.schema_name(control_schema)

    # --- environments ---
    def create_environment(self, app_id: str, name: str, config: dict | None = None) -> dict:
        env_id = str(uuid.uuid4())
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""INSERT INTO {self.rs}.application_environments (environment_id, app_id, name, config)
                    VALUES (%s,%s,%s,%s::jsonb)
                    ON CONFLICT (app_id, name) WHERE deleted_at IS NULL DO NOTHING
                    RETURNING *""",
                (env_id, str(app_id), name, _json(config or {})),
            )
            row = cur.fetchone()
            if row:
                self.conn.commit()
                return _row(row)
            cur.execute(
                f"SELECT * FROM {self.rs}.application_environments WHERE app_id=%s AND name=%s AND deleted_at IS NULL",
                (str(app_id), name),
            )
            existing = cur.fetchone()
            self.conn.commit()
            return _row(existing)

    def list_environments(self, app_id: str) -> list[dict]:
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"SELECT * FROM {self.rs}.application_environments WHERE app_id=%s AND deleted_at IS NULL ORDER BY name",
                (str(app_id),),
            )
            rows = [_row(r) for r in cur.fetchall()]
        self.conn.commit()
        return rows

    # --- git sources ---
    def upsert_git_source(self, app_id: str, data: dict) -> dict:
        source_id = str(data.get("source_id") or uuid.uuid4())
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""INSERT INTO {self.rs}.application_git_sources
                    (source_id, app_id, provider, repo_url, branch, commit_sha, deploy_key_ref, webhook_secret_ref, auto_deploy, config)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
                    ON CONFLICT (source_id) DO UPDATE SET repo_url=EXCLUDED.repo_url, branch=EXCLUDED.branch,
                      commit_sha=EXCLUDED.commit_sha, deploy_key_ref=EXCLUDED.deploy_key_ref,
                      webhook_secret_ref=EXCLUDED.webhook_secret_ref, auto_deploy=EXCLUDED.auto_deploy,
                      config=EXCLUDED.config, updated_at=now()
                    RETURNING *""",
                (source_id, str(app_id), data.get("provider","github"), data.get("repo_url",""), data.get("branch","main"),
                 data.get("commit_sha"), data.get("deploy_key_ref"), data.get("webhook_secret_ref"),
                 bool(data.get("auto_deploy", False)), _json(data.get("config") or {})),
            )
            row = _row(cur.fetchone())
        self.conn.commit()
        return row

    def list_git_sources(self, app_id: str) -> list[dict]:
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(f"SELECT * FROM {self.rs}.application_git_sources WHERE app_id=%s ORDER BY created_at DESC", (str(app_id),))
            rows = [_row(r) for r in cur.fetchall()]
        self.conn.commit()
        return rows

    def get_preferred_git_source(self, app_id: str) -> dict | None:
        rows = self.list_git_sources(app_id)
        if not rows:
            return None
        for row in rows:
            if row.get("auto_deploy"):
                return row
        return rows[0]

    # --- domains ---
    def create_domain(self, app_id: str, hostname: str, environment_name: str = "default", target_port: int = 80,
                      tls_enabled: bool = True, config: dict | None = None) -> dict:
        host = normalize_hostname(hostname)
        domain_id = str(uuid.uuid4())
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""INSERT INTO {self.rs}.application_domains
                    (domain_id, app_id, environment_name, hostname, target_port, tls_enabled, config)
                    VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb)
                    ON CONFLICT (hostname, path_prefix) WHERE deleted_at IS NULL DO NOTHING
                    RETURNING *""",
                (domain_id, str(app_id), environment_name, host, int(target_port), bool(tls_enabled), _json(config or {})),
            )
            row = cur.fetchone()
            if row:
                self.conn.commit()
                return _row(row)
            cur.execute(
                f"SELECT * FROM {self.rs}.application_domains WHERE hostname=%s AND path_prefix='/' AND deleted_at IS NULL",
                (host,),
            )
            existing = cur.fetchone()
            if existing and str(existing["app_id"]) != str(app_id):
                self.conn.rollback()
                raise PlatformError(f"hostname already assigned: {host}")
        self.conn.commit()
        return _row(existing)

    def list_domains(self, app_id: str | None = None) -> list[dict]:
        q = f"SELECT * FROM {self.rs}.application_domains WHERE deleted_at IS NULL"
        params: list[Any] = []
        if app_id:
            q += " AND app_id=%s"
            params.append(str(app_id))
        q += " ORDER BY hostname"
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(q, params)
            rows = [_row(r) for r in cur.fetchall()]
        self.conn.commit()
        return rows

    def update_domain_dns(self, domain_id: str, *, status: str, dns_record_id: str | None = None, last_error: str | None = None) -> dict:
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""UPDATE {self.rs}.application_domains
                    SET status=%s, dns_record_id=COALESCE(%s, dns_record_id), last_error=%s, updated_at=now()
                    WHERE domain_id=%s AND deleted_at IS NULL RETURNING *""",
                (status, dns_record_id, last_error, str(domain_id)),
            )
            row = cur.fetchone()
        self.conn.commit()
        return _row(row) if row else {}

    def delete_domain(self, domain_id: str) -> bool:
        with self.conn.cursor() as cur:
            cur.execute(f"UPDATE {self.rs}.application_domains SET deleted_at=now(), status='REMOVED', updated_at=now() WHERE domain_id=%s AND deleted_at IS NULL", (str(domain_id),))
            ok = cur.rowcount > 0
        self.conn.commit()
        return ok

    # --- deployment requests (control plane) ---
    def create_deployment_request(self, app_id: str, *, environment_name: str = "default", source_type: str = "manual",
                                  source_ref: str | None = None, commit_sha: str | None = None, image_ref: str | None = None,
                                  requested_by: str | None = None, idempotency_key: str | None = None,
                                  payload: dict | None = None) -> dict:
        req_id = str(uuid.uuid4())
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""INSERT INTO {self.cs}.deployment_requests
                    (request_id, app_id, environment_name, source_type, source_ref, commit_sha, image_ref, requested_by, idempotency_key, payload)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
                    ON CONFLICT (idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING
                    RETURNING *""",
                (req_id, str(app_id), environment_name, source_type, source_ref, commit_sha, image_ref, requested_by, idempotency_key, _json(payload or {})),
            )
            row = cur.fetchone()
            if row:
                self._audit(cur, app_id, requested_by, "deployment.requested", "deployment_request", req_id, {"source_type": source_type, "commit_sha": commit_sha})
                self.conn.commit()
                return _row(row)
            if idempotency_key:
                cur.execute(f"SELECT * FROM {self.cs}.deployment_requests WHERE idempotency_key=%s", (idempotency_key,))
                row = cur.fetchone()
        self.conn.commit()
        return _row(row)

    def list_deployment_requests(self, app_id: str | None = None, limit: int = 100) -> list[dict]:
        q = f"SELECT * FROM {self.cs}.deployment_requests"
        params: list[Any] = []
        if app_id:
            q += " WHERE app_id=%s"
            params.append(str(app_id))
        q += " ORDER BY created_at DESC LIMIT %s"
        params.append(max(1, min(int(limit), 500)))
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(q, params)
            rows = [_row(r) for r in cur.fetchall()]
        self.conn.commit()
        return rows

    def update_deployment_request_status(self, request_id: str, status: str, *, error: str | None = None,
                                         leader_generation: int | None = None, expected_status: str | None = None,
                                         claimed_by: str | None = None) -> dict | None:
        if status not in DEPLOYMENT_STATUSES:
            raise PlatformError(f"invalid status: {status}")
        with self.conn.cursor(row_factory=dict_row) as cur:
            if expected_status:
                validate_deployment_transition(expected_status, status)
                cur.execute(f"SELECT status FROM {self.cs}.deployment_requests WHERE request_id=%s FOR UPDATE", (str(request_id),))
                row = cur.fetchone()
                if not row:
                    self.conn.commit(); return None
                if row["status"] != expected_status:
                    self.conn.rollback()
                    raise PlatformError(f"status conflict: expected {expected_status} got {row['status']}")
            ts = ", started_at=COALESCE(started_at, now())" if status in ("CLAIMED","BUILDING","DEPLOYING") else ""
            if status in ("SUCCESS","FAILED","CANCELLED","ROLLED_BACK","INTERRUPTED"):
                ts += ", finished_at=now()"
            cur.execute(
                f"""UPDATE {self.cs}.deployment_requests SET status=%s, error=%s, leader_generation=COALESCE(%s, leader_generation), claimed_by=COALESCE(%s, claimed_by), updated_at=now() {ts}
                    WHERE request_id=%s RETURNING *""",
                (status, error, leader_generation, claimed_by, str(request_id)),
            )
            row = _row(cur.fetchone())
        self.conn.commit()
        return row

    # --- webhook inbox (control plane, durable + dedup) ---
    def record_webhook(self, *, provider: str, provider_delivery_id: str, app_id: str | None, repo_url: str | None,
                       ref_name: str | None, commit_sha: str | None, signature_valid: bool, payload: dict,
                       accepted: bool = False, status: str = "RECEIVED", error: str | None = None) -> tuple[dict, bool]:
        delivery_id = str(uuid.uuid4())
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""INSERT INTO {self.cs}.webhook_deliveries
                    (delivery_id, provider, provider_delivery_id, app_id, repo_url, ref_name, commit_sha, signature_valid, accepted, status, payload, error)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s)
                    ON CONFLICT (provider, provider_delivery_id) DO NOTHING
                    RETURNING *""",
                (delivery_id, provider, str(provider_delivery_id), str(app_id) if app_id else None, repo_url, ref_name, commit_sha,
                 bool(signature_valid), bool(accepted), status, _json(payload), error),
            )
            row = cur.fetchone()
            if row:
                self.conn.commit()
                return _row(row), True
            cur.execute(f"SELECT * FROM {self.cs}.webhook_deliveries WHERE provider=%s AND provider_delivery_id=%s", (provider, str(provider_delivery_id)))
            existing = _row(cur.fetchone())
        self.conn.commit()
        return existing, False

    def list_webhook_deliveries(self, app_id: str | None = None, limit: int = 100) -> list[dict]:
        q = f"SELECT * FROM {self.cs}.webhook_deliveries"
        params: list[Any] = []
        if app_id:
            q += " WHERE app_id=%s"; params.append(str(app_id))
        q += " ORDER BY received_at DESC LIMIT %s"; params.append(max(1, min(int(limit), 500)))
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(q, params); rows=[_row(r) for r in cur.fetchall()]
        self.conn.commit(); return rows

    # --- ingress desired routes (control plane) ---
    def upsert_ingress_route(self, *, app_id: str, hostname: str, target_port: int, environment_name: str = "default",
                             target_node_id: str | None = None, target_host: str | None = None, path_prefix: str = "/",
                             tls_enabled: bool = True, enabled: bool = True, source: str = "app-domain", leader_generation: int | None = None) -> dict:
        host = normalize_hostname(hostname)
        route_id = str(uuid.uuid4())
        config_hash = hashlib.sha256(_json({"host":host,"path":path_prefix,"node":target_node_id,"target":target_host,"port":target_port,"tls":tls_enabled,"enabled":enabled}).encode()).hexdigest()
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""INSERT INTO {self.cs}.ingress_desired_routes
                    (route_id, app_id, environment_name, hostname, path_prefix, target_node_id, target_host, target_port, tls_enabled, enabled, source, config_hash, leader_generation)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (hostname, path_prefix) DO UPDATE SET
                      app_id=EXCLUDED.app_id, environment_name=EXCLUDED.environment_name, target_node_id=EXCLUDED.target_node_id,
                      target_host=EXCLUDED.target_host, target_port=EXCLUDED.target_port, tls_enabled=EXCLUDED.tls_enabled,
                      enabled=EXCLUDED.enabled, source=EXCLUDED.source, config_hash=EXCLUDED.config_hash,
                      leader_generation=EXCLUDED.leader_generation, updated_at=now()
                    RETURNING *""",
                (route_id, str(app_id), environment_name, host, path_prefix, target_node_id, target_host, int(target_port), bool(tls_enabled), bool(enabled), source, config_hash, leader_generation),
            )
            row = _row(cur.fetchone())
        self.conn.commit()
        return row

    def list_ingress_routes(self, app_id: str | None = None, enabled_only: bool = False) -> list[dict]:
        q = f"SELECT * FROM {self.cs}.ingress_desired_routes WHERE 1=1"
        params: list[Any] = []
        if app_id: q += " AND app_id=%s"; params.append(str(app_id))
        if enabled_only: q += " AND enabled=true"
        q += " ORDER BY hostname, path_prefix"
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(q, params); rows=[_row(r) for r in cur.fetchall()]
        self.conn.commit(); return rows

    def delete_ingress_route(self, hostname: str, path_prefix: str = "/") -> bool:
        host = normalize_hostname(hostname)
        with self.conn.cursor() as cur:
            cur.execute(f"DELETE FROM {self.cs}.ingress_desired_routes WHERE hostname=%s AND path_prefix=%s", (host, path_prefix))
            ok = cur.rowcount > 0
        self.conn.commit(); return ok

    # --- audit ---
    def _audit(self, cur, app_id, actor, action, resource_type, resource_id, detail):
        cur.execute(
            f"INSERT INTO {self.cs}.deployment_audit (app_id, actor, action, resource_type, resource_id, detail) VALUES (%s,%s,%s,%s,%s,%s::jsonb)",
            (str(app_id) if app_id else None, actor, action, resource_type, str(resource_id) if resource_id else None, _json(detail)),
        )

    def list_audit(self, app_id: str | None = None, limit: int = 200) -> list[dict]:
        q = f"SELECT * FROM {self.cs}.deployment_audit"; params=[]
        if app_id: q += " WHERE app_id=%s"; params.append(str(app_id))
        q += " ORDER BY created_at DESC LIMIT %s"; params.append(max(1,min(int(limit),1000)))
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(q, params); rows=[_row(r) for r in cur.fetchall()]
        self.conn.commit(); return rows


def render_caddy_routes(routes: list[dict]) -> dict:
    """Render desired ingress routes into a Caddy JSON config fragment.

    Pure function: no side effects, no network. Routes target private
    Tailscale/worker hosts supplied in route rows.
    """
    apps = []
    for r in routes:
        if not r.get("enabled", True):
            continue
        host = normalize_hostname(r["hostname"])
        target = r.get("target_host")
        port = int(r["target_port"])
        if not target:
            continue
        dial = f"{target}:{port}"
        match: dict[str, list[str]] = {"host": [host]}
        prefix = str(r.get("path_prefix") or "/").strip()
        if prefix and prefix != "/":
            prefix = "/" + prefix.strip("/")
            match["path"] = [prefix + "/*"]
        apps.append({
            "match": [match],
            "handle": [{"handler": "reverse_proxy", "upstreams": [{"dial": dial}]}],
            "terminal": True,
        })
    return {
        "apps": {"http": {"servers": {"apps": {"listen": [":8080"], "routes": apps}}}}
    }
