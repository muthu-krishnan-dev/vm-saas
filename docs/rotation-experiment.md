# Fleet Rotation & Activity-Persistence Experiment (2026-12-12)

Controlled experiment (not a production availability guarantee): can
lightweight internal CPU/memory activity prevent InstaBox inactivity
auto-pause (~30 min), and can controller leadership rotate across eligible
VMs every randomised 2–3 h without waking the whole fleet?

**Status of evidence — read this first:**

- **Simulation:** implemented and tested (unit + disposable-PostgreSQL
  integration). Simulation passing proves the *logic*, never provider
  behaviour.
- **Real VM activity behaviour:** **validated negatively at one load
  level (2026-12-12):** internal activity at 2% CPU + 64 MiB did **not**
  prevent auto-pause (guest monotonic froze ~18 min from ~T+31 min).
  Full record: `docs/activity-trial-warm-brook-2026-12-12.md`. Higher
  loads remain untested.
- **Real multi-VM rotation:** **not validated.** Phase D (§7) requires a
  separate explicit operator approval and has not been run.
- Migration `db/control_migrations/002_rotation.sql` is **not applied to
  live Neon**. Apply only via the operator-approved `make recovery-migrate`
  (applies all `infra_control` migrations in order). Until then, persisted
  rotation CLI commands (`status/history/run --execute`) will fail on the
  missing tables — by design, fail-closed rather than invented fallbacks.

Related docs: `docs/monitoring.md`, `docs/fleet-monitoring-readiness.md`,
`docs/wake-validation-runbook.md`, `docs/leadership.md`.

## 1. Wake policies — monitoring cannot wake the fleet

`monitor run` / `monitor check` gained `--wake-policy`:

| Policy | Monitor loop | One-shot `monitor check --node X` |
|---|---|---|
| `episode` (**default, unchanged legacy**) | Bounded wake episodes as before | May wake that node |
| `none` | Never wakes any VM | Never wakes |
| `manual` | Never wakes | Explicit check on a named node may wake it |
| `next_candidate` | Never wakes | Never wakes via monitor; rotation owns the single candidate wake |

Existing behaviour is preserved unless a policy is explicitly chosen;
`--no-wake` still wins over all of them. The monitor itself is otherwise
unchanged: routine awareness comes from persisted observations
(`monitor status/nodes` are DB-only reads), sleeping VMs are never
SSH-probed by classification, and rotation selection reads the latest
persisted row without probing.

Rotation has its own stricter policy (`--wake-policy NONE|NEXT_CANDIDATE|MANUAL`,
default **`NONE`**): only `NEXT_CANDIDATE` may wake, exactly one selected
candidate, exactly one bounded wake operation, under a global
`rotation-wake` execution lease so two handovers can never wake
concurrently. If that candidate cannot become ready, the handover aborts —
no second candidate is ever woken automatically. `MANUAL` means an
operator performs any wake themselves outside rotation.

## 2. Activity agent (`scripts/activity_agent.py`)

Standalone, foreground, stdlib-only; independent of controller, leadership
and Neon (no external APIs, no Docker). It either duty-cycles a busy loop
for `--cpu-percent` of **one core** and/or holds a page-touched
`--memory-mb` allocation, and reports *actual* consumption (process CPU
seconds, RSS/max-RSS) at exit and whenever `status` is queried.

Limits are hard caps: CPU 0–25 %, memory 0–512 MiB, duration 0–180 min
(3 h; `0` = until stopped). Library defaults are disabled (0/0 = zero
intentional consumption). Single instance (flock), SIGTERM/SIGINT-clean,
always releases memory and its state file. It is **never** started
automatically by the monitor or rotation code.

```bash
python3 scripts/infra.py activity run --dry-run --duration-minutes 120 --cpu-percent 2 --memory-mb 64
python3 scripts/infra.py activity run --duration-minutes 120 --cpu-percent 2 --memory-mb 64   # explicit foreground run
python3 scripts/infra.py activity status    # running pid, actual RSS/CPU seconds (same host only)
python3 scripts/infra.py activity stop      # SIGTERM + poll
```

`activity run` defaults (120 min / 2 % / 64 MiB) apply only because the
command itself is the explicit operator invocation; the underlying
defaults stay disabled. Start/stop events and consumption summaries print
as JSON lines (capture them into the journal/file for the experiment
record); the live state file is `state/activity-agent.json` on that host.

## 3. Rotation scheduler (`scripts/rotation.py`)

- Interval: each next handover is drawn uniformly from
  `--min-interval-seconds`..`--max-interval-seconds` (default 7200..10800)
  with an injectable RNG (`--schedule-seed` for reproducibility) and
  **persisted once** in `infra_control.rotation_state`; restarts never
  redraw it.
