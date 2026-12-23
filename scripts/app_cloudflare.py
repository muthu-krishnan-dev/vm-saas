#!/usr/bin/env python3
"""Cloudflare account/domain integration for app platform.

Stores encrypted Cloudflare API token in control DB (platform_settings).
Never prints or logs tokens.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import infra_registry as registry  # noqa: E402

CF_TOKEN_KEY = "cloudflare.api_token.enc"
CF_ACCOUNT_KEY = "cloudflare.account"
CF_DEFAULT_ZONE_KEY = "cloudflare.default_zone_id"
CF_PLATFORM_DOMAIN_KEY = "cloudflare.platform_domain"
CF_DNS_TARGET_KEY = "cloudflare.dns_target"


class CloudflareConfigError(RuntimeError):
    pass


def _schema() -> str:
    return registry.schema_name(os.environ.get("INFRA_CONTROL_SCHEMA", "infra_control"))


def _fernet() -> Fernet:
    raw = os.environ.get("APP_PLATFORM_SECRET_KEY", "").strip()
    if not raw:
        raise CloudflareConfigError("APP_PLATFORM_SECRET_KEY is not configured on the server")
    # accept raw fernet key or any passphrase-like value (derived deterministically)
    try:
        return Fernet(raw.encode("utf-8"))
    except Exception:
        digest = hashlib.sha256(raw.encode("utf-8")).digest()
        return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(value: str) -> str:
    return _fernet().encrypt(value.encode("utf-8")).decode("utf-8")


def decrypt_secret(value: str) -> str:
    try:
        return _fernet().decrypt(value.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise CloudflareConfigError("Stored Cloudflare token cannot be decrypted (APP_PLATFORM_SECRET_KEY mismatch)") from exc


def _get_setting(conn, key: str) -> str | None:
    with conn.cursor() as cur:
        cur.execute(f"SELECT value FROM {_schema()}.platform_settings WHERE key=%s", (key,))
        row = cur.fetchone()
    return str(row[0]) if row and row[0] is not None else None


def _set_setting(conn, key: str, value: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            f"""INSERT INTO {_schema()}.platform_settings (key, value, updated_at)
                VALUES (%s,%s,now())
                ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=now()""",
            (key, value),
        )
    conn.commit()


def _delete_setting(conn, key: str) -> None:
    with conn.cursor() as cur:
        cur.execute(f"DELETE FROM {_schema()}.platform_settings WHERE key=%s", (key,))
    conn.commit()


def get_platform_domain(conn) -> str | None:
    return _get_setting(conn, CF_PLATFORM_DOMAIN_KEY)


def set_platform_domain(conn, domain: str) -> None:
    _set_setting(conn, CF_PLATFORM_DOMAIN_KEY, domain.strip().lower().rstrip('.'))


def get_default_zone_id(conn) -> str | None:
    return _get_setting(conn, CF_DEFAULT_ZONE_KEY)


def set_default_zone_id(conn, zone_id: str) -> None:
    _set_setting(conn, CF_DEFAULT_ZONE_KEY, zone_id.strip())


def get_dns_target(conn) -> str | None:
    return os.environ.get("APP_DNS_TARGET", "").strip() or os.environ.get("CLOUDFLARE_TUNNEL_HOSTNAME", "").strip() or _get_setting(conn, CF_DNS_TARGET_KEY)


def set_dns_target(conn, target: str) -> None:
    _set_setting(conn, CF_DNS_TARGET_KEY, target.strip().lower().rstrip('.'))


def save_token(conn, token: str) -> None:
    _set_setting(conn, CF_TOKEN_KEY, encrypt_secret(token.strip()))


def load_token(conn) -> str | None:
    enc = _get_setting(conn, CF_TOKEN_KEY)
    if not enc:
        return None
    return decrypt_secret(enc)


def clear_token(conn) -> None:
    _delete_setting(conn, CF_TOKEN_KEY)
    _delete_setting(conn, CF_ACCOUNT_KEY)


def token_configured(conn) -> bool:
    return _get_setting(conn, CF_TOKEN_KEY) is not None


def _run_cf(action: str, payload: dict[str, Any]) -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "cloudflare_api.py"), action],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=False,
    )
    out = (proc.stdout or "").strip()
    try:
        data = json.loads(out) if out else {}
    except Exception:
        data = {"ok": False, "error": (out or proc.stderr or "cloudflare helper failed")[:300]}
    if proc.returncode != 0 and data.get("ok") is not False:
        data = {"ok": False, "error": data.get("error") or proc.stderr.strip()[:300] or "cloudflare helper failed"}
    return data


def verify_token(token: str) -> dict[str, Any]:
    return _run_cf("verify", {"token": token.strip()})


def list_zones(token: str) -> dict[str, Any]:
    return _run_cf("zones", {"token": token.strip()})


def ensure_record(token: str, *, zone_id: str, hostname: str, target: str, proxied: bool = True, record_id: str | None = None) -> dict[str, Any]:
    payload = {"token": token.strip(), "zoneId": zone_id, "hostname": hostname, "target": target, "proxied": proxied}
    if record_id:
        payload["recordId"] = record_id
    return _run_cf("ensure-record", payload)


def delete_record(token: str, *, zone_id: str, record_id: str | None = None, hostname: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"token": token.strip(), "zoneId": zone_id}
    if record_id:
        payload["recordId"] = record_id
    if hostname:
        payload["hostname"] = hostname
    return _run_cf("delete-record", payload)


def save_connection(conn, *, token: str, account_info: dict[str, Any] | None = None, default_zone_id: str | None = None) -> None:
    save_token(conn, token)
    if account_info is not None:
        _set_setting(conn, CF_ACCOUNT_KEY, json.dumps(account_info, separators=(",", ":")))
    if default_zone_id:
        set_default_zone_id(conn, default_zone_id)


def connection_status(conn) -> dict[str, Any]:
    configured = token_configured(conn)
    account_raw = _get_setting(conn, CF_ACCOUNT_KEY)
    account = None
    if account_raw:
        try:
            account = json.loads(account_raw)
        except Exception:
            account = {"raw": "unreadable"}
    return {
        "configured": configured,
        "account": account,
        "defaultZoneId": get_default_zone_id(conn),
        "platformDomain": get_platform_domain(conn),
        "dnsTarget": get_dns_target(conn),
        "secretKeyConfigured": bool(os.environ.get("APP_PLATFORM_SECRET_KEY", "").strip()),
    }


def load_envs() -> None:
    for name in ("dashboard.env", "neon-registry.env", "neon-monitoring.env", "neon-lease.env", "cloudflare-tunnel.env"):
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


def _connect_db():
    for env in ("NEON_LEASE_DATABASE_URL", "NEON_CONTROL_DATABASE_URL", "NEON_OWNER_DATABASE_URL"):
        if os.environ.get(env):
            return registry.connect(env)
    raise CloudflareConfigError("no control database URL configured")


def _read_args() -> dict[str, Any]:
    raw = sys.stdin.read().strip()
    return json.loads(raw) if raw else {}


def main(argv: list[str] | None = None) -> int:
    load_envs()
    args_list = argv if argv is not None else sys.argv
    action = args_list[1] if len(args_list) > 1 else "status"
    try:
        payload = _read_args()
        if action == "status":
            with _connect_db() as conn:
                out = {"ok": True, **connection_status(conn)}
        elif action == "connect":
            token = str(payload.get("token") or "").strip()
            if not token:
                raise CloudflareConfigError("token required")
            verify = verify_token(token)
            if not verify.get("ok"):
                raise CloudflareConfigError(verify.get("error") or "token verification failed")
            with _connect_db() as conn:
                save_connection(
                    conn,
                    token=token,
                    account_info=payload.get("accountInfo") or verify.get("result"),
                    default_zone_id=payload.get("defaultZoneId"),
                )
                out = {"ok": True, **connection_status(conn)}
        elif action == "disconnect":
            with _connect_db() as conn:
                clear_token(conn)
                out = {"ok": True, **connection_status(conn)}
        elif action == "zones":
            with _connect_db() as conn:
                token = load_token(conn)
            if not token:
                raise CloudflareConfigError("Cloudflare is not connected")
            out = list_zones(token)
            if out.get("ok") and out.get("zones"):
                with _connect_db() as conn:
                    replace_zones(conn, out["zones"])
        elif action == "platform-domain":
            domain = str(payload.get("domain") or "").strip().lower().rstrip(".")
            if not domain or "." not in domain:
                raise CloudflareConfigError("valid platformDomain required")
            with _connect_db() as conn:
                set_platform_domain(conn, domain)
                out = {"ok": True, **connection_status(conn)}
        elif action == "default-zone":
            zone_id = str(payload.get("zoneId") or "").strip()
            if not zone_id:
                raise CloudflareConfigError("zoneId required")
            with _connect_db() as conn:
                set_default_zone_id(conn, zone_id)
                out = {"ok": True, **connection_status(conn)}
        elif action == "dns-target":
            target = str(payload.get("target") or "").strip().lower().rstrip(".")
            if not target:
                raise CloudflareConfigError("target required")
            with _connect_db() as conn:
                set_dns_target(conn, target)
                out = {"ok": True, **connection_status(conn)}
        elif action == "ensure-record":
            with _connect_db() as conn:
                token = load_token(conn)
                zone_id = str(payload.get("zoneId") or get_default_zone_id(conn) or "").strip()
            if not token:
                raise CloudflareConfigError("Cloudflare is not connected")
            if not zone_id:
                raise CloudflareConfigError("zoneId required")
            out = ensure_record(
                token,
                zone_id=zone_id,
                hostname=str(payload.get("hostname") or ""),
                target=str(payload.get("target") or ""),
                proxied=bool(payload.get("proxied", True)),
                record_id=payload.get("recordId"),
            )
        elif action == "delete-record":
            with _connect_db() as conn:
                token = load_token(conn)
                zone_id = str(payload.get("zoneId") or get_default_zone_id(conn) or "").strip()
            if not token:
                raise CloudflareConfigError("Cloudflare is not connected")
            if not zone_id:
                raise CloudflareConfigError("zoneId required")
            out = delete_record(
                token,
                zone_id=zone_id,
                record_id=payload.get("recordId"),
                hostname=payload.get("hostname"),
            )
        else:
            raise CloudflareConfigError(f"unknown action: {action}")
        print(json.dumps(out))
        return 0
    except CloudflareConfigError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"internal error: {exc.__class__.__name__}: {exc}"}))
        return 1


def replace_zones(conn, zones: list[dict[str, Any]]) -> None:
    with conn.cursor() as cur:
        cur.execute(f"DELETE FROM {_schema()}.cloudflare_zones")
        for z in zones:
            zid = str(z.get("id") or "").strip()
            if not zid:
                continue
            cur.execute(
                f"""INSERT INTO {_schema()}.cloudflare_zones (zone_id, name, status)
                    VALUES (%s,%s,%s)
                    ON CONFLICT (zone_id) DO UPDATE SET name=EXCLUDED.name, status=EXCLUDED.status""",
                (zid, str(z.get("name") or ""), str(z.get("status") or "")),
            )
    conn.commit()


if __name__ == "__main__":
    raise SystemExit(main())
