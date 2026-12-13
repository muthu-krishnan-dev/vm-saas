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

import fcntl
import json
import os
import random
import signal
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import infra_registry as registry
import lease as _exec_lease

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SCHEMA = os.environ.get("INFRA_MONITORING_SCHEMA", "infra_monitoring")
DEFAULT_DB_URL_ENV = "NEON_MONITORING_DATABASE_URL"

HEALTH_STATES = {"AVAILABLE", "BUSY", "SLEEPING", "SUSPECT", "UNAVAILABLE", "MAINTENANCE",
                 "DISABLED", "UNKNOWN", "AUTO_PAUSED", "WAKE_PENDING", "RESUMING"}
PROVIDER_SLEEPING = {"paused", "sleeping", "suspended", "idle_paused"}
# Auto-pause wake flow (see classify/evaluate_node): a VM suspected of provider
# auto-pause is woken by controlled SSH attempts. WAKE_HEALTH_STATES are the
# in-episode health states; none of them may create recovery jobs (policy only
# acts on UNAVAILABLE) and a successful resume lands in AVAILABLE/BUSY.
WAKE_HEALTH_STATES = {"AUTO_PAUSED", "WAKE_PENDING", "RESUMING"}
WAKE_TRANSIENT_CATEGORIES = {"failed", "refused", "dns_failed"}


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
    resume_gap_threshold: int = 60     # wall-vs-monotonic drift (s) treated as a sandbox pause/resume
    resume_stall_threshold: int = 90   # wall gap (s) between loop iterations treated as a stall/resume
    wake_enabled: bool = True            # controlled SSH wake attempts for suspected auto-pause
    wake_policy: str = "episode"         # episode|none|manual|next_candidate (see resolve_wake_enabled)
    wake_max_attempts: int = 3           # bounded wake attempts per episode (incl. detection probe)
    resume_timeout_seconds: int = 45     # wait between wake attempts (resume window / retry interval)


WAKE_POLICIES = {"episode", "none", "manual", "next_candidate"}


def resolve_wake_enabled(policy: str, *, one_shot: bool = False) -> bool:
    """Map an explicit wake policy to the classifier's wake_enabled flag.

    - ``episode`` (default, legacy): automatic bounded wake episodes in the
      monitor loop and in one-shot checks — historic behaviour, unchanged.
    - ``none``: never wake (loop or check).
    - ``manual``: only an explicit one-shot ``monitor check`` on a named
      node may wake; the loop never does.
    - ``next_candidate``: the monitor loop/checks never wake fleet-wide;
      waking is owned solely by controller rotation for its single
      selected candidate (see scripts/rotation.py).
    """
    if policy == "episode":
        return True
    if policy == "none":
        return False
    if policy == "manual":
        return bool(one_shot)
    if policy == "next_candidate":
        return False
    raise MonitorError(f"unknown wake policy: {policy!r} (expected one of {sorted(WAKE_POLICIES)})")


@dataclass
class ProbeResult:
    category: str  # ok|timeout|refused|auth_failed|dns_failed|config_error|provider_stopped|failed|skipped|not_applicable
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


def _wake_eligible(node: dict) -> bool:
    """A VM we actually want running may be woken from suspected auto-pause.

    Excluded/disabled/maintenance/sleeping-lifecycle/local nodes are already
    returned earlier by classify(); this adds the scheduling-eligibility and
    registry-lifecycle gates for the wake flow specifically.
    """
    if node.get("deletedAt") or not node.get("enabled", True):
        return False
    if not node.get("schedulingEligible", True):
        return False
    lifecycle = str(node.get("lifecycleState") or "REGISTERED").upper()
    if lifecycle in ("SLEEPING", "MAINTENANCE", "DRAINING", "DISABLED", "DEREGISTERED"):
        return False
    return not is_local_node(node)


def is_local_node(node: dict) -> bool:
    conn = node.get("connection") or {}
    return conn.get("ansibleConnection") == "local" or conn.get("connectionType") == "local"


