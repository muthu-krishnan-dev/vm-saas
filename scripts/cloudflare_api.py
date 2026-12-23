#!/usr/bin/env python3
"""Cloudflare API helper for the app platform.

Used by dashboard backend (via subprocess) and leader reconciler.
Never prints secrets. Token is passed via stdin JSON or env.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

CF_API = "https://api.cloudflare.com/client/v4"


def load_envs() -> None:
    for name in ("cloudflare-tunnel.env", "neon-registry.env", "neon-lease.env", "dashboard.env"):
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


class CFError(RuntimeError):
    pass


class CloudflareClient:
    def __init__(self, token: str, timeout: float = 20.0):
        self.token = token.strip()
        self.timeout = timeout

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        url = CF_API + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as response:
                raw = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            # Do not echo token; detail from CF is safe.
            raise CFError(f"Cloudflare API {method} {path} failed: HTTP {exc.code}: {detail}") from exc
        except Exception as exc:
            raise CFError(f"Cloudflare API request failed: {exc}") from exc
        try:
            value = json.loads(raw)
        except Exception as exc:
            raise CFError("Cloudflare API returned invalid JSON") from exc
        if not value.get("success"):
            errors = value.get("errors") or []
            msg = "; ".join(str(e.get("message") or e) for e in errors[:3]) or "unknown error"
            raise CFError(f"Cloudflare API error: {msg}")
        return value

    def verify_token(self) -> dict:
        return self._request("GET", "/user/tokens/verify").get("result") or {}

    def list_zones(self, name: str | None = None) -> list[dict]:
        zones: list[dict] = []
        page = 1
        while True:
            params = {"per_page": 50, "page": page}
            if name:
                params["name"] = name
            result = self._request("GET", "/zones?" + urllib.parse.urlencode(params))
            for z in result.get("result") or []:
                zones.append({
                    "id": str(z.get("id") or ""),
                    "name": str(z.get("name") or ""),
                    "status": str(z.get("status") or ""),
                })
            info = result.get("result_info") or {}
            total_pages = int(info.get("total_pages") or page)
            if page >= total_pages:
                break
            page += 1
        return zones

    def list_records(self, zone_id: str, hostname: str, record_type: str = "CNAME") -> list[dict]:
        query = urllib.parse.urlencode({"name": hostname, "type": record_type, "per_page": 100})
        result = self._request("GET", f"/zones/{zone_id}/dns_records?{query}")
        return list(result.get("result") or [])

    def create_cname(self, zone_id: str, hostname: str, target: str, proxied: bool = True) -> dict:
        result = self._request("POST", f"/zones/{zone_id}/dns_records", {
            "type": "CNAME", "name": hostname, "content": target.rstrip("."), "ttl": 1, "proxied": bool(proxied),
        })
        return result.get("result") or {}

    def update_cname(self, zone_id: str, record_id: str, hostname: str, target: str, proxied: bool = True) -> dict:
        result = self._request("PUT", f"/zones/{zone_id}/dns_records/{record_id}", {
            "type": "CNAME", "name": hostname, "content": target.rstrip("."), "ttl": 1, "proxied": bool(proxied),
        })
        return result.get("result") or {}

    def delete_record(self, zone_id: str, record_id: str) -> None:
        self._request("DELETE", f"/zones/{zone_id}/dns_records/{record_id}")


def _read_input() -> dict:
    raw = sys.stdin.read()
    if not raw.strip():
        return {}
    return json.loads(raw)


def cmd_verify(args: dict) -> dict:
    client = CloudflareClient(args["token"])
    result = client.verify_token()
    return {"ok": True, "status": result.get("status"), "id": result.get("id")}


def cmd_zones(args: dict) -> dict:
    client = CloudflareClient(args["token"])
    return {"ok": True, "zones": client.list_zones(args.get("name"))}


def cmd_ensure_record(args: dict) -> dict:
    client = CloudflareClient(args["token"])
    zone_id = args["zoneId"]
    hostname = args["hostname"].strip().lower().rstrip(".")
    target = args["target"].strip().lower().rstrip(".")
    proxied = bool(args.get("proxied", True))
    existing = client.list_records(zone_id, hostname, "CNAME")
    # only touch exact-name CNAME records for this hostname
    match = next((r for r in existing if str(r.get("name", "")).lower().rstrip(".") == hostname), None)
    record_id = args.get("recordId")
    if match:
        record_id = str(match.get("id") or record_id or "")
        current_target = str(match.get("content") or "").lower().rstrip(".")
        current_proxied = bool(match.get("proxied"))
        if current_target == target and current_proxied == proxied:
            return {"ok": True, "action": "noop", "recordId": record_id, "zoneId": zone_id}
        result = client.update_cname(zone_id, record_id, hostname, target, proxied)
        return {"ok": True, "action": "updated", "recordId": str(result.get("id") or record_id), "zoneId": zone_id}
    # if caller gave a record id but it doesn't exist by name, create a new one (safe)
    result = client.create_cname(zone_id, hostname, target, proxied)
    return {"ok": True, "action": "created", "recordId": str(result.get("id") or ""), "zoneId": zone_id}


def cmd_delete_record(args: dict) -> dict:
    client = CloudflareClient(args["token"])
    zone_id = args["zoneId"]
    record_id = args.get("recordId")
    hostname = args.get("hostname")
    if record_id:
        client.delete_record(zone_id, record_id)
        return {"ok": True, "action": "deleted", "recordId": record_id}
    if hostname:
        hostname = hostname.strip().lower().rstrip(".")
        existing = client.list_records(zone_id, hostname, "CNAME")
        match = next((r for r in existing if str(r.get("name", "")).lower().rstrip(".") == hostname), None)
        if not match:
            return {"ok": True, "action": "not_found"}
        rid = str(match.get("id") or "")
        client.delete_record(zone_id, rid)
        return {"ok": True, "action": "deleted", "recordId": rid}
    raise CFError("recordId or hostname required")


def main(argv: list[str] | None = None) -> int:
    load_envs()
    action = (argv[1] if argv and len(argv) > 1 else (sys.argv[1] if len(sys.argv) > 1 else "")).strip()
    try:
        payload = _read_input()
        if action == "verify":
            out = cmd_verify(payload)
        elif action == "zones":
            out = cmd_zones(payload)
        elif action == "ensure-record":
            out = cmd_ensure_record(payload)
        elif action == "delete-record":
            out = cmd_delete_record(payload)
        else:
            raise CFError(f"unknown action: {action}")
        print(json.dumps(out))
        return 0
    except CFError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"internal error: {exc.__class__.__name__}"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
