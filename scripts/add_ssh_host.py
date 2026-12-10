#!/usr/bin/env python3
"""Register an SSH-reachable host in the Neon infra_registry.

Normal mode (default): persists the node in Neon and synchronizes generated
inventory. The command is parsed, never executed.

Local-only mode (--local-only): writes inventory/runtime_hosts.yml only.
This is a disaster-recovery/offline fallback; it does NOT register in Neon.
"""
import argparse
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INVENTORY = ROOT / "inventory" / "runtime_hosts.yml"
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
INSECURE_HOSTKEY_OPTS = {
    "stricthostkeychecking",
    "userknownhostsfile",
    "globalknownhostsfile",
}
NO_ARG_FLAGS = {
    "-4", "-6", "-A", "-a", "-C", "-f", "-G", "-K", "-k", "-N", "-n",
    "-q", "-s", "-T", "-t", "-V", "-v", "-X", "-x", "-Y", "-y",
}
ARG_OPTS = {"-B", "-b", "-c", "-E", "-e", "-F", "-I", "-i", "-J", "-L", "-l",
            "-m", "-O", "-p", "-Q", "-R", "-S", "-W", "-w"}


def die(message: str) -> None:
    raise SystemExit(f"add_ssh_host: {message}")


def parse_ssh(command: str) -> dict:
    argv = shlex.split(command)
    if not argv:
        die("empty ssh command")
    if Path(argv[0]).name != "ssh":
        die("command must start with ssh")

    user = None
    port = None
    key = None
    target = None
    ignored = []
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg in ("-o",):
            i += 1
            if i >= len(argv):
                die("-o requires an option")
            opt = argv[i]
            name = opt.split("=", 1)[0].strip().lower()
            if name in INSECURE_HOSTKEY_OPTS:
                ignored.append(opt)
        elif arg.startswith("-o") and arg != "-o":
            opt = arg[2:]
            name = opt.split("=", 1)[0].strip().lower()
            if name in INSECURE_HOSTKEY_OPTS:
                ignored.append(opt)
        elif arg in ARG_OPTS:
            i += 1
            if i >= len(argv):
                die(f"{arg} requires an argument")
            val = argv[i]
            if arg == "-p":
                port = val
            elif arg == "-l":
                user = val
            elif arg == "-i":
                key = val
            elif arg in ("-F", "-J", "-L", "-R", "-W"):
                die(f"unsupported ssh option {arg}")
        elif arg.startswith("-p") and arg != "-p":
            port = arg[2:]
        elif arg.startswith("-l") and arg != "-l":
            user = arg[2:]
        elif arg.startswith("-i") and arg != "-i":
            key = arg[2:]
        elif arg in NO_ARG_FLAGS:
            pass
        elif arg.startswith("-"):
            die(f"unsupported ssh option {arg}")
        elif target is None:
            target = arg
        else:
            die("too many ssh targets")

        i += 1

    if not target:
        die("missing user@host")
    if "@" in target:
        parsed_user, host = target.rsplit("@", 1)
        if not user:
            user = parsed_user
    else:
        host = target
    if not user:
        die("missing SSH user; use user@host or -l user")
    if not host:
        die("missing SSH host")

    try:
        port_i = int(port or 22)
    except ValueError:
        die(f"invalid port: {port}")
    if not (1 <= port_i <= 65535):
        die(f"port out of range: {port_i}")
    if key:
        key = os.path.abspath(os.path.expanduser(key))

    return {"user": user, "host": host, "port": port_i, "key": key, "ignored": ignored}


def load_inventory(path: Path) -> dict:
    if not path.exists():
        return {"all": {"children": {}}}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        die(f"cannot parse {path}: {exc}")
    if not isinstance(data, dict):
        die(f"{path} must contain a YAML mapping")
    return data


