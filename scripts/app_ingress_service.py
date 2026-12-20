#!/usr/bin/env python3
"""Leader-only loop that reconciles app ingress routes into local Caddy config."""
from __future__ import annotations
import argparse, os, signal, subprocess, sys, time
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import leadership as leadership_mod  # noqa: E402

def load_envs():
    for name in ("neon-registry.env","neon-monitoring.env","neon-lease.env"):
        p = ROOT/"secrets"/name
        if not p.exists(): continue
        for line in p.read_text().splitlines():
            line=line.strip()
            if not line or line.startswith('#') or '=' not in line: continue
            k,v=line.split('=',1); k=k.strip().removeprefix('export ').strip()
            os.environ.setdefault(k, v.strip().strip('"').strip("'"))

def should_run(holder, hostname): return bool(holder) and holder == hostname

def main(argv=None):
    ap=argparse.ArgumentParser()
    ap.add_argument('--poll-seconds', type=int, default=30)
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--output', default=str(ROOT/'state'/'caddy-apps.json'))
    ap.add_argument('--caddy-admin', default=os.environ.get('CADDY_ADMIN_URL','http://127.0.0.1:2019'))
    ap.add_argument('--control-db-url-env', default=leadership_mod.DEFAULT_DB_URL_ENV)
    args=ap.parse_args(argv)
    load_envs()
    hostname=os.uname().nodename
    stop=False
    def _h(s,f): 
        nonlocal stop; stop=True
    signal.signal(signal.SIGTERM,_h); signal.signal(signal.SIGINT,_h)
    print(f"app-ingress-service: start host={hostname} poll={args.poll_seconds}s", flush=True)
    while not stop:
        status=leadership_mod.leadership_status(db_url_env=args.control_db_url_env)
        holder=status.get('holder') if status.get('leader_active') else None
        if should_run(holder, hostname):
            cmd=[sys.executable, str(ROOT/'scripts'/'app_ingress_reconcile.py'), '--once', '--output', args.output, '--caddy-admin', args.caddy_admin]
            if args.dry_run: cmd.append('--dry-run')
            subprocess.run(cmd, cwd=str(ROOT))
        time.sleep(args.poll_seconds)
    print("app-ingress-service: stop", flush=True)
    return 0

if __name__=='__main__':
    raise SystemExit(main())