def classify(node: dict, probe: ProbeResult | None, *, provider_state: str | None,
             consecutive_timeouts: int, config: MonitorConfig,
             guest_evidence: str | None = None,
             consecutive_failures: int | None = None,
             wake_attempts: int = 0) -> Classification:
    """Pure sleeping-aware classifier. `probe` is None when no probe ran yet.

    Management connectivity (SSH) is deliberately separated from VM
    availability: repeated SSH failures alone never prove a VM is down.
    `UNAVAILABLE` requires independent evidence — provider state
    failed/stopped, a provider-stopped SSH gateway refusal, or guest
    offline evidence (e.g. passive Tailscale)
    combined with repeated failures on a node that cannot idle-pause.
    Guest-alive evidence caps any SSH failure at SUSPECT. Auth/config
    failures are always SUSPECT. Without independent evidence the result
    stays SUSPECT/UNKNOWN rather than inventing certainty.
    `guest_evidence` is "alive", "offline", or None (unknown).

    Auto-pause wake flow: InstaBox pauses inactive VMs and an SSH connection
    attempt resumes them (verified live), while an explicitly powered-off VM
    refuses with `provider_stopped` and cannot be woken. When timeouts reach
    the sleep threshold on a wake-eligible, idle-pause-possible node, instead
    of terminal probable-SLEEPING the classifier opens a bounded wake episode
    (`wake_attempts` = attempts already made in this episode, from the
    previous latest row): attempt 1 -> AUTO_PAUSED, further timeouts ->
    WAKE_PENDING, transient SSH responses mid-episode -> RESUMING. Exhausting
    `wake_max_attempts` falls through to the pre-existing probable-sleep /
    SUSPECT outcomes (never UNAVAILABLE from wake timeouts alone). Auth/config
    failures and guest-alive evidence abort the episode before this logic;
    `provider_stopped` never enters it.
    """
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
        # No-probe (passive) mode: classify purely from independent guest
        # evidence (e.g. passive Tailscale). This is the primary-only
        # service model: secondaries are never SSH-probed (probing would
        # reset their idle timers and keep them awake), so availability
        # comes from control-plane presence only. Evidence lag is
        # documented on fetch_tailscale_evidence (Online can lag a freeze).
        evidence = str(guest_evidence or "").strip().lower() or None
        if evidence == "alive":
            health = "BUSY" if lifecycle == "BUSY" else "AVAILABLE"
            return Classification(health, "skipped", False, None,
                                  "guest alive via passive Tailscale evidence; no SSH probe")
        if evidence == "offline":
            if _idle_pause_possible(node):
                return Classification("SLEEPING", "skipped", False, "tailscale_offline",
                                      "guest offline via passive Tailscale evidence and idle-pause "
                                      "is possible; treated as sleeping (paused), not failure")
            return Classification("UNAVAILABLE", "skipped", False, "tailscale_offline",
                                  "guest offline via passive Tailscale evidence and idle-pause "
                                  "is not possible; unavailable")
        return Classification("UNKNOWN", "unknown", True, None, "probe due; provider state unknown")

    if probe.category == "ok":
        health = "BUSY" if lifecycle == "BUSY" else "AVAILABLE"
        return Classification(health, "ok", True, None, probe.detail or "ssh ok")
    if probe.category == "auth_failed":
        return Classification("SUSPECT", "auth_failed", True, "auth_failed",
                              "ssh authentication failed; configuration/credential issue, not sleep")
    if probe.category == "config_error":
        return Classification("SUSPECT", "config_error", True, "config_error",
                              probe.detail or "local probe configuration error")

    failures = consecutive_timeouts if consecutive_failures is None else consecutive_failures
    evidence = str(guest_evidence or "").strip().lower() or None
    if evidence == "alive":
        return Classification("SUSPECT", probe.category, True, probe.category,
                              f"ssh {probe.category} but guest alive via independent evidence "
                              f"(evidence={evidence}); management path only, VM availability "
                              "not in question — not escalated")
    if probe.category == "provider_stopped":
        return Classification("UNAVAILABLE", "provider_stopped", True, "provider_stopped",
                              "ssh gateway refused the connection stating the machine is stopped "
                              "(independent provider evidence in the refusal itself); the VM cannot "
                              "be reached until it is started externally")
    if provider in ("failed", "stopped"):
        return Classification("UNAVAILABLE", probe.category, True, probe.category,
                              f"ssh {probe.category} with provider state={provider} "
                              "(independent evidence of VM unavailability)")
    if probe.category == "timeout":
        if consecutive_timeouts >= config.sleep_timeout_threshold:
            if _idle_pause_possible(node):
                if config.wake_enabled and _wake_eligible(node):
                    attempts = wake_attempts + 1
                    if attempts < max(1, config.wake_max_attempts):
                        if attempts <= 1:
                            return Classification("AUTO_PAUSED", "timeout", True, "auto_pause_suspected",
                                                  f"{consecutive_timeouts} consecutive SSH timeouts on a wake-eligible "
                                                  "node; suspected provider auto-pause — controlled wake attempt 1 "
                                                  "recorded (SSH attempt triggers provider resume), verifying within "
                                                  "the resume window")
                        return Classification("WAKE_PENDING", "timeout", True, "wake_pending",
                                              f"wake attempt {attempts} still timing out; resume pending "
                                              f"(attempts {attempts}/{config.wake_max_attempts})")
                return Classification("SLEEPING", "timeout", False, "timeout_probable_sleep",
                                      f"{consecutive_timeouts} consecutive SSH timeouts and idle-pause is possible; "
                                      "classified probable-sleeping, probing stopped (sleeping is not failure)")
            if evidence == "offline":
                return Classification("UNAVAILABLE", "timeout", True, "timeout",
                                      f"{consecutive_timeouts} consecutive SSH timeouts with guest offline "
                                      "(independent evidence) and idle-pause not possible")
            return Classification("SUSPECT", "timeout", True, "timeout",
                                  f"{consecutive_timeouts} consecutive SSH timeouts but no independent "
                                  "evidence of VM unavailability; availability unproven — not escalated")
        return Classification("SUSPECT", "timeout", True, "timeout",
                              f"ssh timeout ({consecutive_timeouts}/{config.sleep_timeout_threshold}); may be idle-paused")
    if failures >= config.sleep_timeout_threshold and evidence == "offline" and not _idle_pause_possible(node):
        return Classification("UNAVAILABLE", probe.category, True, probe.category,
                              f"{failures} consecutive ssh {probe.category} failures with guest offline "
                              "(independent evidence) and idle-pause not possible")
    if (config.wake_enabled and wake_attempts >= 1 and _wake_eligible(node)
            and _idle_pause_possible(node)
            and probe.category in WAKE_TRANSIENT_CATEGORIES
            and wake_attempts + 1 < max(1, config.wake_max_attempts)):
        attempts = wake_attempts + 1
        return Classification("RESUMING", probe.category, True, "resuming",
                              f"ssh {probe.category} during wake episode attempt {attempts}; "
                              "management path responding transiently — resume in progress, verifying")
    detail = probe.detail or f"ssh probe failed: {probe.category}"
    if failures >= config.sleep_timeout_threshold:
        detail += ("; repeated management-path failures do not by themselves prove VM "
                   "unavailable (no independent guest/provider evidence)")
    return Classification("SUSPECT", probe.category, True, probe.category, detail)


