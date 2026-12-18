#!/usr/bin/env python3
"""Fleet Management Dashboard — read-only visualization layer (Phase F).

Serves a small dark UI + JSON API over the *existing* Neon sources of
truth (registry, monitoring, control/lease). It reuses the platform's
own read paths (`infra_registry.list_nodes`,
`fleet_monitor.MonitoringStore`, `rotation.RotationStore`,
`recovery_jobs.RecoveryJobsStore`, `leadership.leadership_status`)
and only ever issues SELECTs on connections opened with
`default_transaction_read_only=on`.

Hard boundaries (by design, this module has no code path for them):
no leadership acquire/release, no rotation trigger, no VM wake/probe,
no recovery execution, no registry/control writes. The autonomous
rotation service is untouched and does not depend on this process.

Credentials stay server-side (existing `secrets/neon-*.env` files);
the browser only ever sees a curated projection — registry
`connection` blocks (SSH users/hosts/key refs) are stripped. API
access accepts either a username/password session (`/api/login` sets
an HttpOnly cookie) or the legacy `DASHBOARD_TOKEN` (Bearer,
`X-Dashboard-Token`, or `?token=` for old tunnel links), unless
started with `--allow-no-auth` (loopback preview only).

Run:  DASHBOARD_USER=admin DASHBOARD_PASS_HASH=<sha256-hex> \
          python3 scripts/dashboard_server.py
      -> http://127.0.0.1:8099/

Set credentials in the environment or in `secrets/dashboard.env`
(DASHBOARD_USER=..., DASHBOARD_PASS_HASH=...). Generating a sha256
hash: `printf '%s' 'password' | sha256sum`.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import hmac
import json
import mimetypes
import os
import secrets
import subprocess
import sys
import threading
import time
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
DASHBOARD_DIR = ROOT / "dashboard" / "dist"

STALE_AFTER_SECONDS = 900  # mirrors MonitorConfig.stale_after default
MAX_LIMIT = 200
DEFAULT_LIMIT = 50

# Session store (in-memory; single process, accessed by handler threads).
SESSIONS: dict[str, dict] = {}
SESSION_TTL_SECONDS = 8 * 3600  # 8 hours
SESSION_COOKIE = "fleet_dashboard_session"
SESSION_LOCK = threading.Lock()

# Resolved after load_envs() so secrets/dashboard.env is honoured.
DASHBOARD_USER = "admin"
DASHBOARD_PASS_HASH = ""


def login_enabled() -> bool:
    return bool(os.environ.get("DASHBOARD_USER") and os.environ.get("DASHBOARD_PASS_HASH"))


def username_matches(username: str) -> bool:
    return hmac.compare_digest(username, os.environ.get("DASHBOARD_USER", "admin"))


def verify_password(password: str) -> bool:
    """Verify against a bcrypt hash or a sha256 hex digest."""
    stored = os.environ.get("DASHBOARD_PASS_HASH", "").strip()
    if not stored:
        return False
    if stored.startswith("$2"):
        try:
            import bcrypt  # optional, only when a bcrypt hash is configured
        except ImportError:
            return False
        try:
            return bcrypt.checkpw(password.encode(), stored.encode())
        except (TypeError, ValueError):
            return False
    if len(stored) == 64 and all(c in "0123456789abcdefABCDEF" for c in stored):
        digest = hashlib.sha256(password.encode()).hexdigest()
        return hmac.compare_digest(digest, stored.lower())
    return False


def create_session(username: str) -> str:
    session_id = secrets.token_urlsafe(32)
    now = time.time()
    with SESSION_LOCK:
        SESSIONS[session_id] = {
            "username": username,
            "created": now,
            "expires": now + SESSION_TTL_SECONDS,
        }
    return session_id


def get_session(session_id: str) -> dict | None:
    with SESSION_LOCK:
        session = SESSIONS.get(session_id)
        if not session:
            return None
        if time.time() > session["expires"]:
            SESSIONS.pop(session_id, None)
            return None
        session["expires"] = time.time() + SESSION_TTL_SECONDS
        return dict(session)


def delete_session(session_id: str) -> None:
    with SESSION_LOCK:
        SESSIONS.pop(session_id, None)


def parse_cookie(cookie_header: str) -> dict:
    cookie = SimpleCookie()
    try:
        cookie.load(cookie_header)
    except CookieError:
        return {}
    return {k: v.value for k, v in cookie.items()}


def session_cookie_header(self, session_id: str | None = None) -> str:
    """HttpOnly session cookie; Secure when the proxy marks HTTPS."""
    forwarded = self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
    secure = ("; Secure" if forwarded == "https"
              or self.headers.get("X-Forwarded-Ssl", "").lower() == "on" else "")
    if session_id is None:
        return f"{SESSION_COOKIE}=; HttpOnly{secure}; SameSite=Lax; Path=/; Max-Age=0"
    return (f"{SESSION_COOKIE}={session_id}; HttpOnly{secure}; "
            f"SameSite=Lax; Path=/; Max-Age={SESSION_TTL_SECONDS}")


def load_envs() -> None:
    """Load existing server-side env files (same set the keeper/CLI use)."""
    for name in ("neon-registry.env", "neon-monitoring.env", "neon-lease.env",
                 "dashboard.env"):
        path = ROOT / "secrets" / name
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if key.startswith("export "):
                key = key[len("export "):].strip()
            os.environ.setdefault(key, value.strip().strip('"').strip("'"))


load_envs()  # before schema-bearing module imports (they read env at import)
DASHBOARD_USER = os.environ.get("DASHBOARD_USER", "admin")
DASHBOARD_PASS_HASH = os.environ.get("DASHBOARD_PASS_HASH", "")

import fleet_monitor as monitor  # noqa: E402
import infra_registry as registry  # noqa: E402
import leadership as leadership_mod  # noqa: E402
import recovery_jobs  # noqa: E402
import rotation as rotation_mod  # noqa: E402

REGISTRY_SCHEMA = os.environ.get("INFRA_REGISTRY_SCHEMA", "infra_registry")
MONITORING_SCHEMA = os.environ.get("INFRA_MONITORING_SCHEMA", "infra_monitoring")
CONTROL_SCHEMA = "infra_control"


class DashboardUnavailable(Exception):
    """Raised when a backing store cannot be read (mapped to 503)."""


# --------------------------------------------------------------------------
# Pure helpers (unit-tested without a database)
# --------------------------------------------------------------------------

def iso(value) -> str | None:
    return registry.iso(value)


def clamp_limit(raw: str | None, default: int = DEFAULT_LIMIT,
                maximum: int = MAX_LIMIT) -> int:
    try:
        value = int(raw) if raw is not None else default
    except (TypeError, ValueError):
        value = default
    return max(1, min(value, maximum))


def parse_offset(raw: str | None) -> int:
    try:
        return max(0, int(raw)) if raw is not None else 0
    except (TypeError, ValueError):
        return 0


def _aware(value) -> dt.datetime | None:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(value, dt.datetime) and value.tzinfo is None:
        return value.replace(tzinfo=dt.timezone.utc)
    return value


def freshness(row: dict | None, now: dt.datetime,
              stale_after: int = STALE_AFTER_SECONDS) -> tuple[bool, str | None]:
    """(is_fresh, age_seconds) for a node_health_latest row."""
    if not row:
        return False, None
    observed = _aware(row.get("observed_at"))
    if observed is None:
        return False, None
    age = (now - observed).total_seconds()
    return age <= stale_after, age


def evidence_kind(row: dict | None) -> str:
    """How the latest evidence was produced: verified vs inferred vs none."""
    if not row:
        return "none"
    ssh_state = row.get("ssh_state")
    if ssh_state == "ok":
        return "verified-ssh"
    if ssh_state == "not_applicable":
        return "local"
    if ssh_state == "skipped":
        return "inferred-tailscale"
    return f"probe-{ssh_state or 'unknown'}"


def public_node(node: dict) -> dict:
    """Curated registry projection — never includes connection secrets."""
    md = node.get("metadata") or {}
    return {
        "node_id": node.get("nodeId"),
        "display_name": node.get("displayName"),
        "instabox_name": md.get("instabox_name"),
        "instabox_id": md.get("instabox_id"),
        "lifecycle_state": node.get("lifecycleState"),
        "enabled": node.get("enabled"),
        "scheduling_eligible": node.get("schedulingEligible"),
        "maintenance_mode": node.get("maintenanceMode"),
        "controller_eligible": node.get("controllerEligible"),
        "runtime": node.get("runtime"),
        "labels": node.get("labels") or {},
        "resources": node.get("resources") or {},
    }


def holder_to_node_id(holder: str | None, nodes: list[dict]) -> str | None:
    """Map a lease holder hostname to a nodeId (instabox- prefix-insensitive,
    same rule as rotation's actual-holder persistence)."""
    if not holder:
        return None
    names = {holder, holder.removeprefix("instabox-")}
    for node in nodes:
        md = node.get("metadata") or {}
        candidates = {md.get("instabox_name"), md.get("instabox_id"),
                      node.get("nodeId"), node.get("displayName")}
        candidates |= {str(c).removeprefix("instabox-") for c in candidates if c}
        if names & candidates:
            return node.get("nodeId")
    return None


def bucket(health: str | None) -> str:
    if health in ("AVAILABLE", "BUSY"):
        return "available"
    if health in ("UNAVAILABLE", "SUSPECT"):
        return "unavailable"
    if health == "DISABLED" or health == "MAINTENANCE":
        return "disabled"
    return "sleeping_unknown"  # SLEEPING/AUTO_PAUSED/WAKE_PENDING/RESUMING/UNKNOWN/None


def summarize(node_views: list[dict]) -> dict:
    counts = {"total": len(node_views), "available": 0, "unavailable": 0,
              "sleeping_unknown": 0, "disabled": 0, "stale": 0}
    awake_verified = awake_inferred = 0
    for view in node_views:
        counts[bucket(view.get("health_state"))] += 1
        if view.get("stale"):
            counts["stale"] += 1
        elif bucket(view.get("health_state")) == "available":
            if view.get("evidence") == "verified-ssh":
                awake_verified += 1
            elif view.get("evidence") == "local":
                awake_verified += 1  # Runner A itself: local, directly known
            else:
                awake_inferred += 1
    counts["awake_verified"] = awake_verified
    counts["awake_inferred"] = awake_inferred
    counts["awake_total_fresh"] = awake_verified + awake_inferred
    return counts


def metric_series(observations: list[dict]) -> dict:
    """Extract only metrics actually stored in observations (no invention).
    Input may be newest-first; output is chronological."""
    series = {"memory_used_pct": [], "load1": [], "root_use_pct": []}
    for obs in reversed(observations or []):
        metrics = obs.get("metrics") or {}
        at = iso(obs.get("observed_at"))
        total, used = metrics.get("memory_total_mb"), metrics.get("memory_used_mb")
        if isinstance(total, (int, float)) and isinstance(used, (int, float)) and total > 0:
            series["memory_used_pct"].append(
                {"t": at, "v": round(100.0 * used / total, 2)})
        if isinstance(metrics.get("load1"), (int, float)):
            series["load1"].append({"t": at, "v": float(metrics["load1"])})
        root = metrics.get("root_use_pct")
        try:
            series["root_use_pct"].append({"t": at, "v": float(str(root).rstrip("%"))})
        except (TypeError, ValueError):
            pass
    for key in series:
        series[key] = series[key][-MAX_LIMIT:]
    return series


def detect_gaps(observations: list[dict], threshold_seconds: int = 7200,
                limit: int = 10) -> list[dict]:
    """Monitoring gaps: consecutive observations (any order) > threshold apart."""
    points = sorted((_aware(o.get("observed_at")) for o in observations or []),
                    key=lambda x: x or dt.datetime.min.replace(tzinfo=dt.timezone.utc))
    points = [p for p in points if p is not None]
    gaps = []
    for start, end in zip(points, points[1:]):
        seconds = (end - start).total_seconds()
        if seconds > threshold_seconds:
            gaps.append({"start": iso(start), "end": iso(end),
                         "gap_seconds": int(seconds)})
    return gaps[-limit:]


def leadership_timeline(history_desc: list[dict], current_node_id: str | None,
                        current_since: str | None,
                        now: dt.datetime) -> list[dict]:
    """Segments oldest->newest from succeeded handovers + current holder."""
    succeeded = [h for h in reversed(history_desc or [])
                 if h.get("outcome") == "succeeded"]
    segments = []
    for idx, entry in enumerate(succeeded):
        detail = entry.get("detail") or {}
        node_id = detail.get("actual_controller") or entry.get("to_candidate")
        end = (iso(succeeded[idx + 1].get("occurred_at"))
               if idx + 1 < len(succeeded) else None)
        segments.append({"node_id": node_id, "start": iso(entry.get("occurred_at")),
                         "end": end,
                         "generation_after": entry.get("leadership_generation_after"),
                         "current": False})
    if current_node_id:
        start = current_since
        if segments and segments[-1].get("node_id") == current_node_id:
            segments[-1]["end"] = None
            segments[-1]["current"] = True
        else:
            segments.append({"node_id": current_node_id, "start": start,
                             "end": None, "generation_after": None,
                             "current": True})
    elif segments:
        segments[-1]["current"] = False
    return segments


def jsonable(value):
    if isinstance(value, dt.datetime):
        return iso(value)
    if isinstance(value, dt.date):
        return value.isoformat()
    return str(value)


# --------------------------------------------------------------------------
# Read-only Neon provider (existing stores; SELECT-only connections)
# --------------------------------------------------------------------------

def _readonly_connect(env_name: str):
    import psycopg
    url = registry.database_url(env_name)
    return psycopg.connect(
        url, options="-c default_transaction_read_only=on", autocommit=True)


class NeonProvider:
    """Each method opens short-lived read-only connections and reuses the
    platform stores' read methods. Raises DashboardUnavailable on failure."""

    def __init__(self, tailscale_runner=subprocess.run):
        self._tailscale_runner = tailscale_runner
        self._ts_cache: tuple[float, dict] = (0.0, {})

    # -- registry ------------------------------------------------------
    def nodes(self) -> list[dict]:
        conn = _readonly_connect("NEON_REGISTRY_DATABASE_URL")
        try:
            return registry.list_nodes(conn, REGISTRY_SCHEMA, include_deleted=False)
        finally:
            conn.close()

    # -- monitoring ----------------------------------------------------
    def latest(self) -> dict[str, dict]:
        conn = _readonly_connect("NEON_MONITORING_DATABASE_URL")
        try:
            return monitor.MonitoringStore(conn, MONITORING_SCHEMA).fetch_latest()
        finally:
            conn.close()

    def observations(self, node_id: str, limit: int) -> list[dict]:
        conn = _readonly_connect("NEON_MONITORING_DATABASE_URL")
        try:
            return monitor.MonitoringStore(
                conn, MONITORING_SCHEMA).list_observations(node_id, limit)
        finally:
            conn.close()

    def events(self, limit: int) -> list[dict]:
        conn = _readonly_connect("NEON_MONITORING_DATABASE_URL")
        try:
            return monitor.MonitoringStore(conn, MONITORING_SCHEMA).list_events(limit)
        finally:
            conn.close()

    # -- leadership / rotation / recovery (control schema) -------------
    def leadership(self) -> dict:
        return leadership_mod.leadership_status()

    def rotation_state(self) -> dict | None:
        conn = _readonly_connect("NEON_LEASE_DATABASE_URL")
        try:
            return rotation_mod.RotationStore(conn, CONTROL_SCHEMA).load_state()
        finally:
            conn.close()

    def rotation_history(self, limit: int, offset: int = 0) -> list[dict]:
        conn = _readonly_connect("NEON_LEASE_DATABASE_URL")
        try:
            store = rotation_mod.RotationStore(conn, CONTROL_SCHEMA)
            rows = store.list_history(limit + offset)
            return rows[offset:]
        finally:
            conn.close()

    def recovery_counts(self) -> dict[str, int]:
        conn = _readonly_connect("NEON_LEASE_DATABASE_URL")
        try:
            return recovery_jobs.RecoveryJobsStore(
                conn, CONTROL_SCHEMA).counts_by_status()
        finally:
            conn.close()

    def recovery_jobs(self, limit: int) -> list[dict]:
        conn = _readonly_connect("NEON_LEASE_DATABASE_URL")
        try:
            return recovery_jobs.RecoveryJobsStore(
                conn, CONTROL_SCHEMA).list_jobs(limit=limit)
        finally:
            conn.close()

    # -- local Tailscale peer view (read-only daemon query, like monitor)
    def tailscale_peers(self) -> dict[str, dict]:
        now = time.monotonic()
        if now - self._ts_cache[0] < 15:
            return self._ts_cache[1]
        peers: dict[str, dict] = {}
        try:
            proc = self._tailscale_runner(
                ["tailscale", "status", "--json"], capture_output=True,
                text=True, timeout=10, check=False)
            data = json.loads(proc.stdout or "") if proc.returncode == 0 else {}
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
            data = {}
        entries = []
        if isinstance(data, dict):
            if isinstance(data.get("Self"), dict):
                entries.append(data["Self"])
            if isinstance(data.get("Peer"), dict):
                entries.extend(p for p in data["Peer"].values() if isinstance(p, dict))
        for peer in entries:
            host = str(peer.get("HostName") or "").strip()
            if host:
                record = {"online": bool(peer.get("Online")),
                          "ips": peer.get("TailscaleIPs") or [],
                          "last_seen": peer.get("LastSeen")}
                peers[host] = record
                # Registry instabox_name may omit the instabox- prefix
                # (Runner A: linux-workspace vs instabox-linux-workspace).
                peers.setdefault(host.removeprefix("instabox-"), record)
        self._ts_cache = (now, peers)
        return peers


# --------------------------------------------------------------------------
# Service: merges sources into API payloads (no writes anywhere)
# --------------------------------------------------------------------------

class DashboardService:
    def __init__(self, provider, now_fn=lambda: dt.datetime.now(dt.timezone.utc),
                 stale_after: int = STALE_AFTER_SECONDS):
        self.provider = provider
        self.now_fn = now_fn
        self.stale_after = stale_after

    def _node_views(self) -> tuple[list[dict], dict, dict | None, list[dict]]:
        provider = self.provider
        nodes = provider.nodes()
        latest = provider.latest()
        peers = provider.tailscale_peers()
        leadership = provider.leadership()
        leader_node_id = holder_to_node_id(leadership.get("holder"), nodes)
        now = self.now_fn()
        views = []
        for node in nodes:
            base = public_node(node)
            row = latest.get(base["node_id"])
            fresh, age = freshness(row, now, self.stale_after)
            peer = peers.get(base.get("instabox_name") or "")
            metrics = (row or {}).get("metrics") or {}
            mem_pct = None
            total, used = metrics.get("memory_total_mb"), metrics.get("memory_used_mb")
            if isinstance(total, (int, float)) and isinstance(used, (int, float)) and total > 0:
                mem_pct = round(100.0 * used / total, 1)
            try:
                root_pct = float(str(metrics.get("root_use_pct")).rstrip("%"))
            except (TypeError, ValueError):
                root_pct = None
            views.append({
                **base,
                "role": ("controller" if base["node_id"] == leader_node_id
                         and leadership.get("leader_active") else "standby"),
                "health_state": (row or {}).get("health_state"),
                "provider_state": (row or {}).get("provider_state"),
                "ssh_state": (row or {}).get("ssh_state"),
                "runtime_state": (row or {}).get("runtime_state"),
                "failure_category": (row or {}).get("failure_category"),
                "failure_detail": (row or {}).get("failure_detail"),
                "consecutive_failures": (row or {}).get("consecutive_failures"),
                "evidence": evidence_kind(row),
                "stale": not fresh,
                "evidence_age_seconds": int(age) if age is not None else None,
                "observed_at": iso((row or {}).get("observed_at")),
                "last_success_at": iso((row or {}).get("last_success_at")),
                "tailscale_ip": (peer or {}).get("ips", [None])[0] if peer else None,
                "tailscale_online": (peer or {}).get("online"),
                "memory_used_pct": mem_pct,
                "load1": metrics.get("load1") if isinstance(metrics.get("load1"), (int, float)) else None,
                "root_use_pct": root_pct,
                "docker_server_version": metrics.get("docker_server_version"),
                "container_count": metrics.get("container_count"),
            })
        return views, leadership, None, nodes

    def overview(self) -> dict:
        views, leadership, _, _ = self._node_views()
        state = self.provider.rotation_state()
        observed = [v["observed_at"] for v in views if v["observed_at"]]
        ready = [v for v in views if not v["stale"]]
        return {
            "generated_at": iso(self.now_fn()),
            "counts": summarize(views),
            "leader": {
                "holder": leadership.get("holder"),
                "node_id": holder_to_node_id(
                    leadership.get("holder"),
                    [{"nodeId": v["node_id"], "metadata": {
                        "instabox_name": v.get("instabox_name"),
                        "instabox_id": v.get("instabox_id")},
                      "displayName": v.get("display_name")} for v in views]),
                "active": bool(leadership.get("leader_active")),
                "generation": leadership.get("generation"),
                "expires_at": leadership.get("expires_at"),
                "lease_renewed_at": iso((leadership.get("lease") or {}).get("renewed_at")),
            },
            "rotation": _rotation_summary(state),
            "last_successful_cycle_at": max(observed) if observed else None,
            "fresh_nodes": len(ready),
        }

    def nodes(self) -> dict:
        views, leadership, _, _ = self._node_views()
        return {"generated_at": iso(self.now_fn()),
                "stale_after_seconds": self.stale_after,
                "leader_node_id": holder_to_node_id(
                    leadership.get("holder"),
                    [{"nodeId": v["node_id"], "metadata": {
                        "instabox_name": v.get("instabox_name"),
                        "instabox_id": v.get("instabox_id")},
                      "displayName": v.get("display_name")} for v in views]),
                "nodes": views}

    def leadership(self, history_limit: int = DEFAULT_LIMIT) -> dict:
        leadership = self.provider.leadership()
        state = self.provider.rotation_state()
        history = self.provider.rotation_history(history_limit)
        nodes = self.provider.nodes()
        leader_node_id = holder_to_node_id(leadership.get("holder"), nodes)
        lease = leadership.get("lease") or {}
        timeline = leadership_timeline(
            history, leader_node_id if leadership.get("leader_active") else None,
            iso(lease.get("acquired_at")), self.now_fn())
        return {
            "generated_at": iso(self.now_fn()),
            "leader": {
                "holder": leadership.get("holder"),
                "node_id": leader_node_id,
                "active": bool(leadership.get("leader_active")),
                "generation": leadership.get("generation"),
                "expires_at": leadership.get("expires_at"),
                "acquired_at": iso(lease.get("acquired_at")),
                "renewed_at": iso(lease.get("renewed_at")),
                "effective_state": lease.get("effective_state"),
            },
            "rotation": _rotation_summary(state),
            "history": [_public_history(h) for h in history],
            "timeline": timeline,
        }

    def rotation(self, limit: int, offset: int) -> dict:
        state = self.provider.rotation_state()
        history = self.provider.rotation_history(limit + 1, offset)
        return {
            "generated_at": iso(self.now_fn()),
            "state": _rotation_summary(state),
            "history": [_public_history(h) for h in history[:limit]],
            "has_more": len(history) > limit,
        }

    def monitoring(self, limit: int, node_id: str | None) -> dict:
        views, _, _, _ = self._node_views()
        node_ids = ([node_id] if node_id
                    else [v["node_id"] for v in views])
        recent: list[dict] = []
        gaps: dict[str, list[dict]] = {}
        series: dict[str, dict] = {}
        for nid in node_ids:
            if not nid:
                continue
            obs = self.provider.observations(nid, MAX_LIMIT)
            series[nid] = metric_series(obs)
            gaps[nid] = detect_gaps(obs)
            recent.extend({
                "node_id": nid,
                "health_state": o.get("health_state"),
                "ssh_state": o.get("ssh_state"),
                "runtime_state": o.get("runtime_state"),
                "failure_category": o.get("failure_category"),
                "observed_at": iso(o.get("observed_at")),
                "metrics": _public_metrics(o.get("metrics") or {}),
            } for o in obs)
        recent.sort(key=lambda r: r["observed_at"] or "", reverse=True)
        failures = [{
            "node_id": v["node_id"], "health_state": v["health_state"],
            "failure_category": v["failure_category"],
            "failure_detail": v["failure_detail"], "ssh_state": v["ssh_state"],
            "consecutive_failures": v["consecutive_failures"],
            "observed_at": v["observed_at"], "stale": v["stale"],
        } for v in views
            # Paused/disabled are expected states, not failures.
            if v["health_state"] in ("UNAVAILABLE", "SUSPECT", "UNKNOWN",
                                     "WAKE_PENDING", "RESUMING")
            or (v.get("consecutive_failures") or 0) > 0]
        events = self.provider.events(limit)
        return {
            "generated_at": iso(self.now_fn()),
            "observations": recent[:limit],
            "failures": failures,
            "events": [{
                "node_id": e.get("node_id"),
                "previous_health": e.get("previous_health"),
                "new_health": e.get("new_health"),
                "failure_category": e.get("failure_category"),
                "occurred_at": iso(e.get("occurred_at")),
            } for e in events],
            "metrics_series": series,
            "monitoring_gaps": gaps,
            "notes": ("CPU/memory trends are plotted only from metric keys "
                      "actually stored in observations; no-probe cycles "
                      "store guest_evidence only."),
        }

    def node_observations(self, node_id: str, limit: int) -> dict:
        obs = self.provider.observations(node_id, limit)
        return {
            "node_id": node_id,
            "observations": [{
                "health_state": o.get("health_state"),
                "ssh_state": o.get("ssh_state"),
                "runtime_state": o.get("runtime_state"),
                "failure_category": o.get("failure_category"),
                "observed_at": iso(o.get("observed_at")),
                "metrics": _public_metrics(o.get("metrics") or {}),
            } for o in obs],
            "metrics_series": metric_series(obs),
            "monitoring_gaps": detect_gaps(obs),
        }

    def recovery(self, limit: int) -> dict:
        counts = self.provider.recovery_counts()
        jobs = self.provider.recovery_jobs(limit)
        return {
            "generated_at": iso(self.now_fn()),
            "counts": {status: counts.get(status, 0) for status in
                       ("PENDING", "CLAIMED", "RUNNING", "SUCCEEDED",
                        "FAILED", "CANCELLED")},
            "jobs": [{
                "job_id": j.get("job_id"), "node_id": j.get("node_id"),
                "job_type": j.get("job_type"), "status": j.get("status"),
                "priority": j.get("priority"), "reason": j.get("reason"),
                "attempts": j.get("attempts"), "claimed_by": j.get("claimed_by"),
                "last_error": j.get("last_error"),
                "created_at": iso(j.get("created_at")),
                "updated_at": iso(j.get("updated_at")),
                "started_at": iso(j.get("started_at")),
                "finished_at": iso(j.get("finished_at")),
            } for j in jobs],
            "read_only": True,
        }


def _rotation_summary(state: dict | None) -> dict:
    if not state:
        return {"state": None}
    return {
        "state": state.get("state"),
        "current_controller": state.get("current_controller"),
        "next_candidate": state.get("next_candidate"),
        "next_handover_at": iso(state.get("next_handover_at")),
        "leadership_generation": state.get("leadership_generation"),
        "last_candidate": state.get("last_candidate"),
        "last_candidate_failed_at": iso(state.get("last_candidate_failed_at")),
        "min_interval_seconds": state.get("min_interval_seconds"),
        "max_interval_seconds": state.get("max_interval_seconds"),
        "wake_policy": state.get("wake_policy"),
        "updated_at": iso(state.get("updated_at")),
    }


def _public_history(entry: dict) -> dict:
    detail = entry.get("detail") or {}
    return {
        "id": entry.get("id"),
        "occurred_at": iso(entry.get("occurred_at")),
        "from_controller": entry.get("from_controller"),
        "to_candidate": entry.get("to_candidate"),
        "actual_controller": detail.get("actual_controller"),
        "new_holder": detail.get("new_holder"),
        "outcome": entry.get("outcome"),
        "generation_before": entry.get("leadership_generation_before"),
        "generation_after": entry.get("leadership_generation_after"),
        "wake_attempted": bool(entry.get("wake_attempted")),
    }


def _public_metrics(metrics: dict) -> dict:
    keep = ("load1", "memory_total_mb", "memory_used_mb", "root_use_pct",
            "root_fs", "docker_server_version", "runtime_detail",
            "guest_evidence", "container_count", "wake_outcome")
    return {k: metrics[k] for k in keep if k in metrics}


# --------------------------------------------------------------------------
# HTTP layer (stdlib only; GET-only API — writes are structurally impossible)
# --------------------------------------------------------------------------

STATIC_SUFFIXES = {".html", ".css", ".js", ".json", ".txt", ".map",
                   ".svg", ".png", ".jpg", ".jpeg", ".gif", ".ico",
                   ".woff", ".woff2", ".ttf"}
STATIC_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".map": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
}


