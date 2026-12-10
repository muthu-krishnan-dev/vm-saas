#!/usr/bin/env python3
"""Ensure the local generated inventory matches the Neon registry.

Generated inventory is a per-runner projection (gitignored), so when the
primary controller adds/removes a VM, a standby runner's local copy goes
stale. This guard is run by the Makefile before Ansible reads inventory:

- DB reachable + local stale/missing -> pull the DB-published version
  (or reconcile pending outbox) automatically.
- DB reachable + --check -> report JSON, exit 2 when stale (no writes).
- DB unreachable + local inventory present -> warn and continue with the
  last-known-good inventory (offline flexibility), unless --strict.
- DB unreachable + missing -> exit 2 with bootstrap instructions.

Loads secrets/neon-registry.env itself when NEON_REGISTRY_DATABASE_URL is
not already set, so plain ``make list`` / ``make ping`` work on a freshly
restored standby runner.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import infra_inventory as inventory  # noqa: E402
import infra_registry as registry  # noqa: E402

BOOTSTRAP = """generated inventory is missing or stale and the registry database is unreachable.
Restore registry access (secrets/neon-registry.env), then run:
  make inventory-pull        # pull the DB-published inventory to this runner
  make inventory-validate
Or regenerate from the registry:
  set -a; . secrets/neon-registry.env; set +a && make inventory-sync
Last resort (read-only static snapshot, explicit only):
  ansible-inventory -i inventory/hosts.yml --graph"""


def load_registry_env(env_file: Path) -> None:
    if os.environ.get(registry.DEFAULT_DB_URL_ENV):
        return
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        os.environ.setdefault(key, value.strip().strip('"').strip("'"))


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Auto-pull generated inventory from Neon when stale (used by Makefile targets)")
    parser.add_argument("--check", action="store_true", help="Report freshness as JSON; never write, exit 2 if stale")
    parser.add_argument("--strict", action="store_true", help="Fail when the DB is unreachable even if a local inventory exists")
    parser.add_argument("--output-dir", default=str(inventory.DEFAULT_OUTPUT_DIR))
    parser.add_argument("--env-file", default=str(ROOT / "secrets" / "neon-registry.env"))
    parser.add_argument("--schema", default=registry.DEFAULT_SCHEMA)
    parser.add_argument("--db-url-env", default=registry.DEFAULT_DB_URL_ENV)
    args = parser.parse_args()
    load_registry_env(Path(args.env_file))

    local_path = inventory.current_inventory_path(args.output_dir)
    try:
        conn = registry.connect(args.db_url_env)
    except Exception as exc:  # DB unreachable / no credentials
        if local_path.exists() and not args.strict and not args.check:
            print(f"ensure-fresh: WARNING registry unreachable ({exc}); "
                  f"using last-known-good inventory {local_path}", file=sys.stderr)
            return 0
        print(f"ensure-fresh: {BOOTSTRAP}\n(registry error: {exc})", file=sys.stderr)
        return 2

    try:
        freshness = inventory.inventory_freshness(conn, args.schema, args.output_dir)
        if args.check:
            print(json.dumps(freshness, indent=2, default=str))
            return 0 if freshness["in_sync"] else 2
        if freshness["in_sync"]:
            return 0
        result = inventory.pull_inventory(conn, args.schema, args.output_dir,
                                          source="ensure-inventory-fresh")
        print(f"ensure-fresh: inventory {result.get('action')} to version "
              f"{result.get('version')} ({result.get('node_count')} nodes) from registry",
              file=sys.stderr)
        return 0
    except Exception as exc:
        if local_path.exists() and not args.strict:
            print(f"ensure-fresh: WARNING could not refresh inventory ({exc}); "
                  f"using last-known-good {local_path}", file=sys.stderr)
            return 0
        print(f"ensure-fresh: {exc}\n{BOOTSTRAP}", file=sys.stderr)
        return 2
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
