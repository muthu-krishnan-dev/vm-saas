#!/usr/bin/env python3
"""Ansible dynamic inventory for InstaBox sandboxes (multi-account).

Each VM can live in its own InstaBox account, so this reads several API keys:
  - the ambient INSTABOX_API_KEY (this controller's account), and
  - every file in secrets/instabox/*.key (one key per account/VM).

For each source it runs `instabox ls --json`, merges the results, and records
which key file owns each host (`instabox_key_file`) so other scripts/tools can
route per-host API calls (get/wake/ssh-cert) through the right account.

Uses the canonical SSH gateway transport (user = machine id + short-lived cert).
A connection wakes a sandbox that paused itself; it does NOT wake a stopped or
suspended sandbox, and a max-run cooldown refuses wake attempts.

Safety:
  - The controller (this VM) is always local and always included.
  - Every visible sandbox is included except infra=unmanaged and deleting/deleted.
    Set IBX_INVENTORY_META="infra=managed,role=web" to restrict.
  - This script only lists; it never creates, starts, stops or deletes.
  - Key contents are never printed; only labels/paths appear in errors.

Certificates expire (~1h). Run scripts/prepare-fleet.sh before a playbook to
refresh them with `instabox ssh-cert <id>` (using each host's own key).

Env:
  IBX_KEY_DIR        directory of *.key files (default secrets/instabox)
  IBX_INVENTORY_META restrict to hosts with these metadata labels
  IBX_CONTROLLER_ID  override the controller machine id
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

SELF_MD = Path("/data/home/MACHINE.md")
SSH_DIR = os.path.expanduser("~/.config/instabox/ssh")
ID_KEY = os.path.join(SSH_DIR, "id_ed25519")
_ROOT = Path(__file__).resolve().parent.parent
KNOWN_HOSTS = str(Path(os.environ.get("IBX_KNOWN_HOSTS", _ROOT / "secrets/ssh/known_hosts")))
KEY_ENV = "INSTABOX_API_KEY"
KEY_DIR = Path(os.environ.get("IBX_KEY_DIR", _ROOT / "secrets/instabox"))


def controller_info():
    cid = os.environ.get("IBX_CONTROLLER_ID", "")
    name = ""
    try:
        text = SELF_MD.read_text(encoding="utf-8")
        m = re.search(r"Machine ID\s*\|\s*`?(m_[A-Za-z0-9]+)`?", text)
        if m:
            cid = cid or m.group(1)
        m = re.search(r"\|\s*Name\s*\|\s*`?([^`|\n]+?)`?\s*\|", text)
        if m:
            name = m.group(1).strip()
    except OSError:
        pass
    return cid, name


def sanitize(name):
    return re.sub(r"[^A-Za-z0-9_.-]", "-", name or "unknown")


def meta_filter():
    raw = os.environ.get("IBX_INVENTORY_META", "")
    pairs = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        if "=" in item:
            k, v = item.split("=", 1)
            pairs.append((k.strip(), v.strip()))
        else:
            pairs.append((item, None))
    return pairs


def matches(machine, pairs):
    md = machine.get("metadata") or {}
    for k, v in pairs:
        if k not in md:
            return False
        if v is not None and str(md.get(k)) != v:
            return False
    return True


def key_sources():
    """Return (label, path) pairs. Empty path means the ambient environment key."""
    sources = []
    if os.environ.get(KEY_ENV):
        sources.append(("ambient", ""))
    try:
        files = sorted(KEY_DIR.glob("*.key"), key=lambda p: p.name.lower())
    except OSError:
        files = []
    for path in files:
        try:
            secret = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            print(f"instabox_dynamic: cannot read key {path}: {exc}", file=sys.stderr)
            continue
        if not secret:
            print(f"instabox_dynamic: empty key file {path}", file=sys.stderr)
            continue
        sources.append((path.stem, str(path)))
    if not os.environ.get(KEY_ENV):
        # The CLI's stored login covers this controller's own account.
        sources.append(("stored", ""))
    return sources


def list_from(path):
    env = os.environ.copy()
    if path:
        try:
            env[KEY_ENV] = Path(path).read_text(encoding="utf-8").strip()
        except OSError as exc:
            print(f"instabox_dynamic: cannot read key {path}: {exc}", file=sys.stderr)
            return []
    try:
        out = subprocess.run(
            ["instabox", "ls", "--json"],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
            env=env,
        ).stdout
        data = json.loads(out)
        return data if isinstance(data, list) else data.get("machines", [])
    except Exception as exc:  # noqa: BLE001 - inventory must still emit the controller
        label = Path(path).stem if path else "ambient"
        print(f"instabox_dynamic: cannot list via {label}: {exc}", file=sys.stderr)
        return []


def list_machines():
    """Merge machines from every key source; first source wins on duplicate ids."""
    merged = {}
    for label, path in key_sources():
        for machine in list_from(path):
            mid = machine.get("id")
            if not mid or mid in merged:
                continue
            machine = dict(machine)
            machine["_key_file"] = path
            machine["_key_label"] = label
            merged[mid] = machine
    return list(merged.values())


def host_entry(machine, is_self):
    mid = machine.get("id", "")
    md = machine.get("metadata") or {}
    hv = {
        "instabox_id": mid,
        "instabox_name": machine.get("name", ""),
        "instabox_state": machine.get("state", ""),
        "instabox_cooldown_until": machine.get("cooldownUntil") or "",
        "instabox_max_run_minutes": machine.get("maxRunMinutes"),
        "instabox_guest_user": machine.get("guestUser", ""),
        "instabox_key_file": machine.get("_key_file", ""),
        "instabox_key_label": machine.get("_key_label", ""),
        "workload_role": md.get("role", ""),
        "infra": md.get("infra", ""),
    }
    if is_self:
        hv["ansible_connection"] = "local"
    else:
        hv.update(
            {
                "ansible_connection": "ssh",
                "ansible_host": "ssh.instabox.sh",
                "ansible_port": 2222,
                "ansible_user": mid,
                "ansible_ssh_private_key_file": ID_KEY,
                "ansible_ssh_common_args": (
                    f"-o CertificateFile={os.path.join(SSH_DIR, mid + '-cert.pub')} "
                    "-o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new "
                    f"-o UserKnownHostsFile={KNOWN_HOSTS}"
                ),
                "ansible_python_interpreter": "/usr/bin/python3",
            }
        )
    return hv


def build():
    cid, self_name = controller_info()
    pairs = meta_filter()
    hostvars = {}
    groups = {}

    def add(group, host):
        groups.setdefault(group, {"hosts": []})["hosts"].append(host)

    def add_host(machine, is_self):
        mid = machine.get("id", "")
        name = sanitize(machine.get("name") or mid)
        if name in hostvars:
            name = f"{name}-{sanitize(mid)[-6:]}"
        hv = host_entry(machine, is_self)
        hostvars[name] = hv
        add("instabox", name)
        add("management" if is_self else "instabox_workers", name)
        if hv["instabox_state"]:
            add(f"instabox_{sanitize(hv['instabox_state'])}", name)
        if hv["workload_role"]:
            add(f"role_{sanitize(hv['workload_role'])}", name)
        return name

    seen_self = False
    for machine in list_machines():
        if machine.get("state") in ("deleting", "deleted"):
            continue
        mid = machine.get("id", "")
        is_self = bool(cid) and mid == cid
        md = machine.get("metadata") or {}
        if not is_self:
            if md.get("infra") == "unmanaged":
                continue
            if pairs and not matches(machine, pairs):
                continue
        add_host(machine, is_self)
        seen_self = seen_self or is_self

    if cid and not seen_self:
        add_host(
            {
                "id": cid,
                "name": self_name or cid,
                "state": "unknown",
                "metadata": {},
                "guestUser": "user",
                "maxRunMinutes": None,
                "cooldownUntil": None,
                "_key_file": "",
                "_key_label": "ambient",
            },
            is_self=True,
        )

    inventory = {"_meta": {"hostvars": hostvars}}
    inventory.update(groups)
    return inventory


def main():
    if len(sys.argv) < 2 or sys.argv[1] == "--list":
        print(json.dumps(build(), indent=2))
    elif sys.argv[1] == "--host":
        name = sanitize(sys.argv[2]) if len(sys.argv) > 2 else ""
        print(json.dumps(build()["_meta"]["hostvars"].get(name, {})))
    else:
        print("usage: instabox_dynamic.py --list | --host NAME", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
