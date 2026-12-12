# Fleet Monitoring Readiness — Multi-VM Supervised Operation (2026-12-12)

DB-only readiness inspection for running the existing monitor loop supervised
on Runner A (`worker_mgmt`) over the whole fleet. **No VM was contacted, no
live data was written, no process was started, and no registry state was
changed for this inspection.** Companion docs: `docs/monitoring.md`
(classifier/wake/scheduler design), `docs/wake-validation-runbook.md` (live
single-node wake validation, PASS 2026-12-12), `docs/leadership.md`,
`docs/COMPLETE-PROJECT-REPORT.md` §15–16.

## Verdict

**READY for an operator-approved, supervised soak loop on Runner A, with the
configuration in §3. No code blocker remains.** Migration 002 is applied
live (verified below), the fleet/eligibility picture is clean except the
known, benign `vm_lin` inconsistency (§2), and the one scheduler gap found
(post-wake-exhaustion re-probe cadence) is fixed in this change (§4).

Explicitly **not** approved by this document, and not done:

- deploying to GCP (deferred — see §5);
- starting any monitor/leadership process (operator runs §6);
- contacting or changing `vm_lin`, or resolving its inconsistency (§2);
- pushing to origin.

## 1. Fleet inspection (DB-only, 2026-12-12)

Sources: `infra_registry.infrastructure_nodes` + `node_connections`,
`infra_monitoring.node_health_latest`/`health_observations`,
`infra_control.execution_leases`/`recovery_jobs`, live
`infra_monitoring.schema_migrations`. All reads; nothing probed.

### 1.1 Eligible vs excluded nodes

| Node | Registry state | Monitoring disposition | Reason |
|---|---|---|---|
| `brave_galaxy` | `REGISTERED`, enabled, scheduling-eligible, no maintenance | **Eligible — probed** | SSH connection complete (`ssh.instabox.sh:2222`, user + key ref present), `provider=instabox`, `idle_pause_possible=true`, `always_on_required=false` |
| `quick_forest` | same | **Eligible — probed** | same |
| `sleepy_crane` | same | **Eligible — probed** | same |
| `warm_brook` | same | **Eligible — probed** | same; live wake validation PASS 2026-12-12 (`docs/wake-validation-runbook.md` test record) |
| `worker_mgmt` | `REGISTERED`, enabled, scheduling-eligible | **Excluded — local** | Runner A itself: `ansible_connection=local`, no key ref; classify-only `AVAILABLE`/`not_applicable`, never SSH-probed, never woken |
| `vm_lin` | `lifecycle_state=DISABLED` with `enabled=true`, `scheduling_eligible=true` | **Excluded — disabled** | Lifecycle `DISABLED` wins in every gate (`classify`, eligibility, recovery policy, wake): latest row `DISABLED`/`skipped`, classify-only, **never probed or woken**. See §2 — do not touch without an operator decision |