- States: `ACTIVE`, `HANDOVER_PENDING`, `CANDIDATE_PREPARING`,
  `CANDIDATE_READY`, `LEADERSHIP_TRANSFER`, `HANDOVER_FAILED`. An
  interrupted persisted state is recovered first on the next real run
  (finalise if a newer generation already leads, otherwise reacquire).
- Leadership is only ever the existing `controller` lease: rotation
  adopts/acquires via `ControllerLeadership`, releases under the current
  generation, and verifies a strictly greater generation held by another
  owner before recording success. Old generations stay fenced by the
  existing heartbeat/store rules. Rotation never creates or executes
  recovery jobs.
- Candidate = one node from the live registry, excluding (with reasons
  recorded): `vm_lin` (Runner B safety gate), deleted, the current
  controller, the local node, disabled, maintenance/non-operational
  lifecycle, scheduling-ineligible, not `controllerEligible`, missing the
  required capability (default `ANSIBLE_RUNNER` — no node carries a
  dedicated `CONTROLLER` capability yet; grant one via the registry model
  and pass `--required-capability CONTROLLER` to require it), incomplete
  SSH connection, and candidates in failure cooldown. Selection prefers
  the fewest past successful handovers and avoids an immediate repeat.
- Handover: due → select one candidate → readiness from latest persisted
  evidence (fresh `AVAILABLE`/`BUSY` = ready, **no wake**) → if not ready
  and policy allows, one bounded wake under the global wake mutex →
  re-check readiness → release leadership → wait for takeover by a new
  generation (default ≤120 s) → record. Any failure preserves or restores
  the existing leader and reschedules; nobody loops to a second candidate.

```bash
python3 scripts/infra.py rotation status     # schedule + leader + plan + session evidence (read-only)
python3 scripts/infra.py rotation plan --dry-run
python3 scripts/infra.py rotation candidate  # selected candidate preview + exclusion reasons
python3 scripts/infra.py rotation history
python3 scripts/infra.py rotation run --dry-run   # default: preview only, writes nothing
python3 scripts/infra.py rotation run --execute --wake-policy NEXT_CANDIDATE --current-node <this-node-id>
```

`rotation status` also reports `current_leader`, `leadership_generation`,
`next_rotation_time`, `selected_candidate`, `candidate_readiness`,
`wake_required`, and `monitoring_degraded` (no active leader or
`HANDOVER_FAILED`). Readiness reasons distinguish `ready`,
`sleeping_auto_paused`, `auto_paused_wake_in_progress`, `provider_stopped`
(abort — never wake-retried, whatever the policy), `ssh_auth_or_config_failure`,
`stale_evidence` and `health_<STATE>`. When the fleet monitor loop runs
alongside rotation experiments it must be started with
`--wake-policy next_candidate` (or `none`) so the loop itself never wakes
the fleet; the CLI default remains legacy `episode` for existing users.

Real execution is an operator tool for a maintenance window: it adopts the
running leader's session on this host, so the monitor loop on the old
controller will lose heartbeat and fail closed (existing rules) once the
transfer releases it — coordinate with the loop systemd unit
(`docs/fleet-monitoring-readiness.md` §5). The candidate host must be
running its own controller process to take over; rotation only verifies
that a new generation appeared and who holds it.

## 4. Observability & provider-session evidence

Persisted: schedule/state singleton, every handover outcome with
generations and wake flag (`rotation_handover_history`), candidate
counts. `rotation status` joins, per current/candidate node, only
existing evidence: latest health/SSH/provider state, observation time,
last successful SSH time, guest uptime if recorded in metrics, and the
leadership generation. Session-expiry estimates are reported as
**not evidenced** — the ~8 h session limit and cooldown behaviour remain
unvalidated, and internal activity is *not* assumed to affect them.
Provider-stopped (`provider_state=stopped` / gateway refusal) is always
distinguished from inactivity pause and is never wake-retried by rotation.

## 5. Phase B — single-VM live activity experiment (EXECUTED 2026-12-12: did not prevent pause)

Target: `warm_brook` only, on explicit operator approval. Critical
confound: **do not SSH-probe `warm_brook` from Runner A during the trial** —
an SSH attempt is itself activity and wakes/resumes a paused VM. Observe
passively via provider state (`instabox ls --json` from Runner A is a
read-only provider listing) and the agent's own local logs/status read at
the end.

1. Baseline (Runner A, passive + one check before starting):
   `monitor check warm_brook --os --runtime` (this resumes it if paused —
   that is the trial start line), record CPU/RAM/uptime/provider state.