def write_inventory(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "# Local runtime hosts added by scripts/add_ssh_host.py.\n"
    text += yaml.safe_dump(data, sort_keys=False, default_flow_style=False)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent), text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def registry_command(name: str, parsed: dict, force: bool = False) -> list[str]:
    cmd = [
        sys.executable,
        str(ROOT / "scripts" / "infra.py"),
        "node",
        "register",
        name,
        "--ansible-host", parsed["host"],
        "--ansible-port", str(parsed["port"]),
        "--ansible-user", parsed["user"],
        "--sync",
    ]
    if parsed["key"]:
        cmd.extend(["--private-key-ref", parsed["key"]])
    if force:
        cmd.append("--update")
    return cmd


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Register an SSH-reachable host in the Neon infra_registry (default) or write local-only runtime inventory.")
    parser.add_argument("ssh_command", help="SSH command, e.g. 'ssh -p 2222 user@host'")
    parser.add_argument("--name", help="Ansible host name (default: SSH user)")
    parser.add_argument("--group", default="compute_nodes", help="Inventory group for --local-only mode (default: compute_nodes)")
    parser.add_argument("--inventory", default=str(DEFAULT_INVENTORY), help="Runtime inventory path for --local-only mode")
    parser.add_argument("--force", action="store_true", help="Replace existing local entry / update existing registry node")
    parser.add_argument("--dry-run", action="store_true", help="Print the planned action without writing")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--local-only", action="store_true",
                      help="Write only inventory/runtime_hosts.yml (disaster-recovery/offline fallback; does NOT register in Neon)")
    mode.add_argument("--registry", action="store_true",
                      help="(Default) Register in Neon and sync generated inventory. Accepted for backward compatibility.")
    args = parser.parse_args()

    parsed = parse_ssh(args.ssh_command)
    name = args.name or re.sub(r"[^A-Za-z0-9_.-]", "-", parsed["user"])
    if not NAME_RE.match(name):
        die(f"invalid host name: {name}")
    if not NAME_RE.match(args.group):
        die(f"invalid group name: {args.group}")

    entry = {
        "ansible_host": parsed["host"],
        "ansible_port": parsed["port"],
        "ansible_user": parsed["user"],
        "provider": "instabox" if parsed["host"] == "ssh.instabox.sh" else "ssh",
        "server_role": "unassigned",
        "workload_role": "unassigned",
    }
    if parsed["key"]:
        entry["ansible_ssh_private_key_file"] = parsed["key"]

    if not args.local_only:
        # Default: persist to Neon and sync generated inventory.
        cmd = registry_command(name, parsed, force=args.force)
        if args.dry_run:
            print(" ".join(shlex.quote(part) for part in cmd))
            return
        result = subprocess.run(cmd, check=False)
        if result.returncode != 0:
            print(
                "add_ssh_host: registry registration/sync failed; no local-only inventory was written. "
                "Fix the issue (usually NEON_REGISTRY_DATABASE_URL/DB access) and retry the same command. "
                "For an explicit offline disaster-recovery fallback only, use --local-only.",
                file=sys.stderr,
            )
        raise SystemExit(result.returncode)

    path = Path(args.inventory).expanduser()
    data = load_inventory(path)
    children = data.setdefault("all", {}).setdefault("children", {})
    group = children.setdefault(args.group, {})
    hosts = group.setdefault("hosts", {})
    if name in hosts and not args.force:
        die(f"host {name!r} already exists in {path}; use --force to replace")
    if args.dry_run:
        print(yaml.safe_dump({name: entry}, sort_keys=False, default_flow_style=False), end="")
        return
    hosts[name] = entry
    write_inventory(path, data)

    if parsed["ignored"]:
        print(
            "add_ssh_host: ignored insecure host-key option(s): "
            + ", ".join(parsed["ignored"])
            + "; using managed known_hosts",
            file=sys.stderr,
        )
    print(f"added {name} -> {parsed['user']}@{parsed['host']}:{parsed['port']} in {path}")
    print("WARNING: local-only registration does not update the Neon registry or generated inventory.")
    print("Use the default (no --local-only) to persist in Neon, or run: make inventory-sync after registry registration.")
    print(f"test: ansible -i {path} {name} -m ping")


if __name__ == "__main__":
    main()
