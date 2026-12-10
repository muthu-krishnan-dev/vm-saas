# Fleet Monitoring — Phase D Part 1 (read-only)

Lightweight, sleeping-aware monitoring for the six-node fleet. The monitor is
an **observer, not an orchestrator**: it never wakes, stops, restarts or
reconfigures anything, never changes registry lifecycle states, and performs
no remediation. Implementation: `scripts/fleet_monitor.py` (stdlib + psycopg +
system OpenSSH, like the existing Ansible paths — no new dependencies, no
Prometheus/Grafana/Kubernetes).

## Architecture

```text
Runner A only (active controller, manual mode)
  infra.py monitor run --active-controller
    └─ scheduler (per-node due times, jitter, exponential backoff)
         └─ sleeping-aware classifier (fleet_monitor.classify, pure/tested)
              └─ bounded SSH probes (ThreadPool, max_workers; ConnectTimeout)
                   └─ observation normalizer (health/ssh/runtime/category)
                        └─ batched writes ──► Neon infra_monitoring (latest + deduped observations + events)
  infra.py monitor status|nodes|node|events|check   (read-only CLI, merges registry + latest)
```

Runner B stays passive in Part 1: `monitor run` refuses without
`--active-controller`, and refuses outright with `INFRA_MONITOR_ROLE=standby`.
There is deliberately **no election** here — the execution lease
(`infra_control`) is not a leadership lease. Phase G will add a separate
controller leadership lease; the monitor loop will then be gated on holding
it instead of the manual flag.

## Health classifications

`AVAILABLE`, `BUSY`, `SLEEPING`, `SUSPECT`, `UNAVAILABLE`, `MAINTENANCE`,
`DISABLED`, `UNKNOWN` — aligned with registry lifecycle terminology. SSH state
(`ok/timeout/refused/auth_failed/dns_failed/config_error/failed/skipped/
not_applicable`) and runtime state (`ok/failed/unknown/skipped/
not_applicable`) are recorded separately: SSH success never implies Docker
health.

Classification rules (pure function, unit-tested):

- Deregistered/deleted → excluded from targets; manual check reports `DISABLED`.
- Disabled (`enabled=false` or lifecycle `DISABLED`) → `DISABLED`, never probed.
- Maintenance mode / `MAINTENANCE` / `DRAINING` → `MAINTENANCE`, never probed.
- Lifecycle `SLEEPING`, or provider state `paused/sleeping/suspended` → `SLEEPING`, **never probed**.
- SSH timeout ×1–2 → `SUSPECT`; ×3+ → `SLEEPING` if the node may idle-pause
  (probable sleep — probing stops; sleeping is not failure), else `UNAVAILABLE`.
- Auth/config failures → `SUSPECT` forever (actionable config issue, never sleep).
- Refused/DNS/other → `SUSPECT`, escalating to `UNAVAILABLE` at the threshold.
- Unknown provider state stays `UNKNOWN` until a probe says otherwise.
- Local-controller node → `AVAILABLE`/`BUSY` by lifecycle, `ssh_state=not_applicable`.

Provider state is opt-in (`--provider-state`): read-only `instabox ls --json`
(existing pattern from `scripts/lifecycle.py`), mapped by InstaBox id/name
only when present; any failure leaves `unknown`. Partial API coverage is
therefore conservative by construction. SSH probes are the only network
traffic the monitor generates, and sleeping/excluded nodes generate none.

## Checks, intervals, overhead

| Check | Default interval | Notes |
|---|---|---|
| SSH reachability (`ssh … true`) | 120 s | `ConnectTimeout=10s`, one connection attempt |
| OS metrics (load1, RAM, root disk %) | 300 s | Only after SSH ok; one extra exec |
| Docker runtime (`docker version`) | 300 s | Only after SSH ok; separate from SSH health |
| Excluded/sleeping classification refresh | 300 s | No network at all |

All intervals configurable on `monitor run` (`--ssh-interval`, `--os-interval`,
`--runtime-interval`, `--connect-timeout`, `--max-workers`). Every delay gets
±20% jitter; consecutive failures back off exponentially (×2<sup>n</sup>, cap
1800 s) and reset on success. Concurrency is bounded (`max_workers=4`
threads); writes are batched per cycle in one transaction.

Expected overhead at fleet size 6: trivial — a few short SSH handshakes per
minute, <100 MB RAM, negligible CPU, and (after dedup) typically zero-to-one
observation rows per node per state change plus one hourly heartbeat row.

## Database schema (`infra_monitoring`, separate from registry)

| Table | Purpose |
|---|---|
| `node_health_latest` | One row per node: health/ssh/runtime/provider states, failure category+detail, consecutive counters, metrics jsonb, `observed_at`, `last_success_at` |
| `health_observations` | Timestamped rows only when (health, ssh, runtime, failure category) changes, plus hourly heartbeat — repeated identical results are not stored forever |
| `health_state_events` | Health transitions (from → to, source, time) |

Runtime role `infra_monitoring_runtime`: `SELECT, INSERT, UPDATE` only — no
DELETE, no ownership, no access to `infra_registry`/`infra_control`/
`infra_secrets`. Retention: dedup keeps growth small; prune old observations
as an owner/operator action, e.g.
`DELETE FROM infra_monitoring.health_observations WHERE observed_at < now() - interval '90 days'`
(an automated retention job belongs to a later phase).

Setup:

```bash
make monitoring-migrate   # owner creds, db/monitoring_migrations/
make monitoring-role      # creates role + secrets/neon-monitoring.env (0600)
```

## CLI

```bash
python3 scripts/infra.py monitor status                 # summary; stale => displayHealth UNKNOWN
python3 scripts/infra.py monitor nodes                  # latest per node
python3 scripts/infra.py monitor node <name> --limit 20 # latest + recent observations
python3 scripts/infra.py monitor events --limit 50      # state-change events
python3 scripts/infra.py monitor check --node <name>    # on-demand; sleeping/disabled/maintenance never probed
python3 scripts/infra.py monitor check --node <name> --os --runtime
python3 scripts/infra.py monitor run --active-controller [--once] [--provider-state]
make monitor-status
```

Staleness: a latest row older than `stale_after` (default 900 s) is reported
with `stale: true` and `displayHealth: UNKNOWN` — stale data is never
presented as current healthy status. Inspect staleness any time via
`monitor status`/`nodes` (`observed_at` + `stale` fields per node).

## Startup / shutdown / failure modes

- Start (Runner A): `python3 scripts/infra.py monitor run --active-controller`
  (foreground; Ctrl-C stops cleanly — in-flight probes end at their timeout).
- DB write failure mid-cycle: warning to stderr, that cycle's batch is
  dropped, loop continues and retries next cycle (bounded by backoff).
- Registry DB unreachable: cycle aborts with an error before probing
  (targets unknown ⇒ nothing is probed).
- SSH binary/key missing: per-node `config_error` classified `SUSPECT`, no retries storm.

## Why no remediation in this phase

Observation must be trustworthy before automation acts on it — especially
with sleeping VMs, where naive probes both wake machines and misclassify
sleep as failure. Phase E (jobs/recovery policies) will consume these
observations/events under the execution lease; Phase G leadership will own
*whether* this loop runs on a given runner. Until then, health states are
advisory for the operator only.