2. Copy the agent to the VM and start it there (operator-run, bounded):
   `scp scripts/activity_agent.py warm_brook:/tmp/` then on the VM
   `python3 scripts/activity_agent.py run --duration-minutes 90 --cpu-percent 2 --memory-mb 64 > /tmp/activity.log 2>&1 &`
   (defaults are deliberately low; adjust only deliberately).
3. Poll provider state passively every ~5 min from Runner A
   (`instabox ls --json`, record `warm_brook` state+timestamps). Past
   ~35 min idle, "still running" is evidence activity prevented pause;
   "paused" ends the trial inconclusively for activity (or proves it
   insufficient at this load — record the load).
4. Stop: `activity stop` on the VM; confirm state file gone and summary
   logged (actual CPU/RSS). Then observe provider state passively: normal
   auto-pause should return within ~30 min (confirm passively; any SSH
   check ends the observation by resuming it — that resume is itself the
   timestamped endpoint).
5. Report: baseline, agent config + actual consumption, provider-state
   timeline, verdict (prevented / did-not-prevent / inconclusive), and
   whether pause returned after stop. One trial is one sample — repeat
   before generalising; vary one knob (CPU vs memory) at a time.

## 6. Phase C — rotation simulation (implemented, hardened 2026-12-13)

`tests/test_rotation.py` (36 tests: exclusion matrix incl. `vm_lin`,
deterministic seeded selection, repeat/least-used avoidance, cooldown,
2–3 h interval bounds, distinct readiness reasons incl. provider-stopped
abort-without-wake, plan states, wake-policy gates, one-wake-only across
the fleet, mutex-held abort, takeover-timeout leader restore,
interrupted-handover recovery both ways, leader preservation, DB-error
fail-closed, recovery-subsystem untouched, monitor wake-policy mapping)
and `tests/test_rotation_integration.py` (disposable PostgreSQL:
schedule persistence across stores, real lease handover with generation
increment + old-leader fencing, duplicate-controller refusal, history
persistence, failure preserves leader, wake-mutex exclusivity, DB-down
safety). Run gated with `INFRA_ROTATION_INTEGRATION_TEST=1` +
`INFRA_ROTATION_TEST_DATABASE_URL` (localhost only).

## 7. Phase D — multi-VM live rotation (EXECUTED 2026-12-13; record in `docs/rotation-live-trial-2026-12-13.md`)

Executed on explicit operator approval naming `brave_galaxy`, `quick_forest`,
`sleepy_crane`, `warm_brook`: migration 002 applied live, two seeded
handovers succeeded (`worker_mgmt → sleepy_crane` gen 1→2,
`sleepy_crane → quick_forest` gen 2→3, wake attempted under `NEXT_CANDIDATE`
each time), and Runner A leadership was then restored manually (gen 4,
`next_handover_at` preserved). Constraints honoured: one candidate at a
time, never `vm_lin`, no power-off/reboot/disruption, dry-run plans reviewed
before any `--execute`. Validated at lease level only — candidate side was a
temporary acquirer (existing leadership module), not a full monitor loop,
and both candidates were already awake; see the trial record's Limitations.
The procedure below remains the template for any future live run.

## 8. Limitations

- Candidate takeover needs a controller process actually running on the
  candidate host; rotation verifies the takeover but does not install or
  start anything remotely.
- Rotation wake is one bounded probe (`evaluate_node` once, persisted);
  episode retries belong to the candidate's own monitor loop once it leads.
- Activity "percent" is percent of one core; observed provider idle
  behaviour may key on network/SSH activity, disk, or timers this trial
  design must still discover.
- No retention job for rotation history (append-only, tiny rows), no loop
  integration of the scheduler (CLI/operator-driven for the experiment),
  and no GCP deployment. Nothing here is an availability guarantee.

## 9. Phase E-Live — real monitor standby handover (EXECUTED 2026-12-13)

Record: `docs/phase-e-live-monitoring-handover-2026-12-13.md`. The §8
limitation above ("candidate takeover needs a controller process actually
running on the candidate") was exercised live: the real `monitor run`
loop started on `sleepy_crane` with the new `--leadership-wait` standby
mode (polls the existing acquire; no work before held) and `--node`
single-node guard, took over via one pinned (`--candidate`, fail-closed)
rotation handover gen 5→6, wrote fresh `scheduler` observations with a
rolling heartbeat, then was SIGTERM-stopped (clean release) and Runner A
restored at gen 7. Loop ran `--no-wake` on one node for ~4 minutes —
fleet-wide behaviour under a remote leader remains simulation-covered.
