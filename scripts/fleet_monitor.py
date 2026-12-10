#!/usr/bin/env python3
"""Phase D Part 1: lightweight, sleeping-aware, read-only fleet monitoring.

Design choices (see docs/monitoring.md):
- Python stdlib + psycopg only; SSH via the system OpenSSH client exactly
  like Ansible paths already use. No new dependencies, no daemon framework.
- The monitor is an observer: it never mutates the registry, never changes
  lifecycle states, never wakes sleeping VMs, and never remediates.
- Sleeping-aware classification is a pure function (`classify`) so the
  safety rules are unit-testable without touching real VMs.
- Persistence lives in the separate `infra_monitoring` schema; the runtime
  role has no DELETE. Observations are deduplicated (state/result changes
  plus an hourly heartbeat); latest-state rows are upserted in batches.
"""
from __future__ import annotations

import json
import os
import random
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import infra_registry as registry

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SCHEMA = os.environ.get("INFRA_MONITORING_SCHEMA", "infra_monitoring")
DEFAULT_DB_URL_ENV = "NEON_MONITORING_DATABASE_URL"

HEALTH_STATES = {"AVAILABLE", "BUSY", "SLEEPING", "SUSPECT", "UNAVAILABLE", "MAINTENANCE", "DISABLED", "UNKNOWN"}
PROVIDER_SLEEPING = {"paused", "sleeping", "suspended", "idle_paused"}


class MonitorError(registry.RegistryError):
    pass


@dataclass
class MonitorConfig:
    schema: str = DEFAULT_SCHEMA
    ssh_interval: int = 120          # reachability + SSH availability probe
    os_interval: int = 300           # CPU/RAM/disk observations (only after SSH ok)
    runtime_interval: int = 300      # Docker/runtime observation (only after SSH ok)
    excluded_interval: int = 300     # classification refresh for excluded/sleeping nodes (no network)
    connect_timeout: int = 10
    max_workers: int = 4             # bounded concurrency
    jitter: float = 0.2              # +/- fraction applied to every interval
    backoff_cap: int = 1800
    sleep_timeout_threshold: int = 3  # consecutive timeouts before SLEEPING/UNAVAILABLE
    stale_after: int = 900           # older than this, latest row is stale (not current)
    heartbeat_observation: int = 3600  # store an observation at least hourly even if unchanged


@dataclass
class ProbeResult:
    category: str  # ok|timeout|refused|auth_failed|dns_failed|config_error|failed|skipped|not_applicable
    detail: str = ""
    duration_ms: int = 0


@dataclass
class Classification:
    health: str
    ssh_state: str
    probe_allowed: bool
    failure_category: str | None = None
    detail: str = ""


def load_env_file(path: Path) -> None:
    if not Path(path).exists():
        return
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        os.environ.setdefault(key, value.strip().strip('"').strip("'"))


def assert_active_controller(active_flag: bool) -> None:
    """Single-controller guard for Part 1 (manual mode, not an election)."""
    if os.environ.get("INFRA_MONITOR_ROLE", "").strip().lower() == "standby":
        raise MonitorError("INFRA_MONITOR_ROLE=standby: monitoring must not run on the standby runner")
    if not active_flag:
        raise MonitorError(
            "refusing to start monitor loop without --active-controller: "
            "Part 1 runs on the active controller only (Runner A); Runner B stays passive")


def _idle_pause_possible(node: dict) -> bool:
    availability = ((node.get("metadata") or {}).get("availability") or {})
    return bool(availability.get("idle_pause_possible", True))


def is_local_node(node: dict) -> bool:
    conn = node.get("connection") or {}
    return conn.get("ansibleConnection") == "local" or conn.get("connectionType") == "local"


