#!/usr/bin/env python3
"""Continuous rotation driver (24/7 service companion to the monitor loop).

Polls the persisted rotation state + controller lease. When the persisted
handover deadline has passed **and this host currently holds controller
leadership**, executes exactly one rotation step through the existing CLI
(`infra.py rotation run --execute`), which performs candidate selection,
the single bounded wake under NEXT_CANDIDATE, and the fenced lease
handover. On every other host / at every other time it only reads DB
state — it never acquires leadership itself and never monitors.

Run one instance per eligible host (Runner A and each standby candidate)
next to that host's `monitor run --leadership --leadership-wait` loop.
The instance on whichever host currently leads is the one that rotates;
after a handover the new leader's driver takes over those duties and the
old leader's driver goes back to polling. Stop: SIGTERM/SIGINT (clean
exit; a rotation step already executing in the child CLI is allowed to
finish — stop the monitor loop first if you need it to abort sooner).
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
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import fleet_monitor as monitor  # noqa: E402
import infra_registry as registry  # noqa: E402
import leadership as leadership_mod  # noqa: E402
import rotation as rotation_mod  # noqa: E402


def _aware(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def rotation_due(state: dict | None, now: datetime) -> bool:
    if not state or state.get("state") != "ACTIVE":
        return False
    next_at = _aware(state.get("next_handover_at"))
    return next_at is not None and now >= next_at


def should_rotate(state: dict | None, holder: str | None, hostname: str,
                  now: datetime) -> bool:
    """Pure decision: only the current leader's driver rotates, only when due."""
    return bool(holder) and holder == hostname and rotation_due(state, now)


def load_envs() -> None:
    for name in ("neon-registry.env", "neon-monitoring.env", "neon-lease.env"):
        monitor.load_env_file(ROOT / "secrets" / name)


def acquire_driver_lock() -> int:
    lock_path = ROOT / "state" / "rotation-driver.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise SystemExit(f"another rotation driver appears to be running (lock: {lock_path})")
    return fd


def _sigterm_handler(signum, frame):  # noqa: ARG001
    raise KeyboardInterrupt("SIGTERM received")


def run_execute(args, state: dict) -> None:
    cmd = [sys.executable, str(ROOT / "scripts" / "infra.py"),
           "rotation", "run", "--execute",
           "--wake-policy", args.wake_policy,
           "--transfer-timeout-seconds", str(args.transfer_timeout_seconds),
           "--current-node", str(state.get("current_controller") or "")]
    print(f"rotation-driver: due and leader is this host; executing: {' '.join(cmd[2:])}",
          flush=True)
    try:
        proc = subprocess.run(cmd, env=os.environ.copy(), timeout=args.execute_timeout,
                              capture_output=True, text=True)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"rotation-driver: execute failed to run ({exc}); will retry next poll",
              flush=True)
        return
    tail = (proc.stdout or "").strip().splitlines()[-3:]
    for line in tail:
        print(f"rotation-driver:   {line}", flush=True)
    if proc.returncode != 0:
        print(f"rotation-driver: execute rc={proc.returncode}; will re-check state next poll",
              flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--poll-seconds", type=int, default=60,
                        help="State poll interval seconds (secondary guests stay near-idle)")
    parser.add_argument("--control-schema", default=rotation_mod.DEFAULT_SCHEMA)
    parser.add_argument("--control-db-url-env", default=rotation_mod.CONTROL_DB_URL_ENV)
    parser.add_argument("--wake-policy", choices=["NONE", "NEXT_CANDIDATE", "MANUAL"],
                        default="NEXT_CANDIDATE")
    parser.add_argument("--transfer-timeout-seconds", type=int, default=300,
                        help="Rotation takeover wait; must exceed standby poll cadence")
    parser.add_argument("--execute-timeout", type=int, default=600)
    args = parser.parse_args(argv)
    if args.poll_seconds < 1:
        parser.error("--poll-seconds must be >= 1")

    signal.signal(signal.SIGTERM, _sigterm_handler)
    load_envs()
    lock_fd = acquire_driver_lock()
    hostname = socket.gethostname()
    store = rotation_mod.RotationStore(
        registry.connect(args.control_db_url_env), args.control_schema)
    print(f"rotation-driver: start host={hostname} poll={args.poll_seconds}s "
          f"wake_policy={args.wake_policy}", flush=True)
    last_key = None
    try:
        while True:
            try:
                status = leadership_mod.leadership_status(db_url_env=args.control_db_url_env)
                state = store.load_state()
            except Exception as exc:  # noqa: BLE001 - reconnect and keep polling
                print(f"rotation-driver: WARNING state read failed ({type(exc).__name__}); "
                      "reconnecting", flush=True)
                try:
                    store.conn.close()
                except Exception:  # noqa: BLE001
                    pass
                store.conn = registry.connect(args.control_db_url_env)
                time.sleep(args.poll_seconds)
                continue
            holder = status.get("holder") if status.get("leader_active") else None
            now = datetime.now(timezone.utc)
            due = rotation_due(state, now)
            key = (holder, due, (state or {}).get("next_handover_at"),
                   (state or {}).get("current_controller"))
            if key != last_key:
                print(f"rotation-driver: leader={holder or 'none'} "
                      f"current={(state or {}).get('current_controller')} "
                      f"due={due} next_handover_at={(state or {}).get('next_handover_at')}",
                      flush=True)
                last_key = key
            if should_rotate(state, holder, hostname, now):
                run_execute(args, state)
                last_key = None  # force a fresh state line next poll
            time.sleep(args.poll_seconds)
    except KeyboardInterrupt:
        print("rotation-driver: shutdown requested; exiting cleanly", flush=True)
        return 0
    finally:
        try:
            store.conn.close()
        except Exception:  # noqa: BLE001
            pass
        os.close(lock_fd)


if __name__ == "__main__":
    raise SystemExit(main())
