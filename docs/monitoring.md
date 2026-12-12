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
- **Management path ≠ VM availability** (real-VM finding, 2026-12-10/11): through
  the InstaBox gateway, iptables-DROP and sshd-stop both surface as SSH category
  `failed` (`machine unreachable`) while the guest stays alive. Repeated SSH
  failures alone therefore **never** escalate to `UNAVAILABLE`. Counters:
  `consecutive_failures` = consecutive non-`ok` probes (any category);
  `consecutive_timeouts` = consecutive `timeout`-category probes only.
- Auth/config failures → `SUSPECT` forever (actionable config issue, never sleep,
  never `UNAVAILABLE` — no evidence overrides this).
- Guest-alive independent evidence (e.g. passive Tailscale `Online`, opt-in
  `--tailscale-evidence`) caps **any** SSH failure at `SUSPECT` with detail
  recorded — the VM is up; only the SSH management path is broken.
- SSH timeout ×1–2 → `SUSPECT`; ×3+ on a wake-eligible, idle-pause-possible
  node → **auto-pause wake episode** (`AUTO_PAUSED` → `WAKE_PENDING`/`RESUMING`,
  see below) instead of terminal probable-sleep; with `--no-wake` ×3+ keeps the
  legacy `SLEEPING` probable-sleep (probing stops). Idle-pause impossible →
  `UNAVAILABLE` **only** with guest-offline independent evidence, otherwise
  `SUSPECT` (availability unproven).
- Refused/DNS/`failed` ×3+ → `UNAVAILABLE` only with guest-offline independent
  evidence **and** idle-pause impossible; with idle-pause possible it stays
  `SUSPECT` (pause vs failure indistinguishable). Provider state
  `failed`/`stopped` is independent evidence → `UNAVAILABLE` on a failed probe
  (unless guest-alive evidence contradicts it).
- Provider-stopped gateway refusal: when the InstaBox SSH gateway refuses with
  `administratively prohibited: machine ... is stopped`, the probe category is
  `provider_stopped` — the refusal itself is independent provider evidence →
  `UNAVAILABLE` even when idle-pause is possible (guest-alive evidence still
  caps it at `SUSPECT`). Recorded as `provider_state=stopped` with
  `metrics.provider_evidence=ssh_gateway_refused_stopped` so recovery policy
  sees the evidence source. Provider cooldown (`cooldownUntil`, parsed by
  `scripts/lifecycle.py`) is not a monitor input; during cooldown the provider
  state is `paused` → `SLEEPING`, never probed.
- **Auto-pause wake flow** (InstaBox auto-pauses inactive VMs; an SSH attempt
  resumes them — verified live; a powered-off VM instead refuses as
  `provider_stopped` above and is never woken): when timeouts reach the sleep
  threshold on a wake-eligible (enabled, scheduling-eligible, operational,
  non-local) idle-pause-possible node, the monitor opens a bounded wake
  episode — detection probe = attempt 1 (`AUTO_PAUSED`), further timeouts
  `WAKE_PENDING`, transient SSH responses mid-episode `RESUMING` — retrying
  every `--resume-timeout-seconds` (default 45) up to `--wake-max-attempts`
  (default 3). SSH success → `AVAILABLE` (+ OS/runtime checks) with
  `metrics.wake_outcome=resumed` and `resume_duration_seconds`. Exhaustion
  falls back to probable-`SLEEPING`/`SUSPECT` with `wake_outcome=wake_timeout|wake_exhausted`
  — wake timeouts alone **never** become `UNAVAILABLE` (evidence bar unchanged).
  Auth/config failures and guest-alive evidence abort the episode
  (`aborted_*`); `provider_stopped` aborts immediately with no retry loop.
  Attempts/timestamps/duration are recorded in `metrics` (`wake_attempts`,
  `wake_started_at`, `last_wake_attempt_at`, `wake_outcome`). Wake healths
  never create recovery jobs. Concurrent workers are excluded by a per-node
  execution lease (`wake:<node_id>`, existing lease table, `WakeLeaseGuard`;
  same-owner adopt, other-owner blocked without probing, episode TTL,
  fenced takeover) on top of the loop flock/leadership. Requires migration
  `002_wake_states.sql` (widens health/ssh CHECK constraints; also fixes
  persisting `ssh_state=provider_stopped`). Disable with `--no-wake`.
- Unknown provider/evidence state stays `UNKNOWN`/`SUSPECT` until a probe plus
  evidence says otherwise — uncertainty is never invented away.
- Local-controller node → `AVAILABLE`/`BUSY` by lifecycle, `ssh_state=not_applicable`.