def classify(node: dict, probe: ProbeResult | None, *, provider_state: str | None,
             consecutive_timeouts: int, config: MonitorConfig) -> Classification:
    """Pure sleeping-aware classifier. `probe` is None when no probe ran yet."""
    lifecycle = str(node.get("lifecycleState") or "REGISTERED").upper()
    provider = str(provider_state or "unknown").strip().lower()

    if node.get("deletedAt") or lifecycle == "DEREGISTERED":
        return Classification("DISABLED", "skipped", False, "deregistered", "node is deregistered; excluded from monitoring")
    if not node.get("enabled", True) or lifecycle == "DISABLED":
        return Classification("DISABLED", "skipped", False, "disabled", "node disabled in registry; excluded from probing")
    if node.get("maintenanceMode") or lifecycle in ("MAINTENANCE", "DRAINING"):
        return Classification("MAINTENANCE", "skipped", False, "maintenance",
                              f"lifecycle={lifecycle}; excluded from probing")
    if lifecycle == "SLEEPING":
        return Classification("SLEEPING", "skipped", False, "sleeping", "registry lifecycle SLEEPING; never probed")
    if provider in PROVIDER_SLEEPING:
        return Classification("SLEEPING", "skipped", False, "sleeping",
                              f"provider state={provider}; never probed")
    if is_local_node(node):
        health = "BUSY" if lifecycle == "BUSY" else "AVAILABLE"
        return Classification(health, "not_applicable", False, None, "local controller node; no SSH probe")

    if probe is None:
        return Classification("UNKNOWN", "unknown", True, None, "probe due; provider state unknown")

    if probe.category == "ok":
        health = "BUSY" if lifecycle == "BUSY" else "AVAILABLE"
        return Classification(health, "ok", True, None, probe.detail or "ssh ok")
    if probe.category == "timeout":
        if consecutive_timeouts >= config.sleep_timeout_threshold:
            if _idle_pause_possible(node):
                return Classification("SLEEPING", "timeout", False, "timeout_probable_sleep",
                                      f"{consecutive_timeouts} consecutive SSH timeouts and idle-pause is possible; "
                                      "classified probable-sleeping, probing stopped (sleeping is not failure)")
            return Classification("UNAVAILABLE", "timeout", True, "timeout",
                                  f"{consecutive_timeouts} consecutive SSH timeouts")
        return Classification("SUSPECT", "timeout", True, "timeout",
                              f"ssh timeout ({consecutive_timeouts}/{config.sleep_timeout_threshold}); may be idle-paused")
    if probe.category == "auth_failed":
        return Classification("SUSPECT", "auth_failed", True, "auth_failed",
                              "ssh authentication failed; configuration/credential issue, not sleep")
    if probe.category == "config_error":
        return Classification("SUSPECT", "config_error", True, "config_error",
                              probe.detail or "local probe configuration error")
    if probe.category == "refused":
        health = "UNAVAILABLE" if consecutive_timeouts >= config.sleep_timeout_threshold else "SUSPECT"
        return Classification(health, "refused", True, "refused",
                              "ssh connection refused (host reachable, ssh not accepting)")
    health = "UNAVAILABLE" if consecutive_timeouts >= config.sleep_timeout_threshold else "SUSPECT"
    return Classification(health, probe.category, True, probe.category,
                          probe.detail or f"ssh probe failed: {probe.category}")


def categorize_ssh(returncode: int, stdout: str, stderr: str, timed_out: bool) -> ProbeResult:
    if returncode == 0:
        return ProbeResult("ok", (stdout or "").strip()[:200])
    text = (stderr or "").lower()
    if timed_out or "timed out" in text or "timeout" in text or "connection timed out" in text or "operation timed out" in text:
        return ProbeResult("timeout", "ssh connect timed out")
    if "permission denied" in text:
        return ProbeResult("auth_failed", "ssh authentication failed")
    if "connection refused" in text:
        return ProbeResult("refused", "ssh connection refused")
    if "could not resolve" in text or "name or service not known" in text or "temporary failure in name resolution" in text:
        return ProbeResult("dns_failed", "hostname resolution failed")
    detail = (stderr or stdout or f"ssh exited {returncode}").strip().splitlines()[0][:300] if (stderr or stdout) else f"ssh exited {returncode}"
    return ProbeResult("failed", detail)