def categorize_ssh(returncode: int, stdout: str, stderr: str, timed_out: bool) -> ProbeResult:
    if returncode == 0:
        return ProbeResult("ok", (stdout or "").strip()[:200])
    text = (stderr or "").lower()
    if "administratively prohibited" in text and "stopped" in text:
        # The SSH gateway evaluated provider state and refused because the
        # machine is stopped (observed live on warm_brook after guest
        # poweroff). That refusal text is itself provider evidence — much
        # stronger than a bare management-path failure.
        detail = (stderr or stdout).strip().splitlines()[0][:300]
        return ProbeResult("provider_stopped", detail)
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


def resume_gap_seconds(prev_wall_ts: float, prev_monotonic: float,
                       wall_ts: float, monotonic: float,
                       threshold_s: float = 60.0) -> float:
    """Detect a sandbox pause/resume between loop iterations.

    Wall time jumps forward while the sandbox is paused (idle-pause/max-run),
    but the monotonic clock does not advance while frozen. A wall-clock delta
    exceeding the monotonic delta by more than the threshold means the process
    was frozen (provider pause, SIGSTOP, suspend) rather than merely sleeping.
    Returns the excess gap in seconds, or 0.0 when no resume is detected.
    """
    gap = (wall_ts - prev_wall_ts) - (monotonic - prev_monotonic)
    return float(gap) if gap > threshold_s else 0.0


