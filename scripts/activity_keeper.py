#!/usr/bin/env python3
"""Activity keeper for the continuous primary-only rotation service.

The current leader (primary) must not idle-pause mid-shift: its guest
keeps its lease heartbeat + DB writes every monitor-loop iteration, and
this keeper additionally runs the repo's bounded activity agent
(duty-cycled CPU + held memory, stdlib-only, hard caps 25% / 512 MiB /
180 min) **only while this host holds controller leadership**. When
leadership is lost (rotation or failover), the agent is stopped within
one poll so ex-leaders/standbys generate no activity — critically,
standbys on paused guests stay paused and burn no session time.

Load defaults (10% of one core, 256 MiB, 170 min) are deliberately far
above the Phase B trial load (2% / 64 MiB) that did *not* prevent
auto-pause on warm_brook. Overnight 2026-12-13/14 evidence showed even
this load plus constant outbound DB polling did **not** prevent guest
idle-pause: every guest froze ~17:07Z despite a running keeper/agent,
and the only proven wake/reset signal is an inbound SSH connection
(the prior SSH-probing model kept guests awake; rotation wake-probes
resume them). The keeper therefore also SSHes **its own guest**
(hairpin via ssh.instabox.sh) every ``--keepalive-seconds`` (default
300 s) while this host is leader — never as a standby, so paused
standbys are never woken by this. If a primary ever does pause
mid-shift the lease expires (300 s) and the always-awake Runner A
standby takes over and rotates onward.

One instance per host next to the monitor loop + rotation driver.
Stop: SIGTERM/SIGINT (stops the agent child first, then exits cleanly).
"""
from __future__ import annotations

import argparse
import fcntl
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import activity_agent  # noqa: E402
import fleet_monitor as monitor  # noqa: E402
import leadership as leadership_mod  # noqa: E402


def should_run(holder: str | None, hostname: str) -> bool:
    """Pure decision: activity runs only on the current leader host."""
    return bool(holder) and holder == hostname


def agent_argv(config: activity_agent.ActivityConfig,
               root: Path = ROOT) -> list[str]:
    return [sys.executable, str(root / "scripts" / "activity_agent.py"), "run",
            "--duration-minutes", str(config.duration_minutes),
            "--cpu-percent", str(config.cpu_percent),
            "--memory-mb", str(config.memory_mb)]


def resolve_self_connection(nodes: list[dict], hostname: str) -> dict | None:
    """Pure: registry connection for the node whose instabox_name is this
    host, or None when this host has no usable outbound SSH identity
    (e.g. Runner A, whose registry connection is local/localhost)."""
    for node in nodes:
        if (node.get("metadata") or {}).get("instabox_name") != hostname:
            continue
        conn = node.get("connection") or {}
        if conn.get("ansibleConnection") not in (None, "ssh"):
            return None
        user = conn.get("ansibleUser")
        host = conn.get("ansibleHost")
        if not user or not host or host == "localhost":
            return None
        try:
            port = int(conn.get("ansiblePort") or 22)
        except (TypeError, ValueError):
            return None
        return {"user": user, "host": host, "port": port,
                "privateKeyRef": conn.get("privateKeyRef"),
                "knownHostsRef": conn.get("knownHostsRef")}
    return None


def keepalive_argv(conn: dict, root: Path = ROOT) -> list[str]:
    """SSH hairpin to this guest itself; remote ``true`` resets the
    guest idle timer without touching any other node."""
    key = Path(conn.get("privateKeyRef") or "secrets/ssh/automation_ed25519")
    if not key.is_absolute():
        key = root / key
    known = Path(conn.get("knownHostsRef") or "secrets/ssh/known_hosts")
    if not known.is_absolute():
        known = root / known
    return ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={known}", "-o", "ConnectTimeout=20",
            "-i", str(key), "-p", str(conn.get("port") or 22),
            f"{conn['user']}@{conn['host']}", "true"]


def keepalive_due(last_monotonic: float | None, now_monotonic: float,
                  interval_seconds: int) -> bool:
    """Pure: keepalive is due only when enabled (interval > 0) and the
    interval has elapsed since the last attempt (None = never attempted,
    so the first leader poll fires immediately)."""
    if interval_seconds <= 0:
        return False
    if last_monotonic is None:
        return True
    return (now_monotonic - last_monotonic) >= interval_seconds


def load_envs() -> None:
    for name in ("neon-registry.env", "neon-monitoring.env", "neon-lease.env"):
        monitor.load_env_file(ROOT / "secrets" / name)


def acquire_keeper_lock() -> int:
    lock_path = ROOT / "state" / "activity-keeper.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise SystemExit(f"another activity keeper appears to be running (lock: {lock_path})")
    return fd