class SshProber:
    """Bounded SSH exec prober. `runner` is injectable for tests."""

    def __init__(self, node: dict, config: MonitorConfig, runner=subprocess.run):
        self.node = node
        self.config = config
        self.runner = runner
        conn = node.get("connection") or {}
        self.host = conn.get("ansibleHost")
        self.port = int(conn.get("ansiblePort") or 22)
        self.user = conn.get("ansibleUser")
        key_ref = conn.get("privateKeyRef")
        self.key_path: Path | None = None
        self.config_error: str | None = None
        if not self.host or not self.user:
            self.config_error = "node connection missing ansibleHost/ansibleUser"
        elif key_ref and conn.get("ansibleConnection", "ssh") == "ssh":
            p = Path(key_ref).expanduser()
            if not p.is_absolute():
                p = ROOT / p
            if p.exists():
                self.key_path = p
            else:
                self.config_error = f"private key not found: {key_ref}"

    def _argv(self, remote: list[str]) -> list[str]:
        argv = [
            "ssh", "-o", "BatchMode=yes", "-o", "ConnectionAttempts=1",
            "-o", f"ConnectTimeout={self.config.connect_timeout}",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"UserKnownHostsFile={ROOT / 'secrets' / 'ssh' / 'known_hosts'}",
            "-p", str(self.port),
        ]
        if self.key_path:
            argv += ["-i", str(self.key_path), "-o", "IdentitiesOnly=yes"]
        argv.append(f"{self.user}@{self.host}")
        argv += remote
        return argv

    def _exec(self, remote: list[str]) -> ProbeResult:
        if self.config_error:
            return ProbeResult("config_error", self.config_error)
        started = time.monotonic()
        try:
            proc = self.runner(
                self._argv(remote), capture_output=True, text=True,
                timeout=self.config.connect_timeout + 5, check=False,
            )
        except subprocess.TimeoutExpired:
            return ProbeResult("timeout", "ssh connect timed out", int((time.monotonic() - started) * 1000))
        except OSError as exc:
            return ProbeResult("config_error", f"cannot execute ssh: {exc}")
        result = categorize_ssh(proc.returncode, proc.stdout or "", proc.stderr or "", timed_out=False)
        result.duration_ms = int((time.monotonic() - started) * 1000)
        return result

    def probe(self) -> ProbeResult:
        return self._exec(["true"])

    def collect_os_text(self) -> str:
        if self.config_error:
            return ""
        try:
            proc = self.runner(self._argv(["sh", "-c",
                                           "cat /proc/loadavg 2>/dev/null; free -m 2>/dev/null | head -2; df -P / 2>/dev/null | tail -1"]),
                               capture_output=True, text=True,
                               timeout=self.config.connect_timeout + 5, check=False)
        except (subprocess.TimeoutExpired, OSError):
            return ""
        return (proc.stdout or "") if proc.returncode == 0 else ""

    def collect_runtime(self) -> tuple[str, str, str]:
        """(state, detail, version) for the container runtime; SSH ok assumed."""
        if self.config_error:
            return "unknown", self.config_error, ""
        try:
            proc = self.runner(self._argv(["docker", "version", "--format", "{{.Server.Version}}"]),
                               capture_output=True, text=True,
                               timeout=self.config.connect_timeout + 5, check=False)
        except (subprocess.TimeoutExpired, OSError) as exc:
            return "unknown", f"runtime check error: {exc}", ""
        if proc.returncode == 0 and (proc.stdout or "").strip():
            return "ok", "docker server responding", (proc.stdout or "").strip().splitlines()[0][:100]
        text = ((proc.stderr or "") + (proc.stdout or "")).lower()
        if "command not found" in text or "not found" in text and "docker" in text:
            return "unknown", "docker CLI not present on node", ""
        return "failed", ((proc.stderr or "docker version failed").strip().splitlines() or ["docker version failed"])[0][:300], ""