def loop_resume_gap(prev_wall_ts: float, prev_monotonic: float,
                    wall_ts: float, monotonic: float,
                    drift_threshold_s: float = 60.0, stall_threshold_s: float = 90.0) -> float:
    """Combined resume detection for the monitor loop.

    Sandbox pause (whole guest frozen): wall jumps, monotonic does not ->
    drift criterion (resume_gap_seconds). Process stall (SIGSTOP/host load):
    both clocks advance but no loop iteration ran for longer than any
    legitimate cycle+sleep -> stall criterion on the wall gap alone.
    Returns the approximate frozen/stall duration (wall delta) when a resume
    is detected, else 0.0. False positives are benign: one logged catch-up
    cycle with due-times cleared.
    """
    wall_delta = wall_ts - prev_wall_ts
    if resume_gap_seconds(prev_wall_ts, prev_monotonic, wall_ts, monotonic,
                          threshold_s=drift_threshold_s) > 0:
        return float(wall_delta)
    if wall_delta > stall_threshold_s:
        return float(wall_delta)
    return 0.0


def compute_delay(interval: int, consecutive_failures: int, config: MonitorConfig,
                  rng: random.Random | None = None) -> float:
    rng = rng or random
    if consecutive_failures <= 0:
        base = float(interval)
    else:
        base = min(float(config.backoff_cap), float(interval) * (2 ** min(consecutive_failures, 10)))
    jitter = 1.0 + rng.uniform(-config.jitter, config.jitter)
    return max(1.0, base * jitter)


WAKE_EXHAUSTION_OUTCOMES = {"wake_timeout", "wake_exhausted"}
WAKE_EXHAUSTION_COOLDOWN_MULTIPLIER = 4


def schedule_delay(row: dict, config: MonitorConfig,
                   rng: random.Random | None = None) -> float:
    """Seconds until `row`'s node is next due, from its latest health row.

    Wake-episode rows retry after the resume window. A row whose wake episode
    just exhausted (`metrics.wake_outcome` in WAKE_EXHAUSTION_OUTCOMES) enters
    a cooldown of excluded_interval x4 (capped at backoff_cap) instead of the
    plain excluded interval, so a node that did not resume is not re-probed
    into a fresh wake episode every excluded cycle. Excluded/sleeping rows
    refresh at excluded_interval without failure backoff; other failing rows
    back off exponentially from ssh_interval.
    """
    rng = rng or random
    health = row.get("health_state")
    if health in WAKE_HEALTH_STATES:
        jitter = 1.0 + rng.uniform(-config.jitter, config.jitter)
        return max(5.0, float(config.resume_timeout_seconds) * jitter)
    metrics = row.get("metrics") or {}
    if isinstance(metrics, str):
        try:
            metrics = json.loads(metrics)
        except ValueError:
            metrics = {}
    if isinstance(metrics, dict) and metrics.get("wake_outcome") in WAKE_EXHAUSTION_OUTCOMES:
        base = min(float(config.backoff_cap),
                   float(config.excluded_interval) * WAKE_EXHAUSTION_COOLDOWN_MULTIPLIER)
        jitter = 1.0 + rng.uniform(-config.jitter, config.jitter)
        return max(1.0, base * jitter)
    if row.get("ssh_state") in ("skipped", "not_applicable") or health in (
            "SLEEPING", "DISABLED", "MAINTENANCE"):
        return compute_delay(config.excluded_interval, 0, config, rng)
    if int(row.get("consecutive_failures") or 0) > 0:
        return compute_delay(config.ssh_interval, int(row["consecutive_failures"]), config, rng)
    return compute_delay(config.ssh_interval, 0, config, rng)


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