Provider state is opt-in (`--provider-state`): read-only `instabox ls --json`
(existing pattern from `scripts/lifecycle.py`), mapped by InstaBox id/name
only when present; any failure leaves `unknown`. Guest-liveness evidence is
opt-in (`--tailscale-evidence`): passive `tailscale status --json` from the
controller (control-plane view — sends no traffic to VMs, never wakes them),
recorded as `metrics.guest_evidence` (`alive|offline`) and propagated into
Phase E job evidence. Partial coverage is therefore conservative by
construction. SSH probes are the only VM-directed network traffic the monitor
generates, and sleeping/excluded nodes generate none.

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
python3 scripts/infra.py monitor run --active-controller [--once] [--provider-state] [--leadership] [--no-wake] [--wake-max-attempts 3] [--resume-timeout-seconds 45] [--excluded-interval 300] [--stale-after 900]
make monitor-status
```

Multi-VM supervised operation on Runner A (fleet eligibility snapshot,
recommended soak intervals, systemd + external heartbeat watcher, operator
enable procedure): `docs/fleet-monitoring-readiness.md`. Fleet rotation &
activity-persistence experiment (wake policies incl. `none`/`manual`/
`next_candidate`, bounded activity agent, 2–3 h randomised controller
rotation; simulation tested, live phases not executed):
`docs/rotation-experiment.md`. Scheduler delays
are owned by `fleet_monitor.schedule_delay`: wake healths retry after the
resume window; a row whose wake episode exhausted (`wake_timeout`/
`wake_exhausted`) cools down for `excluded_interval × 4` (cap
`backoff_cap`) instead of re-entering a wake episode every excluded cycle.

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
- Audit hardening (Phase D Part 2): single-instance flock (`state/monitor.lock`)
  refuses a second loop; SIGTERM exits through the clean shutdown path;
  registry/fetch failures fail the cycle (warn + backoff + continue) instead
  of crashing the loop. `--no-probe` runs classify-only cycles with zero
  network traffic — used for the controlled soak, since an SSH probe cannot
  be guaranteed not to wake an idle-paused VM.

## Pause/resume behaviour (pausable controller sandbox)

The controller sandbox is itself an InstaBox VM and can be idle-paused for
hours (verified 2026-12-10/11, Part X of `phase-a-b-report.md`: an in-sandbox
scheduled wakeup due 18:20Z did not fire until the operator returned at
01:17Z). Required behaviour, now implemented in the loop:

- **While paused:** nothing runs; no observations are fabricated for the gap.
  Latest rows simply go stale (`displayHealth=UNKNOWN` after `stale_after`),
  never fake-healthy, so Phase E correctly creates no jobs from gap data.
- **On wake:** the loop detects the freeze between iterations
  (`fleet_monitor.loop_resume_gap`: wall-vs-monotonic drift for a true guest
  freeze, or a wall-clock stall beyond any legitimate cycle+sleep), logs
  `monitor: resume detected after ~Ns sandbox pause; running catch-up cycle`,
  clears due-times, and runs one immediate full cycle with
  `source=scheduler_catchup` in Neon — then resumes normal jittered/backed-off
  scheduling from that point. No backfill, no burst beyond the existing
  bounded `max_workers`, single-instance flock still held throughout.
- **Verified live** by SIGSTOP/SIGCONT freeze test (100s freeze → resume log →
  immediate 6-node catch-up cycle → clean continue/shutdown) plus unit tests
  (`ResumeGapTests`); note SIGSTOP alone does not freeze the monotonic clock,
  hence the stall criterion in addition to drift.
- **Later phase (not yet implemented):** an *external* ping/heartbeat check
  from the Phase G GCP coordinator **on the controller VM only** (Runner A,
  later Runner B after failover) — the coordinator does not ping the fleet
  VMs; fleet monitoring stays delegated to the controller, which reports via
  Neon (`infra_monitoring`). If the controller heartbeat stops beyond a
  threshold, the coordinator marks it paused/unknown, may wake it or fail
  leadership over after lease expiry, and the resumed sandbox must then
  re-validate its leadership before probing (avoid split-brain double
  monitoring). Until then, `--active-controller` remains a manual,
  single-operator assertion.

## Operational validation (Phase D Part 2, 2026-12-10)

Controlled `--no-probe` soak on Runner A (`--ssh-interval 15`): ~124 cycles
over ~10.5 minutes, 6 targets (1 local, 1 disabled-skipped, 4 remote
classify-only `UNKNOWN`), **0 probes attempted, 0 DB write failures**, first
cycle 6 observations + 4 events then **zero** further observations/events
(dedup verified live), ~47 MB RSS / ~0.3% CPU, second-instance start refused
by the lock, graceful SIGTERM shutdown. The continuous loop is safe to run
with default intervals; a supervised longer soak (24–72 h) is recommended
before Phase E, and real SSH probing should only be enabled once provider
state or operator approval makes waking a sleeping VM avoidable.

## Why no remediation in this phase

Observation must be trustworthy before automation acts on it — especially
with sleeping VMs, where naive probes both wake machines and misclassify
sleep as failure. Phase E (jobs/recovery policies) will consume these
observations/events under the execution lease; Phase G leadership will own
*whether* this loop runs on a given runner. Until then, health states are
advisory for the operator only.
