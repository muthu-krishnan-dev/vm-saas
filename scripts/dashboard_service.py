#!/usr/bin/env python3
"""Dashboard service wrapper — runs the dashboard server only while this
host holds controller leadership (primary-only model).

Mirrors activity_keeper pattern: polls leadership lease, starts the
dashboard server subprocess when leader, stops it cleanly on loss.
Loads Neon envs from local secrets; uses existing leadership module.

One instance per host next to monitor loop + rotation driver + activity keeper.
Stop: SIGTERM/SIGINT (stops the dashboard child first, then exits cleanly).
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

import leadership as leadership_mod  # noqa: E402


def should_run(holder: str | None, hostname: str) -> bool:
    """Pure decision: dashboard runs only on the current leader host."""
    return bool(holder) and holder == hostname


def load_envs() -> None:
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


def acquire_service_lock() -> int:
    lock_path = ROOT / "state" / "dashboard-service.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise SystemExit(f"another dashboard service appears to be running (lock: {lock_path})")
    return fd


def _sigterm_handler(signum, frame):  # noqa: ARG001
    raise KeyboardInterrupt("SIGTERM received")


def _stop_child(child: subprocess.Popen | None, why: str) -> None:
    if child is None or child.poll() is not None:
        return
    print(f"dashboard-service: stopping dashboard pid={child.pid} ({why})", flush=True)
    child.terminate()
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=10)


def dashboard_argv(args: argparse.Namespace, root: Path = ROOT) -> list[str]:
    rust_bin = root / "dashboard-rs" / "target" / "release" / "fleet-dashboard"
    if rust_bin.exists() and os.access(rust_bin, os.X_OK):
        argv = [str(rust_bin), "--host", args.host, "--port", str(args.port), "--static-dir", args.static_dir]
    else:
        argv = [sys.executable, str(root / "scripts" / "dashboard_server.py"),
                "--host", args.host, "--port", str(args.port), "--static-dir", args.static_dir]
    if args.allow_no_auth:
        argv.append("--allow-no-auth")
    return argv


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1", help="Dashboard bind host (loopback only)")
    parser.add_argument("--port", type=int, default=8099, help="Dashboard port")
    default_static = ROOT / "dashboard-next" / "out"
    if not (default_static / "index.html").exists():
        for cand in [ROOT / "dashboard" / "next-dist", ROOT / "dashboard" / "dist"]:
            if (cand / "index.html").exists():
                default_static = cand
                break
    parser.add_argument("--static-dir", default=str(default_static), help="Static frontend dir")
    parser.add_argument("--allow-no-auth", action="store_true",
                        help="Loopback preview without any dashboard auth (not for shared hosts)")
    parser.add_argument("--poll-seconds", type=int, default=30,
                        help="Leadership poll interval seconds")
    parser.add_argument("--control-db-url-env", default=leadership_mod.DEFAULT_DB_URL_ENV)
    args = parser.parse_args(argv)

    signal.signal(signal.SIGTERM, _sigterm_handler)
    load_envs()
    lock_fd = acquire_service_lock()
    hostname = socket.gethostname()
    print(f"dashboard-service: start host={hostname} bind={args.host}:{args.port} poll={args.poll_seconds}s",
          flush=True)

    child: subprocess.Popen | None = None
    try:
        while True:
            status = leadership_mod.leadership_status(db_url_env=args.control_db_url_env)
            holder = status.get("holder") if status.get("leader_active") else None
            if should_run(holder, hostname):
                if child is None or child.poll() is not None:
                    argv = dashboard_argv(args)
                    env = os.environ.copy()
                    env.setdefault("DASHBOARD_TOKEN", os.environ.get("DASHBOARD_TOKEN", ""))
                    env.setdefault("DASHBOARD_USER", os.environ.get("DASHBOARD_USER", "admin"))
                    env.setdefault("DASHBOARD_PASS_HASH", os.environ.get("DASHBOARD_PASS_HASH", ""))
                    child = subprocess.Popen(argv, cwd=str(ROOT), env=env)
                    print(f"dashboard-service: leader is this host; dashboard started pid={child.pid} argv={argv[0]}",
                          flush=True)
            else:
                _stop_child(child, "not leader")
                child = None
            time.sleep(args.poll_seconds)
    except KeyboardInterrupt:
        print("dashboard-service: shutdown requested; stopping dashboard, exiting cleanly",
              flush=True)
        _stop_child(child, "service stopping")
        return 0
    finally:
        _stop_child(child, "service exit")
        os.close(lock_fd)


if __name__ == "__main__":
    raise SystemExit(main())