def _coerce_datetime(value) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


class WakeLeaseGuard:
    """Per-node wake-attempt mutual exclusion over the existing execution lease.

    Scope is ``wake:<node_id>`` in the same lease table (no new table). Only
    the holder may make controlled wake attempts for a node, so a second
    worker (loop vs one-shot CLI vs another host) cannot repeatedly wake the
    same VM. Same-owner active leases are adopted+renewed (e.g. a one-shot
    check following the loop); another owner's active lease refuses. The
    episode TTL bounds orphans if the holder dies; release is best-effort.
    DB errors fail closed (no wake attempt without the guard).
    """

    def __init__(self, owner: str, db_url_env: str = "NEON_LEASE_DATABASE_URL",
                 lease_client=None):
        self.owner = owner
        self.db_url_env = db_url_env
        self._lease = lease_client or _exec_lease
        self._held: dict[str, tuple[str, int]] = {}

    @staticmethod
    def scope_for(node_id: str) -> str:
        return f"wake:{node_id}"

    def _call(self, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:  # noqa: BLE001 - fail closed with a structured refusal
            return {"ok": False, "reason": "database_error"}

    def acquire(self, node_id: str, ttl_seconds: int) -> bool:
        scope = self.scope_for(node_id)
        held = self._held.get(node_id)
        if held:
            job_id, generation = held
            res = self._call(self._lease.renew, scope, job_id, self.owner,
                             generation, int(ttl_seconds), db_url_env=self.db_url_env)
            if res.get("ok"):
                return True
            self._held.pop(node_id, None)  # fenced out or expired; re-evaluate below
        st = self._call(self._lease.status, scope, db_url_env=self.db_url_env)
        if st.get("ok") and st.get("found") and st.get("effective_state") == "active":
            if st.get("owner") != self.owner:
                return False
            res = self._call(self._lease.renew, scope, str(st["job_id"]), self.owner,
                             int(st["generation"]), int(ttl_seconds),
                             db_url_env=self.db_url_env)
            if res.get("ok"):
                self._held[node_id] = (str(st["job_id"]), int(st["generation"]))
                return True
            return False
        job_id = str(uuid.uuid4())
        res = self._call(self._lease.acquire, scope, job_id, self.owner, self.owner,
                         int(ttl_seconds), db_url_env=self.db_url_env)
        if res.get("ok"):
            self._held[node_id] = (job_id, int(res["generation"]))
            return True
        return False

    def release(self, node_id: str) -> bool:
        held = self._held.pop(node_id, None)
        if not held:
            return False
        job_id, generation = held
        res = self._call(self._lease.release, self.scope_for(node_id), job_id,
                         self.owner, generation, db_url_env=self.db_url_env)
        return bool(res.get("ok"))


def evaluate_node(node: dict, prober, *, provider_state: str | None, prev: dict | None,
                  config: MonitorConfig, source: str, now: datetime,
                  do_os: bool = False, do_runtime: bool = False, allow_probe: bool = True,
                  guest_evidence: str | None = None, wake_guard=None) -> dict:
    """Classify one node (probing only when allowed) into a latest-row dict.

    allow_probe=False is classify-only mode: no network traffic at all, used
    for safe soak/audit runs where waking a possibly-sleeping VM cannot be
    ruled out (wake episodes therefore only advance when probing is allowed).

    Wake episodes (suspected provider auto-pause) are tracked via the
    previous latest row's metrics (wake_attempts/wake_started_at). When a
    probe could start or continue an episode, `wake_guard` (if given) must
    first acquire the per-node wake lease; refusal returns a blocked row
    preserving previous health/counters without probing.
    """
    # In probe mode the pre-classification must keep probe_allowed=True so
    # the probe (and its evidence-capped classification) still runs; the
    # Tailscale-only branch in classify() applies to no-probe mode only.
    pre = classify(node, None, provider_state=provider_state, consecutive_timeouts=0, config=config,
                   guest_evidence=None if allow_probe else guest_evidence)
    probe: ProbeResult | None = None
    metrics: dict = {}
    if guest_evidence:
        metrics["guest_evidence"] = str(guest_evidence).strip().lower()
    runtime_state = "skipped"
    prev_timeouts = int((prev or {}).get("consecutive_timeouts") or 0)
    prev_failures = int((prev or {}).get("consecutive_failures") or 0)
    prev_metrics = (prev or {}).get("metrics") or {}
    episode_active = (prev or {}).get("health_state") in WAKE_HEALTH_STATES
    prev_attempts = int(prev_metrics.get("wake_attempts") or 0) if episode_active else 0
    prev_started = prev_metrics.get("wake_started_at") if episode_active else None
    wake_held = False
    if (wake_guard is not None and allow_probe and pre.probe_allowed and config.wake_enabled
            and _wake_eligible(node) and _idle_pause_possible(node)
            and (episode_active or prev_timeouts >= max(0, config.sleep_timeout_threshold - 1))):
        ttl = config.wake_max_attempts * config.resume_timeout_seconds + 60
        wake_held = wake_guard.acquire(node["nodeId"], ttl)
        if not wake_held:
            blocked_metrics = dict(prev_metrics)
            blocked_metrics.update({"wake_outcome": "blocked_concurrent",
                                    "wake_blocked_at": now.isoformat()})
            if guest_evidence:
                blocked_metrics["guest_evidence"] = str(guest_evidence).strip().lower()
            return {
                "node_id": node["nodeId"],
                "health_state": (prev or {}).get("health_state"),
                "provider_state": str(provider_state or "unknown").lower(),
                "ssh_state": (prev or {}).get("ssh_state") or "unknown",
                "runtime_state": (prev or {}).get("runtime_state") or "skipped",
                "lifecycle_state": str(node.get("lifecycleState") or "").upper() or None,
                "failure_category": (prev or {}).get("failure_category"),
                "failure_detail": (prev or {}).get("failure_detail"),
                "source": source,
                "consecutive_failures": prev_failures,
                "consecutive_timeouts": prev_timeouts,
                "metrics": blocked_metrics,
                "observed_at": now,
                "last_success_at": (prev or {}).get("last_success_at") if prev else None,
            }
    if pre.probe_allowed and allow_probe:
        probe = prober.probe()
    timeouts = prev_timeouts + 1 if (probe and probe.category == "timeout") else 0
    failures = prev_failures + 1 if (probe and probe.category != "ok") else 0
    cls = classify(node, probe, provider_state=provider_state, consecutive_timeouts=timeouts,
                   config=config, guest_evidence=guest_evidence, consecutive_failures=failures,
                   wake_attempts=prev_attempts)
    provider_state_out = str(provider_state or "unknown").lower()
    if probe is not None and probe.category == "provider_stopped" and cls.health == "UNAVAILABLE":
        # Record the gateway-derived provider evidence so downstream policy
        # (recovery evidence) sees provider_state=stopped with its source.
        metrics["provider_evidence"] = "ssh_gateway_refused_stopped"
        provider_state_out = "stopped"
    # --- auto-pause wake episode bookkeeping (metrics only; no new tables) ---
    if probe is not None and (episode_active or cls.health in WAKE_HEALTH_STATES):
        attempts_now = prev_attempts + 1
        started_iso = prev_started or now.isoformat()
        started_dt = _coerce_datetime(started_iso)
        duration_s = int((now - started_dt).total_seconds()) if started_dt else 0
        if cls.health in WAKE_HEALTH_STATES:
            metrics.update({"wake_state": cls.health, "wake_attempts": attempts_now,
                            "wake_started_at": started_iso,
                            "last_wake_attempt_at": now.isoformat()})
        elif episode_active:
            outcome = None
            if probe.category == "ok":
                outcome = "resumed"
            elif probe.category == "provider_stopped":
                outcome = "provider_stopped"
            elif probe.category == "auth_failed":
                outcome = "aborted_auth_failed"
            elif probe.category == "config_error":
                outcome = "aborted_config_error"
            elif cls.health == "UNAVAILABLE":
                outcome = "provider_unavailable"
            elif str(guest_evidence or "").strip().lower() == "alive":
                outcome = "aborted_guest_alive"
            elif attempts_now >= max(1, config.wake_max_attempts):
                outcome = "wake_timeout" if probe.category == "timeout" else "wake_exhausted"
            if outcome:
                metrics.update({"wake_outcome": outcome, "wake_attempts": attempts_now,
                                "wake_started_at": started_iso,
                                "last_wake_attempt_at": now.isoformat(),
                                "wake_duration_seconds": duration_s})
                if outcome == "resumed":
                    metrics["resume_duration_seconds"] = duration_s
                if wake_held and wake_guard is not None:
                    wake_guard.release(node["nodeId"])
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
        "provider_state": provider_state_out,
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
              now: datetime | None = None, do_os: bool = False, do_runtime: bool = False,
              allow_probe: bool = True, guest_evidence: dict | None = None, wake_guard=None) -> list[dict]:
    """Evaluate due nodes with bounded concurrency. Excluded nodes still
    classify (no network) so their latest rows stay meaningful."""
    now = now or datetime.now(timezone.utc)
    provider_states = provider_states or {}
    guest_evidence = guest_evidence or {}

    def work(node):
        prev = prev_map.get(node["nodeId"])
        pstate = provider_states.get((node.get("metadata") or {}).get("instabox_id")) \
            or provider_states.get((node.get("metadata") or {}).get("instabox_name")) \
            or provider_states.get(node["nodeId"])
        evidence = guest_evidence.get((node.get("metadata") or {}).get("instabox_id")) \
            or guest_evidence.get((node.get("metadata") or {}).get("instabox_name")) \
            or guest_evidence.get(node["nodeId"])
        return evaluate_node(node, prober_factory(node), provider_state=pstate, prev=prev,
                             config=config, source=source, now=now, do_os=do_os, do_runtime=do_runtime,
                             allow_probe=allow_probe, guest_evidence=evidence, wake_guard=wake_guard)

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


