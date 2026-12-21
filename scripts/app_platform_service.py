#!/usr/bin/env python3
"""Leader-only service that runs the application platform bridge loops.

It reuses the existing controller lease for fencing and invokes:
  1. deployment request -> controller operation bridge
  2. ingress desired routes -> local Caddy config reconciliation
  3. optional opt-in Cloudflare DNS reconciliation (dry-run unless explicitly enabled)

This service never runs a second leader election and never deploys directly.
"""
from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import leadership as leadership_mod  # noqa: E402

TRUTHY = {"1", "true", "TRUE", "yes", "YES"}


def load_envs() -> None:
    for name in ("neon-registry.env", "neon-monitoring.env", "neon-lease.env", "cloudflare-tunnel.env"):
        path = ROOT / "secrets" / name
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip().removeprefix("export ").strip()
            os.environ.setdefault(key, value.strip().strip('"').strip("'"))


def should_run(status: dict, hostname: str) -> bool:
    return bool(status.get("leader_active") and status.get("holder") == hostname and int(status.get("generation") or 0) > 0)


def build_commands(*, root: Path, control_db_url_env: str, output: str, caddy_admin: str,
                   ingress_dry_run: bool, dns_enabled: bool, dns_apply: bool,
                   build_enabled: bool = False, registry_db_url_env: str = "NEON_REGISTRY_DATABASE_URL") -> list[list[str]]:
    scripts = root / "scripts"
    commands = [
        [sys.executable, str(scripts / "app_deployment_processor.py"), "--once", "--control-db-url-env", control_db_url_env],
        [sys.executable, str(scripts / "app_ingress_reconcile.py"), "--once", "--control-db-url-env", control_db_url_env,
         "--output", output, "--caddy-admin", caddy_admin],
    ]
    if ingress_dry_run:
        commands[1].append("--dry-run")
    if dns_enabled:
        command = [sys.executable, str(scripts / "app_dns_reconcile.py"), "--once", "--control-db-url-env", control_db_url_env]
        if dns_apply:
            command.append("--apply")
        commands.append(command)
    if build_enabled:
        commands.append([sys.executable, str(scripts / "app_build_worker.py"), "--once", "--control-db-url-env", control_db_url_env,
                         "--registry-db-url-env", registry_db_url_env])
    return commands


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--poll-seconds", type=int, default=15)
    parser.add_argument("--ingress-dry-run", action="store_true")
    parser.add_argument("--output", default=str(ROOT / "state" / "caddy-apps.json"))
    parser.add_argument("--caddy-admin", default=os.environ.get("CADDY_ADMIN_URL", "http://127.0.0.1:2019"))
    parser.add_argument("--control-db-url-env", default=leadership_mod.DEFAULT_DB_URL_ENV)
    parser.add_argument("--registry-db-url-env", default="NEON_REGISTRY_DATABASE_URL")
    args = parser.parse_args(argv)

    load_envs()
    hostname = os.uname().nodename
    dns_enabled = os.environ.get("APP_DNS_CLOUDFLARE_ENABLED", "") in TRUTHY
    dns_apply = dns_enabled and os.environ.get("APP_DNS_CLOUDFLARE_APPLY", "") in TRUTHY
    build_enabled = os.environ.get("APP_BUILD_ENABLED", "") in TRUTHY
    stop = False

    def _handle(signal_number, frame):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)

    print(f"app-platform-service: start host={hostname} poll={args.poll_seconds}s dns={'enabled' if dns_enabled else 'disabled'} build={'enabled' if build_enabled else 'disabled'}", flush=True)
    while not stop:
        status = leadership_mod.leadership_status(db_url_env=args.control_db_url_env)
        if should_run(status, hostname):
            commands = build_commands(
                root=ROOT, control_db_url_env=args.control_db_url_env, output=args.output,
                caddy_admin=args.caddy_admin, ingress_dry_run=args.ingress_dry_run,
                dns_enabled=dns_enabled, dns_apply=dns_apply,
                build_enabled=build_enabled, registry_db_url_env=args.registry_db_url_env,
            )
            for command in commands:
                try:
                    result = subprocess.run(command, cwd=str(ROOT), check=False)
                    if result.returncode != 0:
                        print(f"app-platform-service: {Path(command[1]).name} exit={result.returncode}", file=sys.stderr, flush=True)
                except Exception as exc:
                    print(f"app-platform-service: {Path(command[1]).name} error={exc}", file=sys.stderr, flush=True)
        time.sleep(max(1, args.poll_seconds))
    print("app-platform-service: stop", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
