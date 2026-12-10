#!/usr/bin/env python3
"""Remove a host added via scripts/add_ssh_host.py.

Default mode: deregisters the node in Neon (soft delete; restorable with
``infra.py node restore``) and syncs generated inventory, so the host
disappears from Ansible on this runner; other runners drop it on their next
inventory pull / freshness check.

Modes:
  (default)        registry deregister + sync
  --disable        disable instead of deregister (hidden from inventory, node row kept enabled=false)
  --purge          hard-delete the registry row (irreversible; requires --confirm NAME)
  --local-only     edit inventory/runtime_hosts.yml only (for hosts added with --local-only)

This script never deletes the provider VM, SSH keys, known_hosts entries,
host_vars files, or the static disaster-recovery snapshot.
"""
import argparse
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INVENTORY = ROOT / "inventory" / "runtime_hosts.yml"
sys.path.insert(0, str(ROOT / "scripts"))
import add_ssh_host  # noqa: E402


def die(message: str) -> None:
    raise SystemExit(f"remove_ssh_host: {message}")


def registry_command(name: str, args) -> list[str]:
    if args.purge:
        return [sys.executable, str(ROOT / "scripts" / "infra.py"), "node", "delete", name,
                "--confirm", args.confirm, "--sync"]
    action = "disable" if args.disable else "remove"
    return [sys.executable, str(ROOT / "scripts" / "infra.py"), "node", action, name, "--sync"]


def remove_local(path: Path, name: str) -> list[str]:
    """Remove host from every group in a runtime inventory file. Returns groups touched."""
    data = add_ssh_host.load_inventory(path)
    touched = []

    def walk(node):
        if not isinstance(node, dict):
            return
        for group, definition in (node.get("children") or {}).items():
            if isinstance(definition, dict):
                hosts = definition.get("hosts") or {}
                if name in hosts:
                    del hosts[name]
                    touched.append(group)
                if not hosts:
                    definition.pop("hosts", None)
            walk(definition)
        # prune now-empty groups at this level
        children = node.get("children") or {}
        for group in [g for g, d in children.items()
                      if isinstance(d, dict) and not (d.get("hosts") or d.get("children"))]:
            del children[group]

    walk(data.get("all") or {})
    if touched:
        add_ssh_host.write_inventory(path, data)
    return touched


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Remove a host from the Neon registry (default) or local-only runtime inventory.")
    parser.add_argument("name", help="Ansible host / node name to remove")
    parser.add_argument("--inventory", default=str(DEFAULT_INVENTORY),
                        help="Runtime inventory path for --local-only mode")
    parser.add_argument("--dry-run", action="store_true", help="Print the planned action without writing")
    parser.add_argument("--disable", action="store_true",
                        help="Disable the node instead of deregistering it (registry mode)")
    parser.add_argument("--purge", action="store_true",
                        help="Hard-delete the registry row (irreversible; requires --confirm NAME)")
    parser.add_argument("--confirm", help="Confirmation for --purge: repeat the node name")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--local-only", action="store_true",
                      help="Edit inventory/runtime_hosts.yml only (does NOT touch the Neon registry)")
    mode.add_argument("--registry", action="store_true",
                      help="(Default) Deregister in Neon and sync generated inventory.")
    args = parser.parse_args()

    if not add_ssh_host.NAME_RE.match(args.name):
        die(f"invalid host name: {args.name}")
    if args.purge and args.local_only:
        die("--purge is a registry operation; it cannot be combined with --local-only")
    if args.purge and args.confirm != args.name:
        die("--purge requires --confirm <name> with the same node name (irreversible)")

    if not args.local_only:
        cmd = registry_command(args.name, args)
        if args.dry_run:
            print(" ".join(shlex.quote(part) for part in cmd))
            return
        result = subprocess.run(cmd, check=False)
        if result.returncode != 0:
            print(
                "remove_ssh_host: registry removal/sync failed; nothing was removed locally. "
                "Fix the issue (usually NEON_REGISTRY_DATABASE_URL/DB access) and retry. "
                "Other runners converge on their next inventory pull once the DB write succeeds.",
                file=sys.stderr,
            )
            raise SystemExit(result.returncode)
        verb = "purged" if args.purge else ("disabled" if args.disable else "deregistered")
        print(f"{verb} {args.name} in Neon registry; generated inventory synced on this runner.")
        if not args.purge and not args.disable:
            print(f"Undo (soft delete only): python3 scripts/infra.py node restore {args.name} --sync")
        print("Other runners: make inventory-pull (or any make target that reads inventory; it auto-pulls).")
        return

    path = Path(args.inventory).expanduser()
    if args.dry_run:
        print(f"would remove {args.name!r} from {path} (local-only; registry untouched)")
        return
    if not path.exists():
        die(f"{path} does not exist; nothing to remove (host may only exist in the registry)")
    touched = remove_local(path, args.name)
    if not touched:
        die(f"host {args.name!r} not found in {path}")
    print(f"removed {args.name} from {path} (groups: {', '.join(sorted(set(touched)))})")
    print("WARNING: local-only removal does not touch the Neon registry. "
          "If the host is registered there, re-run without --local-only.")


if __name__ == "__main__":
    main()
