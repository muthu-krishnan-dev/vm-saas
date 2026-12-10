#!/usr/bin/env python3
"""Create the least-privilege registry runtime role and write its env file."""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shlex
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

import psycopg
from psycopg import sql

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import infra_registry as registry

ROLE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
DEFAULT_ENV_FILE = ROOT / "secrets" / "neon-registry.env"


def runtime_url(owner_url: str, role: str, password: str) -> str:
    parts = urlsplit(owner_url)
    if not parts.scheme or not parts.hostname:
        raise registry.RegistryError("owner database URL must be a postgresql:// URL")
    host = parts.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{quote(role, safe='')}:{quote(password, safe='')}@{host}"
    if parts.port:
        netloc += f":{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def write_env(path: Path, url: str, schema: str, force: bool) -> None:
    if path.exists() and not force:
        raise registry.RegistryError(f"{path} exists; use --force to replace")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent), text=True)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(f"NEON_REGISTRY_DATABASE_URL={shlex.quote(url)}\n")
            handle.write(f"INFRA_REGISTRY_SCHEMA={shlex.quote(schema)}\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def grant_sql(schema: str, role: str) -> list[sql.Composed]:
    s = sql.Identifier(schema)
    r = sql.Identifier(role)
    return [
        sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(s, r),
        sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA {} TO {}").format(s, r),
        sql.SQL("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {} TO {}").format(s, r),
        sql.SQL("ALTER DEFAULT PRIVILEGES IN SCHEMA {} GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {}").format(s, r),
        sql.SQL("ALTER DEFAULT PRIVILEGES IN SCHEMA {} GRANT USAGE, SELECT ON SEQUENCES TO {}").format(s, r),
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description="Create the infrastructure registry runtime role")
    parser.add_argument("--schema", default=registry.DEFAULT_SCHEMA)
    parser.add_argument("--role", default="infra_registry_runtime")
    parser.add_argument("--db-url-env", default="NEON_OWNER_DATABASE_URL")
    parser.add_argument("--password-env", default="INFRA_REGISTRY_RUNTIME_PASSWORD")
    parser.add_argument("--env-file", default=str(DEFAULT_ENV_FILE))
    parser.add_argument("--no-write-env", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    schema = registry.schema_name(args.schema)
    if not ROLE_RE.fullmatch(args.role):
        print(f"bootstrap_registry_role: invalid role name: {args.role!r}", file=sys.stderr)
        return 2
    env_file = Path(args.env_file)
    if not args.no_write_env and env_file.exists() and not args.force:
        print(f"bootstrap_registry_role: {env_file} exists; use --force to replace", file=sys.stderr)
        return 2
    password = os.environ.get(args.password_env)
    if not password:
        if args.no_write_env:
            print(f"bootstrap_registry_role: set {args.password_env} when using --no-write-env", file=sys.stderr)
            return 2
        password = secrets.token_urlsafe(32)
    owner_url = registry.database_url(args.db_url_env)
    try:
        with psycopg.connect(owner_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (args.role,))
                exists = cur.fetchone() is not None
                if exists:
                    cur.execute(
                        sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD {}").format(
                            sql.Identifier(args.role), sql.Literal(password),
                        )
                    )
                else:
                    cur.execute(
                        sql.SQL("CREATE ROLE {} WITH LOGIN PASSWORD {}").format(
                            sql.Identifier(args.role), sql.Literal(password),
                        )
                    )
                for statement in grant_sql(schema, args.role):
                    cur.execute(statement)
        if not args.no_write_env:
            write_env(env_file, runtime_url(owner_url, args.role, password), schema, args.force)
    except (registry.RegistryError, psycopg.Error, OSError, ValueError) as exc:
        print(f"bootstrap_registry_role: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({
        "ok": True,
        "schema": schema,
        "role": args.role,
        "role_created": not exists,
        "env_file": None if args.no_write_env else str(env_file),
        "password_written": not args.no_write_env,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
