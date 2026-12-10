#!/usr/bin/env python3
"""Create the least-privilege monitoring runtime role and write its env file.

The monitoring runtime may SELECT/INSERT/UPDATE monitoring tables only:
no DELETE (retention is an owner/operator action), no access to
infra_registry/infra_control/infra_secrets, no ownership.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import shlex
import sys
import tempfile
from pathlib import Path

import psycopg
from psycopg import sql

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import bootstrap_registry_role as registry_role  # noqa: E402
import infra_registry as registry  # noqa: E402

DEFAULT_SCHEMA = "infra_monitoring"
DEFAULT_ROLE = "infra_monitoring_runtime"
DEFAULT_ENV_FILE = ROOT / "secrets" / "neon-monitoring.env"


def grant_sql(schema: str, role: str) -> list[sql.Composed]:
    s = sql.Identifier(schema)
    r = sql.Identifier(role)
    return [
        sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(s, r),
        sql.SQL("GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA {} TO {}").format(s, r),
        sql.SQL("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {} TO {}").format(s, r),
        sql.SQL("ALTER DEFAULT PRIVILEGES IN SCHEMA {} GRANT SELECT, INSERT, UPDATE ON TABLES TO {}").format(s, r),
        sql.SQL("ALTER DEFAULT PRIVILEGES IN SCHEMA {} GRANT USAGE, SELECT ON SEQUENCES TO {}").format(s, r),
    ]


def write_env(path: Path, url: str, schema: str, force: bool) -> None:
    if path.exists() and not force:
        raise registry.RegistryError(f"{path} exists; use --force to replace")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent), text=True)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(f"NEON_MONITORING_DATABASE_URL={shlex.quote(url)}\n")
            handle.write(f"INFRA_MONITORING_SCHEMA={shlex.quote(schema)}\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def main() -> int:
    parser = argparse.ArgumentParser(description="Create the least-privilege monitoring runtime role")
    parser.add_argument("--schema", default=DEFAULT_SCHEMA)
    parser.add_argument("--role", default=DEFAULT_ROLE)
    parser.add_argument("--db-url-env", default="NEON_OWNER_DATABASE_URL")
    parser.add_argument("--password-env", default="INFRA_MONITORING_RUNTIME_PASSWORD")
    parser.add_argument("--env-file", default=str(DEFAULT_ENV_FILE))
    parser.add_argument("--no-write-env", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    schema = registry.schema_name(args.schema)
    if not registry_role.ROLE_RE.fullmatch(args.role):
        print(f"bootstrap_monitoring_role: invalid role name: {args.role!r}", file=sys.stderr)
        return 2
    env_file = Path(args.env_file)
    if not args.no_write_env and env_file.exists() and not args.force:
        print(f"bootstrap_monitoring_role: {env_file} exists; use --force to replace", file=sys.stderr)
        return 2
    password = os.environ.get(args.password_env)
    if not password:
        if args.no_write_env:
            print(f"bootstrap_monitoring_role: set {args.password_env} when using --no-write-env", file=sys.stderr)
            return 2
        password = secrets.token_urlsafe(32)
    owner_url = registry.database_url(args.db_url_env)
    exists = False
    try:
        with psycopg.connect(owner_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (args.role,))
                exists = cur.fetchone() is not None
                if exists:
                    cur.execute(
                        sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD {}").format(
                            sql.Identifier(args.role), sql.Literal(password)))
                else:
                    cur.execute(
                        sql.SQL("CREATE ROLE {} WITH LOGIN PASSWORD {}").format(
                            sql.Identifier(args.role), sql.Literal(password)))
                for statement in grant_sql(schema, args.role):
                    cur.execute(statement)
        if not args.no_write_env:
            write_env(env_file, registry_role.runtime_url(owner_url, args.role, password), schema, args.force)
    except (registry.RegistryError, psycopg.Error, OSError, ValueError) as exc:
        print(f"bootstrap_monitoring_role: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({
        "ok": True, "schema": schema, "role": args.role, "role_created": not exists,
        "env_file": None if args.no_write_env else str(env_file),
        "password_written": not args.no_write_env,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
