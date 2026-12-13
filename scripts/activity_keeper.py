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
auto-pause on warm_brook; idle-pause prevention is still empirical (the
loop's constant outbound DB/network traffic is the other half), and if
a primary ever does pause mid-shift the lease expires (300 s) and the
always-awake Runner A standby takes over and rotates onward.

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
    child: subprocess.Popen | None = None
    try:
        while True:
            status = leadership_mod.leadership_status(db_url_env=args.control_db_url_env)
            holder = status.get("holder") if status.get("leader_active") else None
            if should_run(holder, hostname):
                if child is None or child.poll() is not None:
                    child = subprocess.Popen(agent_argv(config), cwd=str(ROOT))
                    print(f"activity-keeper: leader is this host; agent started pid={child.pid}",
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
