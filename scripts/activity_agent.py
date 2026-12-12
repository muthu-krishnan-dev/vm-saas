#!/usr/bin/env python3
"""Lightweight activity agent: bounded CPU/memory workload for auto-pause experiments.

Deliberately independent of the monitor controller, leadership leases and
Neon: it only burns a configured, capped amount of CPU (duty-cycled busy
loop, percent of ONE core) and/or holds a capped memory allocation, then
reports what it actually consumed. Whether that activity prevents InstaBox
inactivity auto-pause is an empirical question this agent exists to measure
— it assumes nothing.

Safety bounds (hard caps, validated): cpu_percent 0..25, memory_mb
0..512, duration_minutes 0..180 (0 = run until stopped). Library defaults
are disabled (0/0 = zero intentional consumption). Never started
automatically by any other component; invoke explicitly, e.g.
``infra.py activity run --duration-minutes 120 --cpu-percent 2 --memory-mb 64``.
State lives in ``state/activity-agent.json`` (single instance via flock).
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import resource
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STATE_PATH = ROOT / "state" / "activity-agent.json"
DEFAULT_LOCK_PATH = ROOT / "state" / "activity-agent.lock"

MAX_CPU_PERCENT = 25
MAX_MEMORY_MB = 512
MAX_DURATION_MINUTES = 180
DEFAULT_SLICE_SECONDS = 0.1
_PAGE = 4096


class ActivityError(RuntimeError):
    pass


@dataclass(frozen=True)
class ActivityConfig:
    cpu_percent: float = 0.0        # percent of one core, duty-cycled
    memory_mb: int = 0              # held allocation, MiB
    duration_minutes: float = 60.0  # 0 = until stopped; hard cap 3h
    slice_seconds: float = DEFAULT_SLICE_SECONDS

    def validate(self) -> "ActivityConfig":
        if not (0 <= self.cpu_percent <= MAX_CPU_PERCENT):
            raise ActivityError(f"cpu_percent must be within 0..{MAX_CPU_PERCENT}, got {self.cpu_percent}")
        if not (0 <= self.memory_mb <= MAX_MEMORY_MB):
            raise ActivityError(f"memory_mb must be within 0..{MAX_MEMORY_MB}, got {self.memory_mb}")
        if not (0 <= self.duration_minutes <= MAX_DURATION_MINUTES):
            raise ActivityError(
                f"duration_minutes must be within 0..{MAX_DURATION_MINUTES}, got {self.duration_minutes}")
        if self.slice_seconds <= 0:
            raise ActivityError("slice_seconds must be positive")
        return self

    @property
    def duration_seconds(self) -> float:
        return self.duration_minutes * 60.0

    def to_dict(self) -> dict:
        return {"cpu_percent": self.cpu_percent, "memory_mb": self.memory_mb,
                "duration_minutes": self.duration_minutes, "slice_seconds": self.slice_seconds}


class MemoryHold:
    """A single capped bytearray, page-touched so it stays resident."""

    def __init__(self, memory_mb: int):
        self.memory_mb = memory_mb
        self.buffer: bytearray | None = None

    def allocate(self) -> None:
        if self.memory_mb <= 0:
            self.buffer = bytearray()
            return
        self.buffer = bytearray(self.memory_mb * 1024 * 1024)
        self.touch()

    def touch(self) -> None:
        if not self.buffer:
            return
        for i in range(0, len(self.buffer), _PAGE):
            self.buffer[i] = 1
        self.buffer[-1] = 1

    def release(self) -> None:
        self.buffer = None

    @property
    def allocated_bytes(self) -> int:
        return len(self.buffer) if self.buffer is not None else 0


def _spin_for(seconds: float, monotonic=time.monotonic) -> float:
    """Busy-wait approximately `seconds`; returns time actually spent spinning."""
    if seconds <= 0:
        return 0.0
    start = monotonic()
    deadline = start + seconds
    x = 0
    while monotonic() < deadline:
        x += 1
    return monotonic() - start


def self_rss_kb() -> int | None:
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def proc_rss_kb(pid: int) -> int | None:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def proc_cpu_seconds(pid: int, ticks_per_second: int = 100) -> float | None:
    try:
        parts = Path(f"/proc/{pid}/stat").read_text().split()
        utime, stime = int(parts[13]), int(parts[14])
        return (utime + stime) / ticks_per_second
    except (OSError, ValueError, IndexError):
        return None


def _usage() -> dict:
    ru = resource.getrusage(resource.RUSAGE_SELF)
    return {"cpu_seconds": ru.ru_utime + ru.ru_stime, "max_rss_kb": int(ru.ru_maxrss)}


class ActivityAgent:
    def __init__(self, config: ActivityConfig, state_path: Path = DEFAULT_STATE_PATH,
                 lock_path: Path = DEFAULT_LOCK_PATH, *, monotonic=time.monotonic,
                 sleep=time.sleep, emit=print):
        self.config = config.validate()
        self.state_path = Path(state_path)
        self.lock_path = Path(lock_path)
        self._monotonic = monotonic
        self._sleep = sleep
        self._emit = emit
        self.stop_requested = False
        self.spin_seconds = 0.0
        self.slices = 0
        self.memory = MemoryHold(self.config.memory_mb)
        self._lock_fd = None
        self._prev_handlers: dict[int, object] = {}

    def handle_signal(self, signum, frame=None) -> None:  # noqa: ARG002 - signal handler signature
        self.stop_requested = True

    def _install_handlers(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                self._prev_handlers[sig] = signal.signal(sig, self.handle_signal)
            except (ValueError, OSError):
                pass  # not main thread (tests): direct handle_signal still works

    def _restore_handlers(self) -> None:
        for sig, prev in self._prev_handlers.items():
            try:
                signal.signal(sig, prev)  # type: ignore[arg-type]
            except (ValueError, OSError, TypeError):
                pass
        self._prev_handlers = {}

    def _acquire_lock(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise ActivityError("another activity agent instance is already running") from exc
        self._lock_fd = fd

    def _release_lock(self) -> None:
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                os.close(self._lock_fd)
            finally:
                self._lock_fd = None

    def _write_state(self, started_at: float, wall_now: float) -> None:
        usage = _usage()
        state = {
            "pid": os.getpid(), "started_monotonic": started_at, "started_wall": wall_now,
            "config": self.config.to_dict(), "stop_requested": self.stop_requested,
            "spin_seconds": round(self.spin_seconds, 3), "slices": self.slices,
            "memory_allocated_bytes": self.memory.allocated_bytes,
            "rss_kb": self_rss_kb(), "cpu_seconds": round(usage["cpu_seconds"], 3),
            "max_rss_kb": usage["max_rss_kb"],
        }
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.state_path)

    def _remove_state(self) -> None:
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            if state.get("pid") == os.getpid():
                self.state_path.unlink()
        except (OSError, ValueError):
            pass

    def run(self, *, max_slices: int | None = None) -> dict:
        """Run the bounded workload; always cleans up. Returns a summary dict."""
        self._acquire_lock()
        self._install_handlers()
        start_usage = _usage()
        started = self._monotonic()
        deadline = started + self.config.duration_seconds if self.config.duration_seconds > 0 else None
        summary: dict = {}
        try:
            self.memory.allocate()
            self._write_state(started, time.time())
            self._emit(json.dumps({"event": "activity_start", "pid": os.getpid(),
                                   "config": self.config.to_dict(),
                                   "memory_allocated_bytes": self.memory.allocated_bytes}))
            last_touch = started
            while not self.stop_requested:
                if max_slices is not None and self.slices >= max_slices:
                    break
                now = self._monotonic()
                if deadline is not None and now >= deadline:
                    break
                slice_start = now
                budget = self.config.slice_seconds * self.config.cpu_percent / 100.0
                self.spin_seconds += _spin_for(budget, self._monotonic)
                self.slices += 1
                remainder = self.config.slice_seconds - (self._monotonic() - slice_start)
                if remainder > 0:
                    self._sleep(remainder)
                now = self._monotonic()
                if now - last_touch >= 5.0:
                    self.memory.touch()
                    self._write_state(started, time.time())
                    last_touch = now
                if deadline is not None and now >= deadline:
                    break
        finally:
            self.memory.release()
            self._remove_state()
            self._restore_handlers()
            self._release_lock()
            end_usage = _usage()
            summary = {
                "event": "activity_stop", "pid": os.getpid(),
                "config": self.config.to_dict(),
                "elapsed_seconds": round(self._monotonic() - started, 3),
                "slices": self.slices, "spin_seconds": round(self.spin_seconds, 3),
                "cpu_percent_configured": self.config.cpu_percent,
                "cpu_seconds": round(end_usage["cpu_seconds"] - start_usage["cpu_seconds"], 3),
                "memory_mb_configured": self.config.memory_mb,
                "max_rss_kb": end_usage["max_rss_kb"],
                "rss_kb_at_stop": self_rss_kb(),
                "stop_requested": self.stop_requested,
            }
            self._emit(json.dumps(summary))
        return summary


def read_state(state_path: Path = DEFAULT_STATE_PATH) -> dict | None:
    try:
        return json.loads(Path(state_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def agent_status(state_path: Path = DEFAULT_STATE_PATH) -> dict:
    state = read_state(state_path)
    if not state or not isinstance(state.get("pid"), int):
        return {"running": False, "state_path": str(state_path)}
    pid = state["pid"]
    try:
        os.kill(pid, 0)
    except OSError:
        return {"running": False, "stale_state": True, "pid": pid, "last_state": state}
    return {"running": True, "pid": pid, "state": state,
            "rss_kb_now": proc_rss_kb(pid), "cpu_seconds_now": proc_cpu_seconds(pid)}


def stop_agent(state_path: Path = DEFAULT_STATE_PATH, timeout_seconds: float = 5.0, *,
               monotonic=time.monotonic, sleep=time.sleep) -> dict:
    """SIGTERM the running agent (if any) and poll until it exits or timeout."""
    status = agent_status(state_path)
    if not status.get("running"):
        return {"stopped": False, "reason": "not_running", **status}
    pid = status["pid"]
    os.kill(pid, signal.SIGTERM)
    deadline = monotonic() + timeout_seconds
    while monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except OSError:
            return {"stopped": True, "pid": pid}
        sleep(0.1)
    return {"stopped": False, "reason": "timeout", "pid": pid}


def dry_run_report(config: ActivityConfig, state_path: Path = DEFAULT_STATE_PATH) -> dict:
    config.validate()
    running = agent_status(state_path).get("running", False)
    return {"ok": True, "dry_run": True, "config": config.to_dict(),
            "limits": {"max_cpu_percent": MAX_CPU_PERCENT, "max_memory_mb": MAX_MEMORY_MB,
                       "max_duration_minutes": MAX_DURATION_MINUTES},
            "memory_allocated_bytes_planned": config.memory_mb * 1024 * 1024,
            "cpu_percent_of_one_core": config.cpu_percent,
            "agent_already_running": running,
            "note": "dry-run: nothing started, nothing allocated"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="activity_agent",
                                     description="Bounded CPU/memory activity agent (auto-pause experiment)")
    sub = parser.add_subparsers(dest="command", required=True)
    run_p = sub.add_parser("run", help="Run the workload in the foreground until duration expires or SIGTERM")
    run_p.add_argument("--duration-minutes", type=float, default=60.0)
    run_p.add_argument("--cpu-percent", type=float, default=0.0)
    run_p.add_argument("--memory-mb", type=int, default=0)
    run_p.add_argument("--dry-run", action="store_true", help="Print the planned workload and exit")
    sub.add_parser("status", help="Report a running agent's actual CPU/memory use")
    sub.add_parser("stop", help="SIGTERM the running agent")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "run":
            config = ActivityConfig(cpu_percent=args.cpu_percent, memory_mb=args.memory_mb,
                                    duration_minutes=args.duration_minutes)
            if args.dry_run:
                print(json.dumps(dry_run_report(config), indent=2))
                return 0
            ActivityAgent(config).run()
            return 0
        if args.command == "status":
            print(json.dumps(agent_status(), indent=2))
            return 0
        if args.command == "stop":
            print(json.dumps(stop_agent(), indent=2))
            return 0
    except ActivityError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