Deleted nodes: none. Desired-state columns are `NULL` (meaning "no pending
desired state") for every node except `vm_lin` (§2).

### 1.2 Latest monitoring state at inspection

| Node | Latest health (stored) | Observed at | Note |
|---|---|---|---|
| `brave_galaxy`, `quick_forest`, `sleepy_crane` | `UNKNOWN` | 2026-12-11T03:58Z | classify-only rows from 2026-12-11; long stale ⇒ display `UNKNOWN` (never fake-healthy) |
| `warm_brook` | `AVAILABLE`/`ok`, runtime `ok` (Docker 29.8.2) | 2026-12-12T06:02:19Z | wake-validation verification row (obs 36); counters 0/0; stale by inspection time, will re-probe on loop start |
| `worker_mgmt` | `AVAILABLE`/`not_applicable` | 2026-12-11T03:58Z | local classification |
| `vm_lin` | `DISABLED`/`skipped` | 2026-12-11T03:58Z | excluded |

### 1.3 Leases, jobs, migrations, processes

- **Leases:** no `controller` lease rows and no `wake:*` leases exist. The
  lease table holds only historical/expired test scopes; the single row
  still marked `active` (`cross3-…`, 2026-12-09) expired long ago and is
  **effectively inactive** (expiry is authoritative). Nothing blocks a
  fresh leadership acquire.
- **Recovery jobs:** none (`infra_control.recovery_jobs` empty). The loop
  never creates jobs itself in any case — job creation is the separate,
  manual `recovery evaluate` step, and wake/sleep states never qualify.
- **Migrations:** live `infra_monitoring.schema_migrations` records
  `001_monitoring_core.sql` (`2479f7195104…`) and `002_wake_states.sql`
  (`d9635a48320b…`, applied 2026-12-12T06:00:52Z). CHECK constraints
  verified widened (health includes `AUTO_PAUSED/WAKE_PENDING/RESUMING`;
  ssh includes `provider_stopped`). **The wake-enabled loop may run.**
- **Processes:** no `monitor run`/leadership process running;
  `state/monitor.lock` exists but is unlocked (flock is held only by a live
  process; the file's presence means nothing).

## 2. `vm_lin` inconsistency — known, benign, operator-owned

Current row: `lifecycle_state=DISABLED`, but `enabled=true`,
`scheduling_eligible=true`, `controller_eligible=true`, desired state
`desired_lifecycle_state=DISABLED`, `desired_enabled=true`,
`desired_scheduling_eligible=NULL`, plus a complete SSH connection.

History (read-only): desired-state disable applied 2026-12-09T13:39:21Z
(`AVAILABLE -> DISABLED` in `node_state_history`); at 13:45:05Z only
`desired_scheduling_eligible` was cleared, leaving the
`enabled`/`schedulingEligible` columns true.

Why it is safe to leave alone: every consumer gates on lifecycle first —
`classify()` returns `DISABLED`/`skipped` before any probe or wake logic,
scheduling eligibility requires operational lifecycle, and recovery policy
requires enabled+eligible+operational. `vm_lin` is therefore classify-only
in the loop and can never be probed, woken, scheduled, or recovered while
`DISABLED`. It becomes an issue only if an operator later restores its
lifecycle to an operational state without also deciding `enabled`/
`schedulingEligible` — at that point both should be set deliberately in the
same change. **This readiness work does not modify `vm_lin` in any way.**

## 3. Recommended initial supervised configuration (Runner A soak)

Deliberately gentler than code defaults: frequent SSH probes keep VMs awake
(an SSH attempt resets the InstaBox idle-pause clock — the live wake test
resumed `warm_brook` on the first attempt after ≥35 min idle), so the
default 120 s SSH interval would effectively pin every monitored VM awake
and defeat idle auto-pause. Trade-off: longer intervals delay detection —
see the latency note below.

```bash
python3 scripts/infra.py monitor run --active-controller --leadership \
  --ssh-interval 300 --os-interval 600 --runtime-interval 600 \
  --excluded-interval 300 --stale-after 900 --max-workers 2 \
  --provider-state \
  --wake-max-attempts 3 --resume-timeout-seconds 45
# wake stays ON (default; no --no-wake), tailscale evidence OFF initially
```

| Setting | Code default | Soak value | Rationale |
|---|---|---|---|
| `--ssh-interval` | 120 | **300** | Halves idle-pause defeat; still ≥4 probes/hour/node |
| `--os-interval` / `--runtime-interval` | 300 / 300 | **600 / 600** | OS/Docker detail is slower-moving; only fetched after SSH ok |
| `--excluded-interval` | 300 | 300 (now CLI-wired, §4) | Classify-only refresh for excluded/sleeping nodes; zero network |
| `--stale-after` | 900 | 900 (now CLI-wired, §4) | Older latest rows display `UNKNOWN`, never healthy |
| `--max-workers` | 4 | **2** | Fleet is 6 nodes; 2 bounds gateway/SSH bursts during catch-up cycles |
| `--leadership` | off | **on** | Fail-closed DB leadership (TTL 300 s, heartbeat per loop iteration); loop refuses to write without it and exits if reacquire fails |
| `--provider-state` | off | **on** | Read-only `instabox ls --json` each cycle; any failure degrades to `unknown` evidence, never blocks. Requires the `instabox` CLI + auth on Runner A — verify in §6 pre-checks |
| `--tailscale-evidence` | off | **off initially** | Passive and safe, but adds a moving part; enable after the soak baseline is clean, one variable at a time |
| wake (`--wake-max-attempts` / `--resume-timeout-seconds`) | 3 / 45 | 3 / 45 | Bounded episode (≤195 s lease TTL); live-validated resume path |

**Detection-latency honesty:** failure backoff dominates the timeout
ladder. At soak intervals, after a VM auto-pauses, the first failed probe
lands within ~300 s, the next after ~600 s (×2 backoff), the third after
~1200 s (×4) — so a wake episode typically opens ~30 min after pause onset
(at code defaults ~12 min), then retries at +45 s. If faster wake detection
matters more than idle-pause savings, lower `--ssh-interval` (e.g. 180)
before touching the backoff policy.

## 4. Scheduler gap fixed in this change

**Gap:** after a wake episode exhausted its attempts, the row landed in
probable-`SLEEPING` (`wake_timeout`) or `SUSPECT` (`wake_exhausted`) and was
scheduled at the plain excluded interval (300 s). The next probe still saw
`consecutive_timeouts ≥ threshold`, immediately opened a fresh episode, and
the cycle repeated indefinitely — 3 SSH wake attempts every ~6.5 min against
a VM that had already declined to resume, indefinitely defeating its idle
pause and hammering the gateway.

**Fix (code + tests, no behaviour change for any other state):**

- New pure helper `fleet_monitor.schedule_delay(row, config, rng)` now owns
  the loop's per-node delay decision (`scripts/infra.py` calls it; the
  inline ladder is gone). Wake healths → resume window; `wake_timeout`/
  `wake_exhausted` outcomes → cooldown of `excluded_interval × 4` capped at
  `backoff_cap` (1200 s at soak values, ±20% jitter); excluded/sleeping →
  excluded interval; other failures → exponential SSH backoff.
- `--excluded-interval` and `--stale-after` are now wired through
  `_monitor_config` as `monitor run` flags (previously code-only constants;
  defaults unchanged).
- `ScheduleDelayTests` (7 tests) cover wake-window delays, the ×4 cooldown
  for both exhaustion outcomes in both landing healths, the backoff-cap
  ceiling, JSON-string metrics, and unchanged behaviour for plain
  sleeping/excluded/ok/failing rows.

**Residual limitation (accepted, documented):** the cooldown stretches each
repeat cycle but does not permanently suppress re-episodes — after the
cooldown the next probe can still open a new bounded (≤3-attempt) episode.
That is intentional: a VM resumed externally is then detected promptly, and
the cost is bounded at 3 attempts per ~20 min for a persistently
non-resuming node. Permanent suppression would require persisting
exhaustion memory in the classifier and risks masking a real recovery.

## 5. Supervision — recommendation

**Run the loop on Runner A under systemd. Do not deploy to GCP yet.**

Rationale: the loop needs local SSH keys, `known_hosts`, the `instabox` CLI
and Tailscale state of the controller host; leadership + flock already make
duplicate starts fail closed; and the GCP coordinator remains a design
(`docs/future-gcp-coordinator.md`) whose first job would only be watching
the controller — it cannot replace the loop. Revisit GCP once the soak has
produced a clean multi-day baseline.

What systemd does and does not solve:

- **Does:** restart the loop on crash/exit (`Restart=on-failure`), capture
  logs (`journalctl -u infra-monitor`), start on boot.
- **Does not:** prevent the Runner A sandbox itself from being idle-paused
  by InstaBox — nothing running inside the guest can. On resume, the loop's
  existing catch-up (`source=scheduler_catchup`, due-times cleared) and
  leadership heartbeat-fail → reacquire-under-new-generation handle it:
  no writes happen under a stale generation, and the pause gap simply shows
  as stale/`UNKNOWN`, never fabricated healthy.
- `scripts/ensure-running.sh` is **not** a supervisor: it is the Ansible
  preflight that wake/resume/starts remote sandboxes before connecting
  (exit 0/2/3). Do not wire it around the monitor loop.

**External heartbeat watcher (required companion):** systemd cannot report
"the controller sandbox is paused" from inside the paused sandbox. From the
operator's own machine (outside Runner A), a small periodic read-only check
against Neon:

- `SELECT max(observed_at) FROM infra_monitoring.node_health_latest` —
  alert if older than ~1800 s (2× `stale_after`): the loop has been down or
  the controller is paused.
- optionally corroborate with the `controller` lease row in
  `infra_control.execution_leases` (`expires_at > now()` = leader alive).

Alerting on staleness >1800 s while the loop is merely paused is expected
noise during long operator absences; the watcher distinguishes "loop dead"
from "sandbox paused" only by freshness, which is the honest signal
available. Runner-B failover remains manual (`docs/operations/manual-runner-failover.md`);
there is no automatic failover to build here.

### Example unit (operator installs; not deployed by this change)

```ini
# /etc/systemd/system/infra-monitor.service  (on Runner A only)
[Unit]
Description=Infra fleet monitor loop (Runner A, active controller)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/data/home/infra-management
EnvironmentFile=-/data/home/infra-management/secrets/neon-registry.env
EnvironmentFile=-/data/home/infra-management/secrets/neon-monitoring.env
EnvironmentFile=-/data/home/infra-management/secrets/neon-lease.env
ExecStart=/usr/bin/python3 scripts/infra.py monitor run --active-controller --leadership \
  --ssh-interval 300 --os-interval 600 --runtime-interval 600 \
  --excluded-interval 300 --stale-after 900 --max-workers 2 \
  --provider-state --wake-max-attempts 3 --resume-timeout-seconds 45
Restart=on-failure
RestartSec=30
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
```

`--leadership` + flock make a duplicate start fail closed (exit 2 / lock
refusal) rather than double-monitor; `Restart=on-failure` will retry a
genuine leadership loss too — acceptable for the soak, and visible in the
journal. Secrets load from the existing ignored env files; nothing secret
is added to the unit.

## 6. Operator enable procedure (Runner A)

### 6.0 Pre-checks (DB-only / local; expect the §1 picture)

```bash
set -a; . secrets/neon-registry.env; . secrets/neon-monitoring.env; . secrets/neon-lease.env; set +a
python3 scripts/infra.py monitor status          # vm_lin DISABLED; others stale UNKNOWN; warm_brook last-known AVAILABLE
python3 scripts/infra.py monitor nodes
python3 scripts/infra.py leadership status       # expect leader_active=false (no effective controller lease)
python3 scripts/infra.py recovery jobs           # expect 0 jobs
instabox ls --json >/dev/null && echo provider-cli-ok   # only needed because --provider-state is on
ps aux | grep -E "infra.py monitor|fleet_monitor" | grep -v grep   # expect nothing
```

Migration 002: already applied live (verified §1.3). Re-verify any time via
`infra_monitoring.schema_migrations`; do **not** re-apply blindly.

### 6.1 Classify-only trial (no network to any VM; ~2 min)

```bash
python3 scripts/infra.py monitor run --active-controller --leadership \
  --once --no-probe --ssh-interval 300 --excluded-interval 300 --stale-after 900
```

Expect: leadership acquired then released on exit; one cycle persisted for
all 6 targets; `vm_lin` `DISABLED`, `worker_mgmt` `AVAILABLE`/
`not_applicable`, remotes `UNKNOWN` (classify-only); **zero SSH probes**.
This proves DB writes, leadership, and exclusion handling end to end
without waking anything.

### 6.2 Supervised start

Install §5's unit, then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now infra-monitor
journalctl -u infra-monitor -f   # expect "controller leadership acquired" + cycles
```

First real cycle will probe the 4 eligible nodes. Expected first-probe
outcomes per node: `AVAILABLE` (still/again running — remember the probe
itself resumes an auto-paused VM), or the timeout ladder into a bounded
wake episode. `vm_lin`/`worker_mgmt` classify only. **No recovery job is
ever created by the loop**; job creation remains the separate manual
`recovery evaluate` step.

### 6.3 Verify (first hour, then daily during soak)

- `monitor status` fresh (not stale) for all probed nodes; counters sane.
- `leadership status` shows the Runner A identity; journal shows no
  repeated leadership loss.
- `recovery jobs` still empty unless an operator consciously runs evaluate.
- Heartbeat watcher (§5) reporting fresh `max(observed_at)`.
- Soak exit criteria (suggested): ≥72 h supervised with no unexplained
  `UNAVAILABLE`, no duplicate-episode storms (check `wake_outcome` frequency
  in latest rows), watcher quiet except explained sandbox pauses. Only then
  consider `--tailscale-evidence` or a GCP coordinator.

### 6.4 Stop / rollback

```bash
sudo systemctl stop infra-monitor     # SIGTERM -> clean loop exit, leadership released
python3 scripts/infra.py leadership status   # released, or expires within TTL 300 s
```

No other cleanup: observations are append-only history; wake leases
auto-release on episode close (orphans expire ≤195 s). Rolling back the
code change (§4) is a plain revert — it only changed scheduling delays and
added two CLI flags. Migration 002 stays applied (additive CHECKs; keeping
it is harmless and preferred).

### 6.5 Abort conditions during soak

Stop the unit and investigate if: a recovery job appears without an
operator running `recovery evaluate`; `vm_lin` is ever probed or leaves
`DISABLED`; leadership flaps repeatedly; a node cycles wake episodes more
often than the §4 cooldown allows; or `provider_state` enrichment errors
fill the journal (drop `--provider-state` first — evidence degrades to
`unknown`, probing continues safely).

## 7. Limitations carried into the soak

- Wake-episode entry keys on SSH `timeout` at the ×3 ladder; a paused VM
  surfacing only as gateway `failed` stays `SUSPECT` and is never woken
  (conservative by design, unchanged).
- Full `AUTO_PAUSED -> WAKE_PENDING -> RESUMING -> AVAILABLE` episode
  sequence is integration-tested, not yet observed live (the live test hit
  the immediate-resume path). The soak may observe it passively; do not
  force it.
- Whether SSH probes reset the idle-pause timer is assumed yes (consistent
  with all live evidence) — hence the gentle soak intervals. If a probed VM
  still auto-pauses between probes, episodes will show it in `wake_outcome`.
- Exact provider cooldown behaviour remains code-evidence only
  (`cooldownUntil` is a lifecycle field; during cooldown the provider state
  is `paused` → `SLEEPING`, never probed).
- Retention/pruning of old observations is still an operator action
  (`docs/monitoring.md` §Database schema); an automated job is a later phase.
- Nothing here approves push, GCP deployment, Runner B activation, or any
  `vm_lin` change.