def fetch_tailscale_evidence(runner=subprocess.run, timeout: int = 10) -> dict:
    """Passive guest-liveness evidence from the local Tailscale daemon.

    Reads `tailscale status --json` (control-plane view; sends no traffic to
    the VMs and never wakes them). Returns {hostname: "alive"|"offline"} for
    Self + Peers. Any failure -> {} (evidence unknown, classifier stays
    conservative). Tailscale Online is a proxy with some lag — it can prove
    a guest is alive, and (combined with repeated failures) support offline
    conclusions, never the reverse certainty of provider state.
    """
    try:
        proc = runner(["tailscale", "status", "--json"], capture_output=True, text=True,
                      timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if proc.returncode != 0:
        return {}
    try:
        data = json.loads(proc.stdout or "")
    except json.JSONDecodeError:
        return {}
    peers = []
    if isinstance(data, dict):
        if isinstance(data.get("Self"), dict):
            peers.append(data["Self"])
        if isinstance(data.get("Peer"), dict):
            peers.extend(p for p in data["Peer"].values() if isinstance(p, dict))
    out: dict = {}
    for p in peers:
        host = str(p.get("HostName") or "").strip()
        if not host:
            continue
        out[host] = "alive" if p.get("Online") else "offline"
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


def acquire_single_instance_lock(path: Path | None = None):
    """Exclusive non-blocking flock; returns the open fd (keep it alive).

    Prevents two monitor loops accidentally running on the same controller.
    Raises MonitorError when another process already holds the lock.
    """
    lock_path = Path(path) if path else ROOT / "state" / "monitor.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise MonitorError(
            f"another monitor process appears to be running (lock: {lock_path}); refusing to start a second loop")
    return fd


def release_single_instance_lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def install_sigterm_handler() -> None:
    """Turn SIGTERM (systemd/supervisor stop) into KeyboardInterrupt so the
    loop exits through its normal finally/close path."""
    def _handler(signum, frame):  # noqa: ARG001
        raise KeyboardInterrupt("SIGTERM received")
    signal.signal(signal.SIGTERM, _handler)