def parse_os_metrics(text: str) -> dict:
    metrics: dict = {}
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if lines:
        parts = lines[0].split()
        try:
            metrics["load1"] = float(parts[0])
        except (ValueError, IndexError):
            pass
    for ln in lines[1:]:
        if ln.startswith("Mem:"):
            f = ln.split()
            try:
                metrics["memory_total_mb"] = int(f[1]); metrics["memory_used_mb"] = int(f[2])
            except (ValueError, IndexError):
                pass
        elif ln.startswith("/dev/") or ln.startswith("Filesystem"):
            f = ln.split()
            if f and f[0] != "Filesystem" and len(f) >= 5:
                metrics["root_fs"] = f[0]
                metrics["root_use_pct"] = f[4]
    return metrics


def compute_delay(interval: int, consecutive_failures: int, config: MonitorConfig,
                  rng: random.Random | None = None) -> float:
    rng = rng or random
    if consecutive_failures <= 0:
        base = float(interval)
    else:
        base = min(float(config.backoff_cap), float(interval) * (2 ** min(consecutive_failures, 10)))
    jitter = 1.0 + rng.uniform(-config.jitter, config.jitter)
    return max(1.0, base * jitter)


def should_observe(prev: dict | None, row: dict, now: datetime, config: MonitorConfig) -> bool:
    if prev is None:
        return True
    key = ("health_state", "ssh_state", "runtime_state", "failure_category")
    if any(prev.get(k) != row.get(k) for k in key):
        return True
    prev_at = prev.get("observed_at")
    if prev_at is None:
        return True
    if isinstance(prev_at, str):
        prev_at = datetime.fromisoformat(prev_at.replace("Z", "+00:00"))
    return (now - prev_at).total_seconds() >= config.heartbeat_observation


def with_staleness(row: dict, now: datetime, config: MonitorConfig) -> dict:
    out = dict(row)
    observed = out.get("observed_at")
    if isinstance(observed, str):
        observed = datetime.fromisoformat(observed.replace("Z", "+00:00"))
    stale = True
    if isinstance(observed, datetime):
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=timezone.utc)
        stale = (now - observed).total_seconds() > config.stale_after
    out["stale"] = stale
    out["displayHealth"] = "UNKNOWN" if stale else out.get("health_state")
    return out


def evaluate_node(node: dict, prober, *, provider_state: str | None, prev: dict | None,
                  config: MonitorConfig, source: str, now: datetime,
                  do_os: bool = False, do_runtime: bool = False) -> dict:
    """Classify one node (probing only when allowed) into a latest-row dict."""
    pre = classify(node, None, provider_state=provider_state, consecutive_timeouts=0, config=config)
    probe: ProbeResult | None = None
    metrics: dict = {}
    runtime_state = "skipped"
    if pre.probe_allowed:
        probe = prober.probe()
    prev_timeouts = int((prev or {}).get("consecutive_timeouts") or 0)
    prev_failures = int((prev or {}).get("consecutive_failures") or 0)
    timeouts = prev_timeouts + 1 if (probe and probe.category == "timeout") else 0
    failures = prev_failures + 1 if (probe and probe.category != "ok") else 0
    cls = classify(node, probe, provider_state=provider_state, consecutive_timeouts=timeouts, config=config)
    if probe is not None and probe.category == "ok":
        if do_os and hasattr(prober, "collect_os_text"):
            metrics.update(parse_os_metrics(prober.collect_os_text()))
        if do_runtime and hasattr(prober, "collect_runtime"):
            state, detail, version = prober.collect_runtime()
            runtime_state = state
            metrics["runtime_detail"] = detail
            if version:
                metrics["docker_server_version"] = version
        elif cls.ssh_state == "not_applicable":
            runtime_state = "not_applicable"
    elif probe is None and cls.ssh_state == "not_applicable":
        runtime_state = "not_applicable"
    row = {
        "node_id": node["nodeId"],
        "health_state": cls.health,
        "provider_state": str(provider_state or "unknown").lower(),
        "ssh_state": cls.ssh_state,
        "runtime_state": runtime_state,
        "lifecycle_state": str(node.get("lifecycleState") or "").upper() or None,
        "failure_category": cls.failure_category,
        "failure_detail": (cls.detail or None) if cls.failure_category else None,
        "source": source,
        "consecutive_failures": failures,
        "consecutive_timeouts": timeouts,
        "metrics": metrics,
        "observed_at": now,
        "last_success_at": (prev or {}).get("last_success_at") if prev else None,
    }
    if probe is not None and probe.category == "ok":
        row["last_success_at"] = now
    return row