def static_content_type(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in STATIC_CONTENT_TYPES:
        return STATIC_CONTENT_TYPES[suffix]
    content_type, _ = mimetypes.guess_type(path.name)
    if content_type:
        if content_type.startswith("text/") and "charset=" not in content_type:
            return f"{content_type}; charset=utf-8"
        return content_type
    return "application/octet-stream"


class DashboardHandler(BaseHTTPRequestHandler):
    service: DashboardService = None  # type: ignore[assignment]
    token: str | None = None
    login_enabled: bool = False
    static_dir: Path = DASHBOARD_DIR
    server_version = "FleetDashboard/1.0"

    def log_message(self, fmt, *args):  # keep stdout clean; log to stderr
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # -- helpers ---------------------------------------------------------
    def _send_json(self, payload: dict, status: int = 200,
                   headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, default=jsonable).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _session_id(self) -> str | None:
        cookies = parse_cookie(self.headers.get("Cookie") or "")
        return cookies.get(SESSION_COOKIE)

    def _authorized(self) -> bool:
        if not self.token and not self.login_enabled:
            return True  # --allow-no-auth
        session_id = self._session_id()
        if session_id and get_session(session_id):
            return True
        if not self.token:
            return False
        presented = self.headers.get("X-Dashboard-Token") or ""
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            presented = auth[7:].strip()
        if not presented:  # legacy tunnel links: ?token=...
            presented = parse_qs(urlparse(self.path).query).get("token", [""])[0]
        return hmac.compare_digest(presented, self.token)

    def _guarded(self, fn, status_ok: int = 200) -> None:
        try:
            payload = fn()
        except DashboardUnavailable as exc:
            sys.stderr.write(f"dashboard: provider failure: {exc}\n")
            self._send_json({"error": "database unavailable"}, status=503)
            return
        except Exception as exc:  # noqa: BLE001 - never leak internals
            sys.stderr.write(f"dashboard: unexpected failure: {exc!r}\n")
            self._send_json({"error": "internal error"}, status=500)
            return
        self._send_json(payload, status=status_ok)

    # -- routing -----------------------------------------------------------
    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        if path == "/api/healthz":
            self._send_json({"ok": True})
            return
        if path.startswith("/api/"):
            if not self._authorized():
                self._send_json({"error": "unauthorized"}, status=401)
                return
            self._api(path, query)
            return
        self._static(path)

    def _api(self, path: str, query: dict) -> None:
        if path == "/api/auth/status":
            self._send_json({"ok": True, "authenticated": True})
            return
        svc = self.service
        limit = clamp_limit(query.get("limit"))
        try:
            if path == "/api/overview":
                self._guarded(svc.overview)
            elif path == "/api/nodes":
                self._guarded(svc.nodes)
            elif path == "/api/leadership":
                self._guarded(lambda: svc.leadership(limit))
            elif path == "/api/rotation":
                self._guarded(lambda: svc.rotation(
                    limit, parse_offset(query.get("offset"))))
            elif path == "/api/monitoring":
                self._guarded(lambda: svc.monitoring(
                    limit, query.get("node_id") or None))
            elif path == "/api/recovery":
                self._guarded(lambda: svc.recovery(limit))
            elif path.startswith("/api/nodes/") and path.endswith("/observations"):
                node_id = unquote(path[len("/api/nodes/"):-len("/observations")])
                if not node_id or "/" in node_id:
                    self._send_json({"error": "not found"}, status=404)
                    return
                self._guarded(lambda: svc.node_observations(node_id, limit))
            else:
                self._send_json({"error": "not found"}, status=404)
        except DashboardUnavailable as exc:
            sys.stderr.write(f"dashboard: provider failure: {exc}\n")
            self._send_json({"error": "database unavailable"}, status=503)

    def _static(self, path: str) -> None:
        root = self.static_dir.resolve()
        if not root.is_dir():
            self._send_json({"error": "dashboard assets missing"}, status=503)
            return

        rel = unquote(path).lstrip("/")
        if not rel or rel.endswith("/"):
            rel += "index.html"
        candidate = root / rel
        if candidate.is_dir():
            candidate = candidate / "index.html"
        if not candidate.is_file() and not candidate.suffix:
            html = candidate.with_suffix(".html")
            if html.is_file():
                candidate = html

        resolved = candidate.resolve()
        if (resolved == root or root not in resolved.parents
                or not resolved.is_file()
                or resolved.suffix.lower() not in STATIC_SUFFIXES):
            self._send_json({"error": "not found"}, status=404)
            return

        body = resolved.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", static_content_type(resolved))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _method_not_allowed(self):
        self._send_json({"error": "method not allowed (read-only API)"}, status=405)

    # -- auth endpoints ------------------------------------------------------
    def do_POST(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/login":
            self._handle_login()
            return
        if path == "/api/logout":
            self._handle_logout()
            return
        self._method_not_allowed()

    def _handle_login(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            self._send_json({"error": "invalid request"}, status=400)
            return
        if length <= 0 or length > 4096:
            self._send_json({"error": "invalid request"}, status=400)
            return
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json({"error": "invalid json"}, status=400)
            return
        if not isinstance(data, dict):
            self._send_json({"error": "invalid json"}, status=400)
            return
        username = str(data.get("username") or "")
        password = str(data.get("password") or "")
        if (self.login_enabled and username_matches(username)
                and verify_password(password)):
            session_id = create_session(username)
            self._send_json(
                {"ok": True, "username": username},
                headers={"Set-Cookie": session_cookie_header(self, session_id)})
            return
        self._send_json({"error": "invalid credentials"}, status=401)

    def _handle_logout(self) -> None:
        session_id = self._session_id()
        if session_id:
            delete_session(session_id)
        self._send_json(
            {"ok": True},
            headers={"Set-Cookie": session_cookie_header(self, None)})

    do_PUT = _method_not_allowed
    do_PATCH = _method_not_allowed
    do_DELETE = _method_not_allowed


def wrap_provider(provider) -> DashboardService:
    """Adapt raw provider exceptions to DashboardUnavailable at call sites
    inside the service: simpler to wrap each method here."""
    class Guarded:
        def __getattr__(self, name):
            target = getattr(provider, name)
            if not callable(target):
                return target

            def call(*args, **kwargs):
                try:
                    return target(*args, **kwargs)
                except DashboardUnavailable:
                    raise
                except Exception as exc:  # noqa: BLE001
                    raise DashboardUnavailable(f"{name}: {exc}") from exc
            return call
    return DashboardService(Guarded())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8099)
    parser.add_argument("--static-dir", default=os.environ.get(
        "DASHBOARD_STATIC_DIR", str(DASHBOARD_DIR)),
        help="Frontend static assets to serve (Next.js export or legacy dist)")
    parser.add_argument("--allow-no-auth", action="store_true",
                        help="Loopback preview without any auth configured (not for shared hosts)")
    args = parser.parse_args(argv)
    token = os.environ.get("DASHBOARD_TOKEN") or None
    password_login = login_enabled()
    if not token and not password_login and not args.allow_no_auth:
        print("dashboard: no auth configured; refusing to start. "
              "Set DASHBOARD_USER + DASHBOARD_PASS_HASH (or legacy DASHBOARD_TOKEN), "
              "or pass --allow-no-auth for a loopback-only preview.",
              file=sys.stderr)
        return 2
    if not token and not password_login:
        print("dashboard: WARNING --allow-no-auth: API is unauthenticated",
              file=sys.stderr)
    DashboardHandler.service = wrap_provider(NeonProvider())
    DashboardHandler.token = token
    DashboardHandler.login_enabled = password_login
    DashboardHandler.static_dir = Path(args.static_dir).resolve()
    server = ThreadingHTTPServer((args.host, args.port), DashboardHandler)
    print(f"dashboard: listening on http://{args.host}:{args.port}/ "
          f"(read-only; token={'on' if token else 'off'}, "
          f"login={'on' if password_login else 'off'}, "
          f"static={DashboardHandler.static_dir})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
