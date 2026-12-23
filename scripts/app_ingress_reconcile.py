#!/usr/bin/env python3
"""Reconcile desired app ingress routes into a local Caddy config.

Leader-only: run on the current controller leader. It reads ingress_desired_routes
from control plane, resolves missing target_host from registry placements + local
tailscale status when possible, renders a Caddy JSON config fragment, and optionally
reloads Caddy. It never touches Cloudflare Tunnel credentials or DNS.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import infra_registry as registry  # noqa: E402
import leadership as leadership_mod  # noqa: E402
import app_platform as platform  # noqa: E402

DEFAULT_STATE_PATH = ROOT / "state" / "app-ingress-routes.json"
DEFAULT_CADDY_JSON = ROOT / "state" / "caddy-apps.json"


def load_envs() -> None:
    for name in ("neon-registry.env", "neon-monitoring.env", "neon-lease.env"):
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


def local_tailscale_ips() -> dict[str, list[str]]:
    # mirror dashboard-rs local_tailscale_status shape via `tailscale status --json`
    candidates = ["/usr/bin/tailscale", "/usr/local/bin/tailscale", "tailscale"]
    for bin in candidates:
        if "/" in bin and not Path(bin).exists():
            continue
        try:
            out = subprocess.run([bin, "status", "--json"], capture_output=True, text=True, timeout=10)
        except Exception:
            continue
        if out.returncode != 0:
            continue
        try:
            value = json.loads(out.stdout)
        except Exception:
            return {}
        peers: dict[str, list[str]] = {}
        entries = []
        if isinstance(value.get("Self"), dict):
            entries.append(value["Self"])
        peer_obj = value.get("Peer")
        if isinstance(peer_obj, dict):
            entries.extend([v for v in peer_obj.values() if isinstance(v, dict)])
        for peer in entries:
            host = str(peer.get("HostName") or "").strip()
            if not host:
                continue
            ips = [str(x) for x in (peer.get("TailscaleIPs") or []) if isinstance(x, str)]
            peers[host] = ips
            peers[host.removeprefix("instabox-")] = ips
        return peers
    return {}


def resolve_target_host(control_conn, registry_conn, route: dict, ts_ips: dict[str, list[str]]) -> str | None:
    if route.get("target_host"):
        return route["target_host"]
    node_id = route.get("target_node_id")
    if not node_id:
        # try placement for app
        with registry_conn.cursor() as cur:
            cur.execute(
                """SELECT p.node_id, p.actual_state
                   FROM infra_registry.application_placements p
                   WHERE p.app_id=%s
                   ORDER BY CASE WHEN p.actual_state='RUNNING' THEN 0 ELSE 1 END, p.replica_index
                   LIMIT 1""",
                (route["app_id"],),
            )
            row = cur.fetchone()
            if row:
                node_id = row[0]
    if not node_id:
        return None
    # node tailscale name in registry if present
    with registry_conn.cursor() as cur:
        cur.execute(
            """SELECT node_id, display_name, metadata FROM infra_registry.infrastructure_nodes WHERE node_id=%s""",
            (node_id,),
        )
        row = cur.fetchone()
    candidates = [str(node_id)]
    if row:
        candidates.append(str(row[0] or ""))
        candidates.append(str(row[1] or ""))
        meta = row[2] if isinstance(row[2], dict) else {}
        for k in ("tailscale_name", "tailscaleName", "hostname"):
            if meta.get(k):
                candidates.append(str(meta[k]))
    for c in candidates:
        c = c.strip()
        if not c:
            continue
        ips = ts_ips.get(c) or ts_ips.get(c.removeprefix("instabox-"))
        if ips:
            # prefer 100.x
            for ip in ips:
                if ip.startswith("100."):
                    return ip
            return ips[0]
    return None


def render(routes: list[dict]) -> dict:
    return platform.render_caddy_routes(routes)


def reload_caddy(caddy_admin: str, config: dict) -> tuple[bool, str]:
    try:
        out = subprocess.run(
            ["curl", "-fsS", "-X", "POST", f"{caddy_admin.rstrip('/')}/load",
             "-H", "Content-Type: application/json", "-d", json.dumps(config)],
            capture_output=True, text=True, timeout=15,
        )
        if out.returncode == 0:
            return True, out.stdout.strip()
        return False, (out.stderr or out.stdout).strip()
    except Exception as exc:
        return False, str(exc)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--caddy-admin", default=os.environ.get("CADDY_ADMIN_URL", "http://127.0.0.1:2019"))
    parser.add_argument("--output", default=str(DEFAULT_CADDY_JSON))
    parser.add_argument("--control-db-url-env", default=leadership_mod.DEFAULT_DB_URL_ENV)
    args = parser.parse_args(argv)

    load_envs()
    hostname = os.uname().nodename
    status = leadership_mod.leadership_status(db_url_env=args.control_db_url_env)
    holder = status.get("holder") if status.get("leader_active") else None
    if holder != hostname:
        print(json.dumps({"ok": False, "skipped": True, "reason": "not_leader", "holder": holder}))
        return 0

    ts_ips = local_tailscale_ips()
    with registry.connect(db_url_env=args.control_db_url_env) as control_conn, registry.connect() as registry_conn:
        store = platform.PlatformStore(registry_conn, control_conn)
        # Sync active app domains into desired ingress routes (idempotent).
        try:
            domains = store.list_domains()
        except Exception:
            domains = []
        for d in domains:
            if str(d.get("status") or "").upper() == "REMOVED":
                continue
            try:
                store.upsert_ingress_route(
                    app_id=str(d["app_id"]),
                    hostname=str(d["hostname"]),
                    path_prefix=str(d.get("path_prefix") or "/"),
                    target_port=int(d.get("target_port") or 80),
                    environment_name=str(d.get("environment_name") or "default"),
                    enabled=True,
                    source="domain-sync",
                    leader_generation=status.get("generation"),
                )
            except Exception:
                pass
        routes = store.list_ingress_routes(enabled_only=True)
        resolved = []
        for r in routes:
            host = resolve_target_host(control_conn, registry_conn, r, ts_ips)
            rr = dict(r)
            rr["target_host"] = host
            resolved.append(rr)
            if host and host != r.get("target_host"):
                store.upsert_ingress_route(
                    app_id=r["app_id"], hostname=r["hostname"], path_prefix=r.get("path_prefix", "/"),
                    target_port=int(r.get("target_port") or 80), target_host=host,
                    target_node_id=r.get("target_node_id"), environment_name=r.get("environment_name", "default"),
                    enabled=True, source=r.get("source", "reconciler"), leader_generation=status.get("generation"),
                )
        # Reflect routing state on active domains (DNS records are kept when an app stops).
        resolved_by_host = {str(r.get("hostname")): r for r in resolved}
        for d in domains:
            if str(d.get("status") or "").upper() == "REMOVED":
                continue
            route = resolved_by_host.get(str(d.get("hostname") or ""))
            if not route:
                continue
            has_target = bool(route.get("target_host"))
            with registry_conn.cursor() as cur:
                cur.execute(
                    f"""UPDATE {platform.REGISTRY_SCHEMA}.application_domains
                        SET verification_status=%s, certificate_status=%s, last_checked_at=now(), updated_at=now()
                        WHERE domain_id=%s AND deleted_at IS NULL""",
                    (
                        "verified" if has_target else "unavailable",
                        "active" if has_target else "pending",
                        str(d["domain_id"]),
                    ),
                )
        registry_conn.commit()
        control_conn.commit()
    config = render(resolved)
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    result = {"ok": True, "routes": len(resolved), "rendered": sum(1 for r in resolved if r.get("target_host")), "output": str(out_path)}
    if not args.dry_run and shutil_which("curl") and any(r.get("target_host") for r in resolved):
        ok, msg = reload_caddy(args.caddy_admin, config)
        result["caddy_reload"] = {"ok": ok, "message": msg[:500]}
    print(json.dumps(result))
    return 0


def shutil_which(name: str) -> bool:
    from shutil import which
    return which(name) is not None


if __name__ == "__main__":
    raise SystemExit(main())