def run_cycle(nodes: list[dict], prev_map: dict, config: MonitorConfig, *,
              prober_factory, provider_states: dict | None = None, source: str = "scheduler",
              now: datetime | None = None, do_os: bool = False, do_runtime: bool = False) -> list[dict]:
    """Evaluate due nodes with bounded concurrency. Excluded nodes still
    classify (no network) so their latest rows stay meaningful."""
    now = now or datetime.now(timezone.utc)
    provider_states = provider_states or {}

    def work(node):
        prev = prev_map.get(node["nodeId"])
        pstate = provider_states.get((node.get("metadata") or {}).get("instabox_id")) \
            or provider_states.get((node.get("metadata") or {}).get("instabox_name")) \
            or provider_states.get(node["nodeId"])
        return evaluate_node(node, prober_factory(node), provider_state=pstate, prev=prev,
                             config=config, source=source, now=now, do_os=do_os, do_runtime=do_runtime)

    with ThreadPoolExecutor(max_workers=max(1, config.max_workers)) as pool:
        return list(pool.map(work, nodes))


def fetch_provider_states(runner=subprocess.run, timeout: int = 30) -> dict:
    """Opt-in read-only provider state via existing `instabox ls --json`.

    Returns {machine_id or name: raw state string}. Any failure -> {} and
    every node remains UNKNOWN. Never guesses, never wakes anything.
    """
    try:
        proc = runner(["instabox", "ls", "--json"], capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if proc.returncode != 0:
        return {}
    try:
        data = json.loads(proc.stdout or "")
    except json.JSONDecodeError:
        return {}
    if isinstance(data, dict):
        data = data.get("machines", [])
    out: dict = {}
    if isinstance(data, list):
        for m in data:
            if not isinstance(m, dict):
                continue
            state = str(m.get("state") or "").strip().lower()
            if not state:
                continue
            if m.get("id"):
                out[str(m["id"])] = state
            if m.get("name"):
                out[str(m["name"])] = state
    return out


class MonitoringStore:
    def __init__(self, conn, schema: str = DEFAULT_SCHEMA):
        self.conn = conn
        # Dedicated connection: autocommit so read transactions cannot turn
        # the persist savepoint into an outer rollback on close. Batch
        # writes still use an explicit transaction.
        try:
            conn.autocommit = True
        except Exception:
            pass
        self.s = registry.schema_name(schema)

    def fetch_latest(self, node_ids: list[str] | None = None) -> dict[str, dict]:
        from psycopg.rows import dict_row
        with self.conn.cursor(row_factory=dict_row) as cur:
            if node_ids:
                cur.execute(f"SELECT * FROM {self.s}.node_health_latest WHERE node_id = ANY(%s)", (node_ids,))
            else:
                cur.execute(f"SELECT * FROM {self.s}.node_health_latest")
            return {row["node_id"]: dict(row) for row in cur.fetchall()}

    def persist_batch(self, rows: list[dict], prev_map: dict, config: MonitorConfig) -> dict:
        """One transaction: upsert latest, insert deduped observations/events."""
        s = self.s
        observed = persisted_events = 0
        with self.conn.transaction():
            with self.conn.cursor() as cur:
                for row in rows:
                    cur.execute(
                        f"""
                        INSERT INTO {s}.node_health_latest
                          (node_id, health_state, provider_state, ssh_state, runtime_state,
                           lifecycle_state, failure_category, failure_detail, source,
                           consecutive_failures, consecutive_timeouts, metrics, observed_at, last_success_at)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s)
                        ON CONFLICT (node_id) DO UPDATE SET
                          health_state=EXCLUDED.health_state, provider_state=EXCLUDED.provider_state,
                          ssh_state=EXCLUDED.ssh_state, runtime_state=EXCLUDED.runtime_state,
                          lifecycle_state=EXCLUDED.lifecycle_state, failure_category=EXCLUDED.failure_category,
                          failure_detail=EXCLUDED.failure_detail, source=EXCLUDED.source,
                          consecutive_failures=EXCLUDED.consecutive_failures,
                          consecutive_timeouts=EXCLUDED.consecutive_timeouts, metrics=EXCLUDED.metrics,
                          observed_at=EXCLUDED.observed_at,
                          last_success_at=GREATEST(node_health_latest.last_success_at, EXCLUDED.last_success_at),
                          updated_at=now()
                        """,
                        (row["node_id"], row["health_state"], row["provider_state"], row["ssh_state"],
                         row["runtime_state"], row["lifecycle_state"], row["failure_category"],
                         row["failure_detail"], row["source"], row["consecutive_failures"],
                         row["consecutive_timeouts"], json.dumps(row.get("metrics") or {}),
                         row["observed_at"], row.get("last_success_at")),
                    )
                    prev = prev_map.get(row["node_id"])
                    if should_observe(prev, row, row["observed_at"], config):
                        cur.execute(
                            f"""
                            INSERT INTO {s}.health_observations
                              (node_id, health_state, provider_state, ssh_state, runtime_state,
                               failure_category, failure_detail, source, metrics, observed_at)
                            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s)
                            """,
                            (row["node_id"], row["health_state"], row["provider_state"], row["ssh_state"],
                             row["runtime_state"], row["failure_category"], row["failure_detail"],
                             row["source"], json.dumps(row.get("metrics") or {}), row["observed_at"]),
                        )
                        observed += 1
                    if prev is None or prev.get("health_state") != row["health_state"]:
                        cur.execute(
                            f"INSERT INTO {s}.health_state_events (node_id, previous_health, new_health, failure_category, source, occurred_at) "
                            "VALUES (%s,%s,%s,%s,%s,%s)",
                            (row["node_id"], (prev or {}).get("health_state"), row["health_state"],
                             row["failure_category"], row["source"], row["observed_at"]),
                        )
                        persisted_events += 1
        return {"latest_upserted": len(rows), "observations": observed, "events": persisted_events}

    def list_events(self, limit: int = 50) -> list[dict]:
        from psycopg.rows import dict_row
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"SELECT * FROM {self.s}.health_state_events ORDER BY occurred_at DESC LIMIT %s",
                (max(1, min(int(limit), 500)),),
            )
            return [dict(r) for r in cur.fetchall()]

    def list_observations(self, node_id: str, limit: int = 20) -> list[dict]:
        from psycopg.rows import dict_row
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"SELECT * FROM {self.s}.health_observations WHERE node_id = %s ORDER BY observed_at DESC LIMIT %s",
                (node_id, max(1, min(int(limit), 200))),
            )
            return [dict(r) for r in cur.fetchall()]


def target_nodes(nodes: list[dict]) -> list[dict]:
    """Daemon targets: registered, non-deleted nodes (exclusions classify without probing)."""
    return [n for n in nodes if not n.get("deletedAt") and str(n.get("lifecycleState") or "").upper() != "DEREGISTERED"]
