#!/usr/bin/env python3
"""Apply database migrations for the infrastructure registry."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import infra_registry as registry


def main() -> int:
    parser = argparse.ArgumentParser(description="Apply infrastructure registry migrations")
    parser.add_argument("--schema", default=registry.DEFAULT_SCHEMA)
    parser.add_argument("--db-url-env", default="NEON_OWNER_DATABASE_URL",
                        help="Environment variable holding the migration/owner database URL")
    parser.add_argument("--migrations-dir", default=str(registry.MIGRATIONS_DIR))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        with registry.connect(args.db_url_env) as conn:
            applied = registry.apply_migrations(
                conn, args.schema, args.migrations_dir, dry_run=args.dry_run,
            )
    except (registry.RegistryError, registry.MigrationError, OSError, ValueError) as exc:
        print(f"db_migrate: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({
        "ok": True,
        "schema": registry.schema_name(args.schema),
        "dry_run": args.dry_run,
        "applied": applied,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