def _sigterm_handler(signum, frame):  # noqa: ARG001
    raise KeyboardInterrupt("SIGTERM received")


def _stop_child(child: subprocess.Popen | None, why: str) -> None:
    if child is None or child.poll() is not None:
        return
    print(f"activity-keeper: stopping agent pid={child.pid} ({why})", flush=True)
    child.terminate()
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=10)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cpu-percent", type=float, default=10.0,
                        help="Activity CPU percent of one core (cap 25)")
    parser.add_argument("--memory-mb", type=int, default=256,
                        help="Activity held memory MiB (cap 512)")
    parser.add_argument("--duration-minutes", type=float, default=170.0,
                        help="Activity run length per start, minutes (cap 180; "
                             "restarted while still leader)")
    parser.add_argument("--poll-seconds", type=int, default=30,
                        help="Leadership poll interval seconds (secondary guests stay near-idle)")
    parser.add_argument("--keepalive-seconds", type=int, default=300,
                        help="Leader-only self-SSH keepalive interval seconds "
                             "(0 disables; standbys never self-SSH)")
    parser.add_argument("--keepalive-timeout", type=int, default=40,
                        help="Self-SSH keepalive subprocess timeout seconds")
    parser.add_argument("--control-db-url-env", default=leadership_mod.DEFAULT_DB_URL_ENV)
    args = parser.parse_args(argv)
    config = activity_agent.ActivityConfig(
        cpu_percent=args.cpu_percent, memory_mb=args.memory_mb,
        duration_minutes=args.duration_minutes).validate()

    signal.signal(signal.SIGTERM, _sigterm_handler)
    load_envs()
    lock_fd = acquire_keeper_lock()
    hostname = socket.gethostname()
    print(f"activity-keeper: start host={hostname} cpu={config.cpu_percent}% "
          f"mem={config.memory_mb}MiB dur={config.duration_minutes}min poll={args.poll_seconds}s",
          flush=True)
    keepalive: list[str] | None = None
    if args.keepalive_seconds > 0:
        try:
            import infra_registry  # noqa: PLC0415  (after load_envs: schema env)
            schema = os.environ.get("INFRA_REGISTRY_SCHEMA", "infra_registry")
            with infra_registry.connect() as rconn:
                nodes = infra_registry.list_nodes(rconn, schema,
                                                  include_deleted=False)
            self_conn = resolve_self_connection(nodes, hostname)
            if self_conn is not None:
                keepalive = keepalive_argv(self_conn)
                print(f"activity-keeper: self-SSH keepalive enabled "
                      f"every {args.keepalive_seconds}s -> "
                      f"{self_conn['user']}@{self_conn['host']}:{self_conn['port']}",
                      flush=True)
            else:
                print("activity-keeper: no registry self-SSH connection; "
                      "keepalive disabled on this host", flush=True)
        except Exception as exc:  # noqa: BLE001 - keeper must still run agent half
            print(f"activity-keeper: WARNING self-SSH resolution failed ({exc}); "
                  "keepalive disabled", flush=True)
    child: subprocess.Popen | None = None
    last_keepalive: float | None = None
    try:
        while True:
            status = leadership_mod.leadership_status(db_url_env=args.control_db_url_env)
            holder = status.get("holder") if status.get("leader_active") else None
            if should_run(holder, hostname):
                if child is None or child.poll() is not None:
                    child = subprocess.Popen(agent_argv(config), cwd=str(ROOT))
                    print(f"activity-keeper: leader is this host; agent started pid={child.pid}",
                          flush=True)
                if keepalive is not None and keepalive_due(
                        last_keepalive, time.monotonic(), args.keepalive_seconds):
                    last_keepalive = time.monotonic()
                    try:
                        done = subprocess.run(
                            keepalive, timeout=args.keepalive_timeout,
                            capture_output=True, text=True, cwd=str(ROOT))
                        print(f"activity-keeper: self-SSH keepalive rc={done.returncode}",
                              flush=True)
                    except subprocess.TimeoutExpired:
                        print("activity-keeper: WARNING self-SSH keepalive timed out",
                              flush=True)
                    except Exception as exc:  # noqa: BLE001
                        print(f"activity-keeper: WARNING self-SSH keepalive failed ({exc})",
                              flush=True)
            else:
                _stop_child(child, "not leader")
                child = None
            time.sleep(args.poll_seconds)
    except KeyboardInterrupt:
        print("activity-keeper: shutdown requested; stopping agent, exiting cleanly",
              flush=True)
        _stop_child(child, "keeper stopping")
        return 0
    finally:
        _stop_child(child, "keeper exit")
        os.close(lock_fd)


if __name__ == "__main__":
    raise SystemExit(main())
