#!/usr/bin/env python3
"""Fail clearly when generated inventory is missing.

The default Ansible inventory is generated from the Neon registry. This helper
provides an actionable error for fresh clones or deleted generated files.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT = ROOT / "inventory" / "generated" / "hosts.yml"
RECOVERY = ROOT / "inventory" / "hosts.yml"


def main() -> int:
    parser = argparse.ArgumentParser(description="Check generated inventory exists")
    parser.add_argument("--path", default=str(DEFAULT))
    args = parser.parse_args()
    path = Path(args.path)
    if path.exists():
        return 0
    msg = [
        f"generated inventory is missing: {path}",
        "",
        "Normal Ansible operations use inventory generated from the Neon registry.",
        "To bootstrap a fresh clone (requires authorized registry credentials):",
        "  set -a; . secrets/neon-registry.env; set +a",
        "  make inventory-sync",
        "  make inventory-validate",
        "",
        "If the database is unavailable and you must inspect the last static snapshot,",
        "use the explicit disaster-recovery inventory only:",
        f"  ansible-inventory -i {RECOVERY} --graph",
        "",
        "Do not copy the static inventory over generated inventory; sync from Neon when available.",
    ]
    print("\n".join(msg), file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
