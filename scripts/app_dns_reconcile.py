#!/usr/bin/env python3
"""Opt-in leader DNS reconciliation for application domains.

This reconciles only app domain CNAMEs towards the existing Cloudflare Tunnel
target. It never changes Tunnel credentials, routes, or existing DNS records
outside app domains, and it is a no-op unless explicit opt-in is present.

Required opt-in when applying:
  APP_DNS_CLOUDFLARE_ENABLED=1 and --apply
Required credentials when applying:
  CLOUDFLARE_API_TOKEN, CLOUDFLARE_ZONE_ID
Default target:
  APP_DNS_TARGET or CLOUDFLARE_TUNNEL_HOSTNAME
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import app_platform as platform  # noqa: E402
import infra_registry as registry  # noqa: E402
import leadership as leadership_mod  # noqa: E402

CF_API = "https://api.cloudflare.com/client/v4"


def load_envs() -> None:
    for name in ("cloudflare-tunnel.env", "neon-registry.env", "neon-lease.env"):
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


class CloudflareClient:
    def __init__(self, token: str, timeout: float = 15.0):
        self.token = token
        self.timeout = timeout

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        url = CF_API + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as response:
                value = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise RuntimeError(f"cloudflare {method} {path} failed: {exc.code} {detail}") from exc
        if not value.get("success"):
            errors = value.get("errors") or []
            raise RuntimeError("cloudflare api error: " + json.dumps(errors)[:500])
        return value

    def list_records(self, zone_id: str, hostname: str) -> list[dict]:
        query = urllib.parse.urlencode({"name": hostname, "type": "CNAME", "per_page": 100})
        result = self._request("GET", f"/zones/{zone_id}/dns_records?{query}")
        return list(result.get("result") or [])

    def create_record(self, zone_id: str, hostname: str, target: str) -> dict:
        result = self._request("POST", f"/zones/{zone_id}/dns_records", {
            "type": "CNAME", "name": hostname, "content": target, "ttl": 1, "proxied": True,
        })
        return result["result"]

    def update_record(self, zone_id: str, record_id: str, hostname: str, target: str) -> dict:
        result = self._request("PUT", f"/zones/{zone_id}/dns_records/{record_id}", {
            "type": "CNAME", "name": hostname, "content": target, "ttl": 1, "proxied": True,
        })
        return result["result"]


def enable_requested(apply: bool) -> bool:
    return bool(os.environ.get("APP_DNS_CLOUDFLARE_ENABLED") in ("1", "true", "TRUE", "yes", "YES") and apply)


def desired_records(domains: list[dict], target: str, zone_id: str) -> list[dict]:
    desired = []
    for domain in domains:
        hostname = str(domain.get("hostname") or "").strip().lower().rstrip(".")
        if not hostname:
            continue
        host_zone = ".".join(hostname.split(".")[-2:])
        config = domain.get("config") or {}
        if isinstance(config, str):
            try:
                config = json.loads(config)
            except Exception:
                config = {}
        desired.append({
            "hostname": hostname,
            "target": target.rstrip("."),
            "zone_id": str(config.get("cloudflareZoneId") or zone_id or host_zone),
            "domain_id": str(domain.get("domain_id") or ""),
            "record_id": str(domain.get("dns_record_id") or "") or None,
            "status": str(domain.get("status") or "PENDING"),
        })
    return desired


def reconcile_record(client: CloudflareClient, record: dict, apply: bool) -> dict:
    existing = client.list_records(record["zone_id"], record["hostname"])
    match = next((r for r in existing if str(r.get("name", "")).lower().rstrip(".") == record["hostname"]), None)
    action = "noop"
    result = None
    if match is None:
        action = "create"
        if apply:
            result = client.create_record(record["zone_id"], record["hostname"], record["target"])
    elif str(match.get("content", "")).lower().rstrip(".") != record["target"].lower().rstrip("."):
        action = "update"
        if apply:
            result = client.update_record(record["zone_id"], str(match["id"]), record["hostname"], record["target"])
    return {"hostname": record["hostname"], "action": action, "recordId": (result or {}).get("id", record.get("record_id")) if apply else (match or {}).get("id")}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--apply", action="store_true", help="mutate Cloudflare DNS; requires APP_DNS_CLOUDFLARE_ENABLED=1")
    parser.add_argument("--control-db-url-env", default=leadership_mod.DEFAULT_DB_URL_ENV)
    args = parser.parse_args(argv)

    load_envs()
    hostname = os.uname().nodename
    status = leadership_mod.leadership_status(db_url_env=args.control_db_url_env)
    holder = status.get("holder") if status.get("leader_active") else None
    if holder != hostname:
        print(json.dumps({"ok": False, "skipped": True, "reason": "not_leader", "holder": holder}))
        return 0

    target = os.environ.get("APP_DNS_TARGET") or os.environ.get("CLOUDFLARE_TUNNEL_HOSTNAME", "")
    zone_id = os.environ.get("CLOUDFLARE_ZONE_ID", "")
    token = os.environ.get("CLOUDFLARE_API_TOKEN", "")
    apply = enable_requested(args.apply)

    with registry.connect() as reg_conn, registry.connect(db_url_env=args.control_db_url_env) as control_conn:
        domains = platform.PlatformStore(reg_conn, control_conn).list_domains()
    desired = desired_records(domains, target, zone_id)

    if not target or not zone_id or not token:
        print(json.dumps({"ok": False, "reason": "dns_config_missing", "hasTarget": bool(target), "hasZone": bool(zone_id), "hasToken": bool(token), "desired": desired}))
        return 2
    if args.apply and not apply:
        print(json.dumps({"ok": False, "reason": "dns_apply_not_enabled", "desired": desired}))
        return 2

    client = CloudflareClient(token)
    changes = []
    with registry.connect() as reg_conn, registry.connect(db_url_env=args.control_db_url_env) as control_conn:
        store = platform.PlatformStore(reg_conn, control_conn)
        for record in desired:
            try:
                change = reconcile_record(client, record, apply)
                if apply:
                    store.update_domain_dns(
                        record["domain_id"],
                        status="ACTIVE",
                        dns_record_id=change.get("recordId"),
                        last_error=None,
                    )
                changes.append(change)
            except Exception as exc:
                if apply and record.get("domain_id"):
                    store.update_domain_dns(record["domain_id"], status="ERROR", last_error=str(exc)[:500])
                changes.append({"hostname": record["hostname"], "action": "error", "error": str(exc)[:500]})
    print(json.dumps({"ok": True, "applied": apply, "target": target, "changes": changes}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
