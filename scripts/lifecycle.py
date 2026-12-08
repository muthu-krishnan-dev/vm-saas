#!/usr/bin/env python3
"""Policy-driven lifecycle planner for the InstaBox fleet.

Reads the live API state (instabox ls/get), policy/vms.yml and a local JSON
ledger, then either prints a plan (default) or performs non-destructive actions
(--apply). Ansible remains the thing that does real work; this only decides when
a VM should be awake.

One VM per free account means the fleet spans several API keys: machines are
merged from the ambient INSTABOX_API_KEY and every secrets/instabox/*.key
(IBX_KEY_DIR), plus the CLI's stored login when no ambient key is set. Each host
is acted on with the key that owns it.

Safety:
  - plan never mutates provider state (it may prune expired leases in memory).
  - apply only ever calls wake/resume/start/suspend/stop. Never delete, never
    restart a failed VM, never touch the controller (self).
  - cooldowns are read from the provider (cooldownUntil), never guessed.
  - MANUAL policy performs no lifecycle action at all.

Exit codes: 0 ok, 2 error/unavailable (with --strict), 3 blocked (not used yet).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

ROOT = Path(__file__).resolve().parent.parent
POLICY_PATH = Path(os.environ.get("LIFECYCLE_POLICY", ROOT / "policy" / "vms.yml"))
LEDGER_PATH = Path(os.environ.get("LIFECYCLE_LEDGER", ROOT / "state" / "ledger.json"))
KEY_DIR = Path(os.environ.get("IBX_KEY_DIR", ROOT / "secrets" / "instabox"))
KEY_ENV = "INSTABOX_API_KEY"
SELF_MD = Path("/data/home/MACHINE.md")

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
WAKE_ACTIONS = {"wake", "resume", "start"}
SLEEP_ACTIONS = {"suspend", "stop"}
SLEEPING_STATES = {"paused", "suspended", "stopped"}
TRANSITIONAL = {"starting", "resuming", "pausing", "creating"}


def die(msg: str, code: int = 2) -> None:
    print(f"lifecycle: {msg}", file=sys.stderr)
    sys.exit(code)


def parse_dt(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    s = str(value).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def norm(value) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(value).lower()).strip("-")


def load_yaml(path: Path) -> dict:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        die(f"missing policy file {path}")
    except yaml.YAMLError as exc:
        die(f"bad YAML in {path}: {exc}")
    if not isinstance(data, dict):
        die(f"{path} must be a mapping")
    return data


def load_ledger() -> dict:
    if not LEDGER_PATH.exists():
        return {"version": 1, "vms": {}, "leases": {}}
    try:
        data = json.loads(LEDGER_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        die(f"unreadable ledger {LEDGER_PATH}: {exc}")
    data.setdefault("version", 1)
    data.setdefault("vms", {})
    data.setdefault("leases", {})
    return data


def save_ledger(ledger: dict) -> None:
    LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = LEDGER_PATH.with_name(LEDGER_PATH.name + ".tmp")
    tmp.write_text(json.dumps(ledger, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, LEDGER_PATH)


def ibx(args: list[str], key_file: str | None = None) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    if key_file:
        try:
            env[KEY_ENV] = Path(key_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            die(f"cannot read key {key_file}: {exc}")
    try:
        return subprocess.run(["instabox", *args], capture_output=True, text=True, timeout=120, env=env)
    except FileNotFoundError:
        die("instabox CLI not found on PATH")
    except subprocess.TimeoutExpired:
        die(f"instabox {' '.join(args)} timed out")


def key_sources() -> list[tuple[str, str]]:
    """Return (label, path) pairs. Empty path means the ambient environment key."""
    sources: list[tuple[str, str]] = []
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
            print(f"lifecycle: cannot read key {path}: {exc}", file=sys.stderr)
            continue
        if not secret:
            print(f"lifecycle: empty key file {path}", file=sys.stderr)
            continue
        sources.append((path.stem, str(path)))
    if not os.environ.get(KEY_ENV):
        # The CLI's stored login covers this controller's own account.
        sources.append(("stored", ""))
    return sources


def list_from(path: str) -> list[dict]:
    proc = ibx(["ls", "--json"], path or None)
    label = Path(path).stem if path else "ambient"
    if proc.returncode != 0:
        print(f"lifecycle: instabox ls via {label} failed: {(proc.stderr or proc.stdout).strip()}", file=sys.stderr)
        return []
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        print(f"lifecycle: instabox ls via {label} returned non-JSON", file=sys.stderr)
        return []
    if isinstance(data, dict):
        data = data.get("machines", [])
    if not isinstance(data, list):
        return []
    return [m for m in data if isinstance(m, dict) and m.get("id")]


def list_machines() -> list[dict]:
    sources = key_sources()
    if not sources:
        print("lifecycle: no API keys (set INSTABOX_API_KEY or add secrets/instabox/*.key)", file=sys.stderr)
    merged: dict[str, dict] = {}
    for label, path in sources:
        for machine in list_from(path):
            mid = machine["id"]
            if mid in merged:
                continue
            machine = dict(machine)
            machine["_key_file"] = path
            machine["_key_label"] = label
            merged[mid] = machine
    return list(merged.values())


def controller() -> tuple[str, str]:
    cid = os.environ.get("IBX_CONTROLLER_ID", "").strip()
    name = ""
    try:
        text = SELF_MD.read_text(encoding="utf-8")
        m = re.search(r"Machine ID\s*\|\s*`(m_[A-Za-z0-9]+)`", text)
        if m:
            cid = cid or m.group(1)
        m = re.search(r"\|\s*Name\s*\|\s*`([^`]+)`", text)
        if m:
            name = m.group(1)
    except OSError:
        pass
    return cid, name


def policy_for(machine: dict, cfg: dict) -> dict:
    pol = dict(cfg.get("defaults") or {})
    mid, name = machine.get("id"), machine.get("name")
    best, best_rank = None, 99
    for key, val in (cfg.get("vms") or {}).items():
        if not isinstance(val, dict):
            continue
        if key == mid:
            rank = 0
        elif key == name:
            rank = 1
        elif norm(key) in (norm(name or ""), norm(mid or "")):
            rank = 2
        else:
            continue
        if rank < best_rank:
            best, best_rank = val, rank
    if best:
        pol.update(best)
    ptype = str(pol.get("policy", "MANUAL")).upper()
    if ptype == "ROTATIONAL":
        print(f"lifecycle: ROTATIONAL not implemented; treating {name} as ON_DEMAND", file=sys.stderr)
        ptype = "ON_DEMAND"
    elif ptype not in ("MANUAL", "ALWAYS_ON", "SCHEDULED", "ON_DEMAND"):
        print(f"lifecycle: unknown policy {ptype} for {name}; treating as MANUAL", file=sys.stderr)
        ptype = "MANUAL"
    pol["policy"] = ptype
    return pol


def active_leases(ledger: dict, mid: str, now: datetime) -> list[dict]:
    out = []
    for lease in ledger.get("leases", {}).get(mid) or []:
        expires = parse_dt(lease.get("expires"))
        if expires and expires > now:
            out.append(lease)
    return out


def prune_leases(ledger: dict, now: datetime) -> None:
    leases = ledger.setdefault("leases", {})
    for mid, items in list(leases.items()):
        keep = [l for l in items if (parse_dt(l.get("expires")) or now) > now]
        if keep:
            leases[mid] = keep
        else:
            leases.pop(mid, None)


def in_window(now: datetime, sched: dict | None) -> bool:
    if not sched:
        return False
    try:
        local = now.astimezone(ZoneInfo(sched.get("tz", "UTC")))
    except Exception:  # noqa: BLE001 - bad tz should not crash the planner
        local = now
    days = [str(d).lower()[:3] for d in (sched.get("days") or DAYS)]
    if local.strftime("%a").lower() not in days:
        return False

    def hhmm(value: str) -> int:
        h, m = str(value).split(":")
        return int(h) * 60 + int(m)

    start = hhmm(sched.get("start", "00:00"))
    end = hhmm(sched.get("end", "23:59"))
    cur = local.hour * 60 + local.minute
    return start <= cur < end if start <= end else (cur >= start or cur < end)


def runtime_minutes(machine: dict, now: datetime) -> float | None:
    if machine.get("state") != "running":
        return None
    start = parse_dt(machine.get("runStartedAt"))
    if not start:
        return None
    return max(0.0, (now - start).total_seconds() / 60.0)


def resolve_deps(machines: list[dict], pols: dict) -> dict[str, set[str]]:
    by_id = {m["id"]: m for m in machines}
    by_name = {m.get("name"): m["id"] for m in machines if m.get("name")}
    by_norm = {norm(m.get("name")): m["id"] for m in machines if m.get("name")}
    deps: dict[str, set[str]] = {}
    for mid, pol in pols.items():
        resolved = set()
        for raw in pol.get("dependencies") or []:
            target = by_id.get(raw) or by_name.get(raw) or by_norm.get(norm(raw))
            if target:
                resolved.add(target["id"] if isinstance(target, dict) else target)
            else:
                print(f"lifecycle: dependency {raw!r} of {by_id[mid].get('name')} not visible", file=sys.stderr)
        deps[mid] = resolved
    return deps


def dependent_active(machine: dict, pol: dict, ledger: dict, now: datetime) -> bool:
    state = machine.get("state")
    if state == "running":
        return True
    if active_leases(ledger, machine["id"], now):
        return True
    if pol["policy"] == "ALWAYS_ON":
        cd = parse_dt(machine.get("cooldownUntil"))
        return not (cd and cd > now)
    if pol["policy"] == "SCHEDULED":
        return in_window(now, pol.get("schedule"))
    return False


def decide(machine: dict, pol: dict, ledger: dict, now: datetime, is_self: bool, needed_by: list[str]) -> dict:
    mid = machine["id"]
    name = machine.get("name") or mid
    state = machine.get("state", "unknown")
    cd = parse_dt(machine.get("cooldownUntil"))
    result = {
        "id": mid,
        "name": name,
        "state": state,
        "action": "none",
        "reason": "",
        "is_self": is_self,
        "key_file": machine.get("_key_file", ""),
        "key_label": machine.get("_key_label", ""),
    }

    if is_self:
        return {**result, "state": "SELF", "reason": "controller; never managed"}
    if state == "failed":
        return {**result, "state": "UNAVAILABLE", "reason": "state=failed; manual restart only"}
    if state in ("deleting", "deleted"):
        return {**result, "state": "UNAVAILABLE", "reason": f"state={state}"}
    if cd and cd > now and pol.get("respect_cooldown", True):
        return {**result, "state": "COOLDOWN", "reason": f"until {iso(cd)}"}
    if state in TRANSITIONAL:
        return {**result, "state": "WAITING", "reason": f"state={state}"}

    ptype = pol["policy"]
    leases = active_leases(ledger, mid, now)
    has_lease = bool(leases)
    sleep_action = str(pol.get("sleep_action", "suspend")).lower()
    if sleep_action not in SLEEP_ACTIONS:
        sleep_action = "suspend"
    auto_sleep = bool(pol.get("auto_sleep", True))
    min_sleep = float(pol.get("minimum_sleep_minutes", 30))
    limit = float(pol.get("session_limit_minutes", 480))
    margin = float(pol.get("safety_margin_minutes", 30))
    max_run = machine.get("maxRunMinutes")
    eff_limit = min(limit, float(max_run)) if max_run else limit
    runtime = runtime_minutes(machine, now)
    result["runtime"] = runtime
    result["limit"] = eff_limit
    result["remaining"] = None if runtime is None else max(0.0, eff_limit - runtime)

    if ptype == "MANUAL":
        desired = "RUNNING" if state == "running" else "SLEEPING" if state in SLEEPING_STATES else "WAITING"
        return {**result, "state": desired, "reason": "manual policy; no automatic lifecycle"}

    if ptype == "ALWAYS_ON":
        want = True
    elif ptype == "SCHEDULED":
        want = in_window(now, pol.get("schedule"))
    else:  # ON_DEMAND
        want = has_lease or bool(needed_by)

    rec = ledger.get("vms", {}).get(mid, {})
    last_sleep = parse_dt(rec.get("last_sleep_at"))
    last_activity = parse_dt(rec.get("last_activity_at"))
    wake_action = {"paused": "wake", "suspended": "resume", "stopped": "start"}.get(state)

    if state in SLEEPING_STATES:
        if state == "paused" and ptype == "ALWAYS_ON" and last_sleep and (now - last_sleep) < timedelta(minutes=min_sleep):
            left = min_sleep - (now - last_sleep).total_seconds() / 60.0
            return {**result, "state": "SLEEPING", "reason": f"min sleep: {left:.0f}m left"}
        if want and wake_action:
            if has_lease:
                why = "lease"
            elif needed_by:
                why = "needed by " + ", ".join(needed_by)
            else:
                why = ptype.lower().replace("_", " ")
            return {**result, "state": "WAKING", "action": wake_action, "reason": f"want: {why}"}
        return {**result, "state": "SLEEPING", "reason": "not wanted now" if ptype != "SCHEDULED" else "outside schedule"}

    if state == "running":
        if not want and ptype == "ON_DEMAND":
            idle_from = last_activity or parse_dt(machine.get("runStartedAt")) or now
            idle = (now - idle_from).total_seconds() / 60.0
            if has_lease:
                return {**result, "state": "RUNNING", "reason": "active lease"}
            if needed_by:
                return {**result, "state": "RUNNING", "reason": "needed by " + ", ".join(needed_by)}
            if auto_sleep and idle >= min_sleep:
                return {**result, "state": "DRAINING", "action": sleep_action,
                        "reason": f"idle {idle:.0f}m >= {min_sleep:g}m, no lease"}
            return {**result, "state": "RUNNING", "reason": f"idle {idle:.0f}m < {min_sleep:g}m"}

        if not want and ptype == "SCHEDULED":
            if has_lease:
                return {**result, "state": "RUNNING", "reason": "outside schedule but leased"}
            if needed_by:
                return {**result, "state": "RUNNING", "reason": "needed by " + ", ".join(needed_by)}
            return {**result, "state": "DRAINING", "action": sleep_action, "reason": "outside schedule window"}

        if runtime is not None:
            remaining = eff_limit - runtime
            if remaining <= margin:
                if has_lease:
                    return {**result, "state": "RUNNING",
                            "reason": f"remaining {remaining:.0f}m but active lease (max-run will pause)"}
                if needed_by:
                    return {**result, "state": "RUNNING",
                            "reason": f"remaining {remaining:.0f}m but needed by " + ", ".join(needed_by)}
                if auto_sleep:
                    return {**result, "state": "DRAINING", "action": sleep_action,
                            "reason": f"remaining {remaining:.0f}m <= margin {margin:g}m; avoid max-run cooldown"}
                return {**result, "state": "RUNNING", "reason": f"remaining {remaining:.0f}m <= margin; auto_sleep off"}
            note = "; leased" if has_lease else ("; needed by " + ", ".join(needed_by) if needed_by else "")
            return {**result, "state": "RUNNING",
                    "reason": f"runtime {runtime:.0f}/{eff_limit:g}m, remaining {remaining:.0f}m" + note}
        return {**result, "state": "RUNNING", "reason": "running"}

    return {**result, "state": "WAITING", "reason": f"state={state}"}


def order_for_apply(plans: list[dict], deps: dict[str, set[str]]) -> list[dict]:
    wakes = [p for p in plans if p["action"] in WAKE_ACTIONS]
    sleeps = [p for p in plans if p["action"] in SLEEP_ACTIONS]

    def take(pending: list[dict], predicate) -> list[dict]:
        out: list[dict] = []
        while pending:
            pick = next((p for p in pending if predicate(p, pending)), None) or pending[0]
            out.append(pick)
            pending.remove(pick)
        return out

    ordered_wakes = take(
        wakes,
        lambda p, pending: not any(q["id"] in deps.get(p["id"], set()) for q in pending if q is not p),
    )
    ordered_sleeps = take(
        sleeps,
        lambda p, pending: not any(p["id"] in deps.get(q["id"], set()) for q in pending if q is not p),
    )
    return ordered_wakes + ordered_sleeps


def record_action(ledger: dict, plan: dict, action: str, now: datetime) -> None:
    rec = ledger.setdefault("vms", {}).setdefault(plan["id"], {})
    rec["name"] = plan["name"]
    rec["last_action"] = action
    rec["last_action_at"] = iso(now)
    if action in WAKE_ACTIONS:
        rec["last_wake_at"] = iso(now)
        rec["last_activity_at"] = iso(now)
    elif action in SLEEP_ACTIONS:
        rec["last_sleep_at"] = iso(now)


def format_plan(plans: list[dict], now: datetime, applied: bool = False) -> None:
    mode = "APPLY" if applied else "PLAN"
    print(f"{mode}  now={iso(now)}  policy={POLICY_PATH}")
    print(f"{'STATE':<12} {'VM':<30} {'ACTION':<8} DETAIL")
    for p in plans:
        extra = ""
        if p.get("runtime") is not None:
            extra = f" [runtime {p['runtime']:.0f}/{p['limit']:.0f}m"
            if p.get("remaining") is not None:
                extra += f", remaining {p['remaining']:.0f}m"
            extra += "]"
        print(f"{p['state']:<12} {p['name']:<30} {p['action']:<8} {p['reason']}{extra}")
    counts: dict[str, int] = {}
    for p in plans:
        counts[p["state"]] = counts.get(p["state"], 0) + 1
    actions = sum(1 for p in plans if p["action"] != "none")
    summary = ", ".join(f"{k.lower()} {v}" for k, v in sorted(counts.items()))
    print(f"summary: {summary}; actions={actions}")


def gather(now: datetime) -> tuple[list[dict], dict[str, set[str]], dict, str]:
    cfg = load_yaml(POLICY_PATH)
    ledger = load_ledger()
    prune_leases(ledger, now)
    machines = list_machines()
    cid, _ = controller()
    pols = {m["id"]: policy_for(m, cfg) for m in machines}
    deps = resolve_deps(machines, pols)
    by_id = {m["id"]: m for m in machines}
    rev: dict[str, list[str]] = {}
    for mid, targets in deps.items():
        for target in targets:
            rev.setdefault(target, []).append(mid)

    plans = []
    for machine in machines:
        mid = machine["id"]
        pol = pols[mid]
        is_self = bool(cid) and mid == cid
        needed_by = []
        for other_id in rev.get(mid, []):
            other = by_id.get(other_id)
            if other and dependent_active(other, pols[other_id], ledger, now):
                needed_by.append(other.get("name") or other_id)
        plans.append(decide(machine, pol, ledger, now, is_self, needed_by))
    plans.sort(key=lambda p: (p["is_self"], p["name"]))
    return plans, deps, ledger, cid


def cmd_plan(args) -> int:
    now = parse_dt(args.now) if args.now else datetime.now(timezone.utc)
    if now is None:
        die(f"invalid --now {args.now!r}")
    plans, _, _, _ = gather(now)
    if args.json:
        print(json.dumps({"now": iso(now), "plans": plans}, indent=2))
    else:
        format_plan(plans, now)
    return 2 if args.strict and any(p["state"] == "UNAVAILABLE" for p in plans) else 0


def cmd_apply(args) -> int:
    now = datetime.now(timezone.utc)
    plans, deps, ledger, _ = gather(now)
    format_plan(plans, now)
    todo = [p for p in plans if p["action"] != "none" and not p["is_self"]]
    if not todo:
        print("apply: nothing to do")
        return 0
    ordered = order_for_apply(todo, deps)
    print(f"apply: {len(ordered)} action(s)")
    failures = 0
    for plan in ordered:
        action, mid = plan["action"], plan["id"]
        proc = ibx([action, mid], plan.get("key_file") or None)
        ok = proc.returncode == 0
        detail = (proc.stderr.strip() or proc.stdout.strip()).splitlines()
        suffix = "" if ok else f"  ({detail[-1] if detail else 'failed'})"
        print(f"  {action:<8} {plan['name']:<30} {'ok' if ok else 'FAILED'}{suffix}")
        if ok:
            record_action(ledger, plan, action, now)
        else:
            failures += 1
    save_ledger(ledger)
    return 2 if failures else 0


def find_machine(machines: list[dict], ref: str) -> dict | None:
    for m in machines:
        if ref in (m.get("id"), m.get("name")):
            return m
    for m in machines:
        if norm(ref) in (norm(m.get("id")), norm(m.get("name"))):
            return m
    return None


def cmd_lease(args) -> int:
    now = datetime.now(timezone.utc)
    ledger = load_ledger()
    prune_leases(ledger, now)
    machines = list_machines()

    if args.lease_cmd == "list":
        found = False
        for mid, items in sorted(ledger.get("leases", {}).items()):
            for lease in items:
                exp = parse_dt(lease.get("expires"))
                left = int((exp - now).total_seconds()) if exp else 0
                print(f"{mid:<30} {lease.get('id',''):<16} {left//60:>4}m left  {lease.get('note','')}")
                found = True
        if not found:
            print("no active leases")
        return 0

    machine = find_machine(machines, args.vm)
    if not machine:
        die(f"sandbox {args.vm!r} not visible to this credential")
    mid = machine["id"]
    name = machine.get("name") or mid

    if args.lease_cmd == "acquire":
        ttl = max(1, int(args.ttl))
        lease = {
            "id": "l_" + uuid.uuid4().hex[:12],
            "created": iso(now),
            "expires": iso(now + timedelta(seconds=ttl)),
            "note": args.note or "",
        }
        ledger.setdefault("leases", {}).setdefault(mid, []).append(lease)
        rec = ledger.setdefault("vms", {}).setdefault(mid, {})
        rec["name"] = name
        rec["last_activity_at"] = iso(now)
        save_ledger(ledger)
        print(f"acquired {lease['id']} for {name} until {lease['expires']} ({ttl}s)")
        return 0

    if args.lease_cmd == "release":
        items = ledger.get("leases", {}).get(mid) or []
        if args.id:
            keep = [l for l in items if l.get("id") != args.id]
            removed = len(items) - len(keep)
        else:
            keep = []
            removed = len(items)
        if removed:
            if keep:
                ledger["leases"][mid] = keep
            else:
                ledger["leases"].pop(mid, None)
            ledger.setdefault("vms", {}).setdefault(mid, {})["last_activity_at"] = iso(now)
            save_ledger(ledger)
        print(f"released {removed} lease(s) for {name}")
        return 0
    return 2


def main() -> int:
    parser = argparse.ArgumentParser(description="InstaBox lifecycle policy planner")
    parser.add_argument("--apply", action="store_true", help="perform the planned actions (default: plan only)")
    parser.add_argument("--json", action="store_true", help="emit JSON (plan)")
    parser.add_argument("--strict", action="store_true", help="exit 2 if any VM is UNAVAILABLE")
    parser.add_argument("--now", help="override current time (ISO-8601, for tests)")
    sub = parser.add_subparsers(dest="cmd")

    lease = sub.add_parser("lease", help="manage workload leases")
    lsub = lease.add_subparsers(dest="lease_cmd", required=True)
    acq = lsub.add_parser("acquire", help="hold a VM awake for a workload")
    acq.add_argument("vm")
    acq.add_argument("--ttl", default=3600, type=int, help="seconds (default 3600)")
    acq.add_argument("--note", default="", help="why it is held")
    rel = lsub.add_parser("release", help="release a lease")
    rel.add_argument("vm")
    rel.add_argument("--id", help="only this lease id")
    lsub.add_parser("list", help="list active leases")

    raw = sys.argv[1:]
    forced = None
    if raw and raw[0] in ("plan", "apply"):
        forced = raw.pop(0)
    args = parser.parse_args(raw)
    if forced == "apply":
        args.apply = True
    if args.cmd == "lease":
        return cmd_lease(args)
    if args.apply:
        return cmd_apply(args)
    return cmd_plan(args)


if __name__ == "__main__":
    sys.exit(main())
