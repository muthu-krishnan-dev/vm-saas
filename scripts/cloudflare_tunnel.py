#!/usr/bin/env python3
"""Cloudflare Tunnel manager — starts a tunnel to the local dashboard
when this host holds controller leadership, stops it on loss.

Designed to run alongside dashboard_service.py (or be integrated into it).
Uses `cloudflared` binary; expects a tunnel token or credentials file
configured for the target domain (platform.qzz.io).

One instance per host. Stop: SIGTERM/SIGINT.
"""
from __future__ import annotations

import argparse
import fcntl
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import leadership as leadership_mod  # noqa: E402


def should_run(holder: str | None, hostname: str) -> bool:
    return bool(holder) and holder == hostname


def load_envs() -> None:
    for name in ("neon-registry.env", "neon-monitoring.env", "neon-lease.env",
                 "cloudflare-tunnel.env"):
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


def acquire_lock(name: str) -> int:
    lock_path = ROOT / "state" / f"{name}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise SystemExit(f"another {name} appears to be running (lock: {lock_path})")
    return fd


def _sigterm_handler(signum, frame):  # noqa: ARG001
    raise KeyboardInterrupt("SIGTERM received")


def _stop_child(child: subprocess.Popen | None, name: str) -> None:
    if child is None or child.poll() is not None:
        return
    print(f"{name}: stopping tunnel pid={child.pid}", flush=True)
    child.terminate()
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=10)


def tunnel_argv(config) -> list[str]:
    """Build cloudflared command. Supports token or credentials file."""
    if config.token:
        return ["cloudflared", "tunnel", "--no-autoupdate", "run", "--token", config.token]
    if config.credentials_file:
        return ["cloudflared", "tunnel", "--no-autoupdate",
                "--credentials-file", config.credentials_file, "run", config.tunnel_id]
    raise ValueError("Either --token or --credentials-file + --tunnel-id required")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--token", help="Cloudflare tunnel token (preferred)")
    parser.add_argument("--credentials-file", help="Path to tunnel credentials JSON")
    parser.add_argument("--tunnel-id", help="Tunnel UUID (required with credentials-file)")
    parser.add_argument("--poll-seconds", type=int, default=30,
                        help="Leadership poll interval seconds")
    parser.add_argument("--control-db-url-env", default=leadership_mod.DEFAULT_DB_URL_ENV)
    args = parser.parse_args(argv)

    if not args.token:
        args.token = os.environ.get("CLOUDFLARE_TUNNEL_TOKEN", "")
    if not args.token and not (args.credentials_file and args.tunnel_id):
        parser.error("Provide --token OR --credentials-file with --tunnel-id")

    signal.signal(signal.SIGTERM, _sigterm_handler)
    load_envs()
    lock_fd = acquire_lock("cloudflare-tunnel")
    hostname = os.uname().nodename
    print(f"cloudflare-tunnel: start host={hostname} poll={args.poll_seconds}s", flush=True)

    child: subprocess.Popen | None = None
    try:
        while True:
            status = leadership_mod.leadership_status(db_url_env=args.control_db_url_env)
            holder = status.get("holder") if status.get("leader_active") else None
            if should_run(holder, hostname):
                if child is None or child.poll() is not None:
                    child = subprocess.Popen(tunnel_argv(args), cwd=str(ROOT))
                    print(f"cloudflare-tunnel: leader is this host; tunnel started pid={child.pid}",
                          flush=True)
            else:
                _stop_child(child, "cloudflare-tunnel")
                child = None
            time.sleep(args.poll_seconds)
    except KeyboardInterrupt:
        print("cloudflare-tunnel: shutdown requested; stopping tunnel, exiting cleanly",
              flush=True)
        _stop_child(child, "cloudflare-tunnel")
        return 0
    finally:
        _stop_child(child, "cloudflare-tunnel exit")
        os.close(lock_fd)


if __name__ == "__main__":
    raise SystemExit(main())
