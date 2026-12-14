# Complete Project Report — Registry, Monitoring, Recovery, Leadership

**Purpose:** one self-contained file an operator or another agent can read to understand
everything that was built, monitored, tested, and verified in this repository — the
techniques used, every test and its result, bugs found, and what remains open.
Detailed history also lives in `docs/phase-a-b-report.md` (Parts I–X),
`docs/real-vm-validation-handoff.md` (§1–§16) and `docs/overnight-progress.md`;
this file consolidates them as of **2026-12-12**.

**How to use this file:** read §1–§3 for state, §4–§5 for what is monitored and how,
§6–§8 for all tests and results, §9–§11 for findings/limits/decisions. §12–§14 are
operational (constraints, reproduction, file map).

---

## 1. Repository and code state

- Repo: `/data/home/infra-management`, branch `development`, remote
  `origin=https://github.com/muthu-krishnan-dev/vm-saas.git`.
- HEAD `7b36e2b`; **9 local commits ahead of `origin/development`, nothing pushed**
  (push requires operator approval):
  `bda7018` Phase D2/E/H checkpoint · `c153fbe` leadership ·
  `b4b4492` provider-stopped + schedule --explain · `2ac6467` docs ·
  `07a5784` this report · `7b36e2b` auto-pause wake flow (§15).
  Earlier: `97a09df`, `666fbff`, `101a41a`, `168e407`.
- Working tree clean. Secrets (`secrets/*.env`, `secrets/ssh/`) and generated
  inventory (`inventory/generated/hosts.yml`) are gitignored/untracked — never commit.

### Database migrations (sha256 prefix)

| File | sha256… | Effect |
|---|---|---|
| `db/migrations/001_registry_core.sql` | `c5b35302e3ef` | `infra_registry` core tables |
| `db/migrations/002_fix_updated_at.sql` | `649a9d1491fa` | updated_at trigger fix |
| `db/migrations/003_desired_state.sql` | `ff8f27d026c4` | desired-vs-observed state |
| `db/monitoring_migrations/001_monitoring_core.sql` | `2479f7195104` | `node_health_latest`, `health_observations`, `health_state_events` |
| `db/monitoring_migrations/002_wake_states.sql` | `d9635a48320b` | Widens health/ssh CHECKs (+ wake states, +`provider_stopped` ssh_state); **applied live 2026-12-12** (§15) |
| `db/control_migrations/001_recovery_jobs.sql` | `21b6dea07bc1` | `infra_control.recovery_jobs` + active-job partial unique index |

### Neon schemas (live)

- `infra_registry` — fleet source of truth (nodes, desired state, outbox, history).
- `infra_monitoring` — latest health per node + deduped observations + state events.
  Runtime role: SELECT/INSERT/UPDATE only (no DELETE).
- `infra_control` — `recovery_jobs`, `execution_leases`, `execution_audit`.
- `infra_secrets` — untouched by monitoring/registry code paths.

## 2. What was built (by phase)

| Phase | Deliverable | Key files |
|---|---|---|
| A | Architecture audit, gap analysis, migration plan | `docs/phase-a-audit-report.md`, `docs/phase-a-b-report.md` Part I |
| B | Neon-backed registry CRUD, generated Ansible inventory, sync/freshness, desired-state | `scripts/infra_registry.py`, `scripts/infra_inventory.py`, `scripts/infra.py` (`node`, `inventory` cmds) |
| C | Membership/capabilities/policies folded into B (desired state, eligibility, `node schedule [--explain]`) | `scripts/infra_registry.py` |
| D | Sleeping-aware fleet monitoring: SSH/OS/runtime probes as separate checks, pure classifier, scheduler loop, flock single-instance, SIGTERM, sandbox-resume catch-up | `scripts/fleet_monitor.py`, `docs/monitoring.md` |
| E | Recovery policy (pure) + persistent job queue (dedup/cooldown, `FOR UPDATE SKIP LOCKED` claim) | `scripts/recovery_policy.py`, `scripts/recovery_jobs.py`, `docs/recovery.md` |
| F (partial) | Two-runner model documented; Runner B readiness pending operator decision | `docs/operations/` |
| G (partial) | Controller leadership over execution lease (DB election + fencing); GCP coordinator is design-only | `scripts/leadership.py`, `docs/leadership.md`, `docs/future-gcp-coordinator.md` |
| H (minimal) | Simulation-only executor: lease/leadership-fenced transitions, pre-action revalidation, NOOP action, verifier-gated success, bounded retries → manual intervention | `scripts/recovery_executor.py` |

Supporting: execution leases (`scripts/lease.py`), lifecycle planner constants read
(not invoked) from provider API shapes (`scripts/lifecycle.py`), inventory helpers
(`add_ssh_host.py`, `remove_ssh_host.py`, `ensure_inventory_fresh.py`).

## 3. Fleet

| Node | Role | Notes |
|---|---|---|
| `worker_mgmt` | Runner A / controller (this sandbox) | Never paused/stopped/woken as a target |
| `warm_brook` (`instabox-warm-brook-3886`) | Only VM ever disruption-tested | Docker 29.8.2, zero containers during tests |
| `quick_forest`, `brave_galaxy`, `sleepy_crane` | Remote candidates | Not probed (SSH probing could wake idle-paused VMs) |
| `vm_lin` | Runner B / standby | **Never contacted.** Unresolved inconsistency: lifecycle `DISABLED` but `enabled=true`, `schedulingEligible=true` — operator decision pending |

## 4. What is monitored, and how classification works

Monitor (`scripts/fleet_monitor.py`, CLI `infra.py monitor status|nodes|node|events|check|run`):

- **Three independent checks per node:** SSH reachability, OS metrics (only after SSH ok),
  Docker runtime (only after SSH ok). SSH failure alone never proves anything else.
- **Sleeping-aware:** lifecycle `SLEEPING`, provider `paused/sleeping/suspended`,
  probable-sleep (timeout ladder), `MAINTENANCE`, `DISABLED`, `UNKNOWN` and stale rows
  are never probed as failures and never create recovery jobs.
- **Evidence-gated `UNAVAILABLE`** (management path ≠ VM availability; learned live, §7):
  - Guest-alive evidence (passive Tailscale `Online`) caps any SSH failure at `SUSPECT`.
  - Auth/config failures are always `SUSPECT`.
  - `UNAVAILABLE` requires independent evidence: provider state `failed`/`stopped`,
    a provider-stopped SSH gateway refusal (below), or guest-`offline` evidence +
    repeated failures + idle-pause impossible.
  - SSH-only failures (gateway DROP, sshd stopped, unreachable) stay `SUSPECT`/`UNKNOWN`
    forever — by design, verified live.
- **`provider_stopped` category (Priority C):** gateway refusal
  `administratively prohibited: machine … is stopped; start it in the instabox dashboard`
  is itself provider evidence → `UNAVAILABLE`, recorded as `provider_state=stopped` +
  `metrics.provider_evidence=ssh_gateway_refused_stopped` (guest-alive still caps at SUSPECT).
- **Counters:** `consecutive_failures` (any non-ok category) vs `consecutive_timeouts`
  (timeout category only) — kept separate because gateway failures surface as `failed`.
- **Loop safety:** single-instance `flock` (`state/monitor.lock`), SIGTERM handler,
  per-cycle failure tolerance, `--no-probe` classify-only mode, `--active-controller`
  required, `INFRA_MONITOR_ROLE=standby` refuse.
- **Sandbox pause/resume:** wall-vs-monotonic drift + stall detection; on resume, log,
  clear schedules, run one catch-up cycle (`source=scheduler_catchup`), **no backfill**,
  no fabricated observations while paused (rows go stale → display `UNKNOWN`).
- **Provider state** is opt-in (`--provider-state`, read-only `instabox ls --json` pattern);
  under SSH-only operation it stays `unknown`. Cooldown (`cooldownUntil`) is a
  `lifecycle.py` field, not a provider state; during cooldown state is `paused` → `SLEEPING`.

### Recovery pipeline (Phases E+H)

`recovery_policy.py` (pure): job only for fresh (≤900 s) `UNAVAILABLE`, ≥3 consecutive
failures, enabled + scheduling-eligible + operational lifecycle, dedup + cooldown.
`recovery_jobs.py`: one active job per (node, type) via partial unique index; atomic
claim (`FOR UPDATE SKIP LOCKED`) records worker + generation + expiry; expired claims
return to PENDING. `recovery_executor.py` (simulation only): revalidates evidence
immediately before acting, fenced transitions on `(claimed_by, lease_generation)`,
NOOP action, verifier must confirm fresh `AVAILABLE`/`BUSY`, bounded retries →
`MANUAL_INTERVENTION_REQUIRED`. **No real recovery action exists; `--simulation` is mandatory.**

### Leadership (Priority A/G)

`scripts/leadership.py` wraps `lease.py` scope `controller`: DB-level single leader,
monotonic `generation`, fenced heartbeat, fail-closed on DB errors, `reacquire()` after
sandbox pause. `monitor run --leadership` heartbeats each iteration (exit 2 on loss);
`recovery claim/execute --leadership` fence jobs on the leadership generation
(adopt same-identity session / refuse other holder / acquire fresh). Two-layer fencing:
heartbeat gate stops zombie leaders; store fence catches post-reclaim acts.
Runner B becomes leader only by operator-started acquisition after lease expiry —
**no automatic failover**. `infra.py leadership status` is read-only.

## 5. Techniques used

1. **SSH-way probing** — bounded OpenSSH (`ConnectTimeout 10s`, BatchMode, pinned
   known_hosts, `secrets/ssh/automation_ed25519`) via `monitor check` and direct
   read-only SSH for workload inspection. SSH/OS/runtime collected as separate execs.
2. **Passive Tailscale observation** — `tailscale status --json` (`Online`, `LastSeen`)
   from Runner A only. No `tailscale ping` (would send traffic). Used as independent
   guest-liveness witness because SSH to an idle-paused VM *wakes* it and therefore
   cannot prove it stayed asleep. Known coarse/laggy (~30 s, occasional stale `LastSeen`).
3. **DB-only evaluation** — `monitor status|node`, `recovery evaluate` against Neon:
   zero VM contact; used after every live scenario.
4. **Reversible-by-construction disruptions** (`warm_brook` only, operator-approved):
   - Guest poweroff: `sudo systemctl poweroff` (passwordless sudo pre-verified).
   - iptables DROP with detached auto-revert sleeper armed *first*
     (`setsid bash -c 'sleep 300; sudo /usr/sbin/iptables -D INPUT -p tcp --dport 22 -j DROP'`),
     explicit `/usr/sbin/iptables` (guest PATH lacks sbin — caught by precheck before
     any rule was added), rule added in a second session.
   - sshd stop with detached delayed restart (`sleep 240; systemctl start ssh`), then `systemctl stop ssh`.
   - DROP flap cycles (×2) for counter-reset verification.
5. **Long idle watch** — touch nothing; poll passive Tailscale via scheduled wakeups;
   at most one SSH wake attempt after an offline transition.
6. **SIGSTOP freeze simulation** — `kill -STOP/-CONT` on the monitor loop to simulate a
   frozen controller (exposed that SIGSTOP does not freeze monotonic clock → stall criterion added).
7. **Disposable PostgreSQL testing** — docker `postgres:16-alpine` on `127.0.0.1:55432`,
   random `e2e_*` schemas, refused live schema names, localhost-only guard for the
   lease-hardcoded `infra_control` schema, schemas dropped + container removed after.
   Live Neon schemas never used as test schemas.
8. **Fake/probe injection units** — `FakeProber`, in-memory fake lease mirroring
   `lease.py` SQL semantics (one row/scope, monotonic generation, fenced renew).

## 6. Real-VM tests performed (all UTC, `warm_brook` only)

| Test | Technique | Result |
|---|---|---|
| A. Normal operation (2026-12-10T16:04:57Z) | `monitor check --os --runtime` + direct SSH | **PASS** — `AVAILABLE`, SSH ok, runtime ok, Docker 29.8.2, 0 containers, Tailscale Online |
| B. Idle pause ≤36 min watch | passive Tailscale only | **INCONCLUSIVE** — still Online at ~36 min; threshold not reached/window too short |
| C. Guest poweroff (16:46:02Z, approved) | `sudo systemctl poweroff` | **PASS as off-test** — Tailscale offline ~16:46:34Z; Neon stale→`UNKNOWN`; evaluate created 0 |
| D. Resume after poweroff | 1 SSH attempt, then dashboard start | **SSH wake REFUTED** — gateway: `administratively prohibited: machine … is stopped; start it in the instabox dashboard` (obs 12 `SUSPECT`); dashboard start → `AVAILABLE` 16:57:11Z (obs 13) |
| S1. iptables DROP/22, 300 s auto-revert | armed sleeper + rule | **PASS** — checks `SUSPECT`/`failed` ×3 (timeouts stayed 0), evaluate 0 jobs, auto-revert ~17:23:13Z, `AVAILABLE` 17:24:52Z |
| S2. sshd stop, 240 s delayed restart | armed restart + stop | **PASS** — `SUSPECT`/`failed` “machine unreachable” ×3, evaluate 0, `AVAILABLE` 17:32:28Z |
| S3. DROP flap ×2 (120 s) | repeat S1 | **PASS** — obs 18–21, counters reset cleanly each cycle |
| S4. Long idle watch | passive Tailscale; one belated SSH wake | **PASS** — `LastSeen` froze 18:11:55.1Z = 31m37s after last SSH (17:40:18Z) ⇒ ~30 min idle-pause; SSH wake 2026-12-11T01:19:19Z succeeded ~7 s; guest uptime 1:16 vs boot 16:55Z proves suspend-style pause. Scheduled wakeups never fired because the **controller sandbox itself idle-paused** (→ resume catch-up feature) |
| S1′. DROP re-validation (post classifier fix) | S1 + `--tailscale-evidence` | **PASS** — evidenced checks `SUSPECT` evidence=alive; unevidenced 4th check `SUSPECT` consec_fail=4; evaluate 0; revert → `AVAILABLE` 05:01:25Z |
| S2′. sshd-stop re-validation | S2 + evidence | **PASS** — `SUSPECT` evidence=alive; evaluate 0; restart → `AVAILABLE` 05:07:11Z |

**Phase E live result across all scenarios: 0 jobs created, every time, with correct
reasons** (stale / `SUSPECT, not UNAVAILABLE` / `vm_lin` excluded DISABLED). Live job
*creation* was proven only on disposable DB (§7) — honestly unreachable from SSH-only
evidence, which is the intended safety property.

### Verified-infrastructure conclusions

- Idle-pause after ~30 min SSH-visible inactivity: **verified** (once, S4).
- SSH wakes a self-paused VM (~7 s): **verified**.
- Guest `poweroff` ⇒ provider `stopped`; SSH cannot recover it; dashboard start required: **verified**.
- Guest suspend-to-RAM unavailable (`/sys/power/state=disk`, no `mem_sleep`, no `rtcwake`): **refuted**.
- Paused time excluded from guest uptime: **verified**.
- Exact idle threshold constant, provider 8 h max-run/cooldown durations: **uncertain**
  (policy default 480 min in `policy/vms.yml`; never triggered live, not read via provider CLI).
- Timers inside the controller sandbox do not fire while it is paused: **verified** (S4).

## 7. Automated tests — inventory and last results

Runner: `./tests/run_all.sh`. Last full run **2026-12-12: PASS all tests**
(unit/shell gates), and **PASS rc=0 with all disposable gates enabled**
(registry integration, recovery/executor E2E, leadership + wake integration;
container removed afterwards, live schemas untouched).

| File | Kind | Gate env | Tests | Last result |
|---|---|---|---|---|
| `tests/test_structure.sh` | shell | — | — | PASS |
| `tests/test_inventory.py` | script-style | — | — | PASS |
| `tests/test_add_ssh_host.py` | unit | — | 8 | PASS |
| `tests/test_infra_registry.py` | unit (fakes) | — | 35 | PASS |
| `tests/test_infra_inventory.py` | unit | — | 5 | PASS |
| `tests/test_remove_ssh_host.py` | unit | — | 8 | PASS |
| `tests/test_infra_sync_defaults.py` | unit | — | 10 | PASS |
| `tests/test_fleet_monitor.py` | unit (`FakeProber`) | — | 72 | PASS |
| `tests/test_recovery.py` | unit (policy + fake store) | — | 15 | PASS |
| `tests/test_recovery_executor.py` | unit | — | 12 | PASS |
| `tests/test_leadership.py` | unit (fake lease) | — | 17 | PASS |
| `tests/test_lease.py` | lease client (against lease env if present) | — | 4 | PASS |
| `tests/test_inventory_graph.sh`, `test_syntax.sh`, `test_runner_selection.sh`, `test_job_lock.sh` | shell | — | — | PASS |
| `tests/test_infra_registry_integration.py` | DB integration, random disposable schema | `INFRA_REGISTRY_INTEGRATION_TEST=1` + `NEON_REGISTRY_DATABASE_URL` | suite | PASS 2026-12-11 on disposable PG (first run ever; previously never executed) |
| `tests/test_recovery_e2e_integration.py` | E2E disposable schemas `e2e_reg/mon/ctl_*` | `INFRA_RECOVERY_E2E_TEST=1` | suite | PASS — exactly 1 job for eligible node, dedup/cooldown, guest-alive/stale/disabled/ineligible skips, claim + expired-claim recovery |
| `tests/test_recovery_executor_e2e_integration.py` | E2E disposable | `INFRA_RECOVERY_E2E_TEST=1` | suite | PASS — SUCCEEDED=3/FAILED=3 persisted (success, fencing, retry→manual, manual-action, verify-retry, stale-revalidation) |
| `tests/test_leadership_integration.py` | DB integration, disposable `infra_control` | `INFRA_LEADERSHIP_INTEGRATION_TEST=1` + `INFRA_LEADERSHIP_TEST_DATABASE_URL` (localhost only) | 19 checks | PASS — single leader, takeover gen 2, reclaim fencing, adopt/refuse, release→gen 3 |
| `tests/test_wake_integration.py` | DB integration, disposable monitoring+control schemas (001+002) | `INFRA_WAKE_INTEGRATION_TEST=1` + `INFRA_WAKE_TEST_DATABASE_URL` (localhost only) | 19 checks | PASS — persisted SUSPECT→AUTO_PAUSED→WAKE_PENDING→AVAILABLE, lease release, cross-worker block, provider-stopped persistence+reset, generation-2 fencing (§15) |

Notes on coverage highlights: monitor suite includes classification matrix, evidence-gating
(§13), provider-stopped (Priority C, +5), counters per category, resume-gap (drift + stall),
fencing/lock guards, store dedup. Registry suite includes `explain_ineligibility` (Priority D, +4).
Leadership CLI smoke (throwaway, 2026-12-11, disposable PG): `leadership status` →
`monitor run --leadership --once` acquires gen 1/releases → `recovery claim --leadership`
acquires+holds gen 2 → `execute --leadership` adopts gen 2 → other-identity claim refused rc=2. All passed.

**Gate commands (disposable only):**
```bash
docker run -d --rm --name infra-e2e-pg -e POSTGRES_PASSWORD=e2e -e POSTGRES_DB=e2edb \
  -p 127.0.0.1:55432:5432 postgres:16-alpine
DISP="postgresql://postgres:e2e@127.0.0.1:55432/e2edb"
INFRA_RECOVERY_E2E_TEST=1 INFRA_LEADERSHIP_INTEGRATION_TEST=1 INFRA_REGISTRY_INTEGRATION_TEST=1 INFRA_WAKE_INTEGRATION_TEST=1 \
INFRA_LEADERSHIP_TEST_DATABASE_URL="$DISP" INFRA_WAKE_TEST_DATABASE_URL="$DISP" NEON_REGISTRY_DATABASE_URL="$DISP" \
NEON_MONITORING_DATABASE_URL="$DISP" NEON_LEASE_DATABASE_URL="$DISP" ./tests/run_all.sh
docker stop infra-e2e-pg   # --rm removes it
```

## 8. Bugs found and fixed (each caught by a test above)

1. **Classifier timeout-ladder dead via gateway** (S1/S2 live): DROP/sshd-stop surface as
   `failed`, timeouts=0, so `UNAVAILABLE` escalation keyed on timeouts never fired — and
   docs claimed otherwise. Fixed evidence-gated (§13) instead of blindly escalating SSH failures.
2. **`RecoveryJobsStore` autocommit rollback** (recovery E2E): `autocommit=False` connections
   turned `conn.transaction()` into savepoints; CLI close rolled back inserted jobs
   (sequence advanced, 0 rows). Fixed `conn.autocommit=True` mirroring `MonitoringStore`.
   Invisible live because evaluate had always created 0 jobs.
3. **Guest PATH lacks sbin** (S1 arming): `$(command -v iptables)` sleeper would silently
   fail; caught by precheck, no rule added yet; re-armed with `/usr/sbin/iptables`.
4. **`recovery claim` ignored failed lease acquire** (Priority A wiring review):
   `int(lease["generation"])` on a failed acquire → KeyError path. Now structured error, rc=2.
5. **SIGSTOP does not freeze monotonic clock** (resume-gap live test): added stall criterion
   (wall gap > 90 s) alongside drift criterion; verified with 100 s SIGSTOP → catch-up cycle logged.
6. **Leadership integration expectation wrong** (Priority A): asserted store fence alone
   blocks an expired leader; actually expiry doesn't rewrite job rows — heartbeat gate stops
   the zombie, store fence bites after claim-expiry recovery + reclaim. Test corrected to
   encode the real two-layer contract (documented in `docs/leadership.md`).

## 9. Current state (as of 2026-12-11/12)

- Monitor loop **not running** (deliberate: fleet-wide SSH loop without provider-state-first
  gating would wake idle-paused VMs each cycle; in-sandbox scheduling is pause-prone).
- Recovery jobs table: **none live** (creation proven only on disposable DB). No job ever executed.
- `warm_brook` last verified `AVAILABLE` obs 34 (2026-12-11T05:07:11Z), counters 0; untouched
  since → self-paused again (single SSH wakes it, verified). A classify-only test row once
  overwrote latest (obs 28 `UNKNOWN`); restored with a real check (obs 30).
- Leadership code ready; **no leadership process started anywhere**. Runner B pull/verification pending.
- Fleet/Neon state unchanged by the overnight session except timestamps.

## 10. Limitations and open questions

- Single-VM live validation; Tailscale witness is coarse/laggy; idle threshold measured once.
- Exact ~8 h max-run/cooldown durations and live provider states under current credentials: not read
  (SSH-only constraint); only code-level constants verified.
- Registry integration suite ran only on disposable PG (2026-12-11) — never against live Neon (by design).
- Continuous monitoring supervision/retention undecided; provider-state-first probing undecided.
- **`vm_lin` inconsistency unresolved** (DISABLED vs enabled/scheduling-eligible) — operator decision.
- Phase H real actions + stopped-VM resume path: not designed/approved. GCP coordinator: design only.
- Open operator questions: approve push? `vm_lin` resolution + Runner B pull? Monitor supervision mode?
  Approved real recovery action set? (See handoff §12.)

## 11. Safety constraints honoured (binding for future agents)

- SSH/Tailscale only — **no InstaBox CLI/SDK for VM operations**; never pause/stop/reboot/wake
  Runner A (`worker_mgmt`) as a target; never contact/modify `vm_lin`.
- Only `warm_brook` was approved for disruption tests (completed); any new live disruption
  or fleet-wide probing needs explicit operator approval.
- No live-Neon lifecycle changes, destructive migrations, or production data deletion.
  Disposable PostgreSQL only for integration/E2E; remove containers/schemas afterwards.
- No automatic failover, no permanent services/loops, no credential changes without approval.
- SSH failure alone never authorizes destructive recovery; sleeping/disabled/stale/unknown never create jobs.
- Secrets and generated inventory stay untracked. Local commits at stable checkpoints; push only on approval.

## 12. Reproduction cheat-sheet (no secret values)

```bash
set -a; . secrets/neon-registry.env; . secrets/neon-monitoring.env; . secrets/neon-lease.env; set +a
python3 scripts/infra.py monitor check --node warm_brook --os --runtime            # Test A style
python3 scripts/infra.py monitor check --node warm_brook --tailscale-evidence      # + passive evidence
python3 scripts/infra.py monitor node warm_brook                                   # DB only
python3 scripts/infra.py monitor run --active-controller --once --no-probe         # classify-only, no VM traffic
python3 scripts/infra.py monitor run --active-controller --leadership              # leader loop (Runner A only)
python3 scripts/infra.py leadership status                                         # read-only
python3 scripts/infra.py recovery evaluate [--dry-run]                             # policy; creates jobs only on trustworthy UNAVAILABLE
python3 scripts/infra.py recovery claim --active-controller [--leadership]         # claim only; never execute real actions
python3 scripts/infra.py recovery execute --active-controller --simulation         # NOOP simulation only
python3 scripts/infra.py node schedule --explain                                   # eligibility + exclusion reasons
tailscale status --json | <filter HostName=instabox-warm-brook-3886>               # passive Online/LastSeen
./tests/run_all.sh                                                                 # full suite
```

## 13. File map

| Area | Files |
|---|---|
| CLI entrypoint | `scripts/infra.py` (`node`, `inventory`, `monitor`, `recovery`, `leadership`) |
| Registry/inventory | `scripts/infra_registry.py`, `scripts/infra_inventory.py`, `db/migrations/` |
| Monitoring | `scripts/fleet_monitor.py`, `db/monitoring_migrations/`, `docs/monitoring.md` |
| Recovery | `scripts/recovery_policy.py`, `scripts/recovery_jobs.py`, `scripts/recovery_executor.py`, `db/control_migrations/`, `docs/recovery.md` |
| Leases/leadership | `scripts/lease.py`, `scripts/leadership.py`, `docs/leadership.md`, `docs/operations/execution-leases.md` |
| Lifecycle (read-only constants) | `scripts/lifecycle.py` |
| Tests | `tests/test_*.py`, `tests/test_*.sh`, `tests/run_all.sh` |
| Reports/handoffs | `docs/phase-a-audit-report.md`, `docs/phase-a-b-report.md`, `docs/real-vm-validation-handoff.md`, `docs/overnight-progress.md`, this file |

## 14. Implemented/tested vs simulated vs approval-required

- **Implemented + tested:** registry/inventory/desired-state; sleeping-aware monitoring +
  evidence-gated classification (incl. `provider_stopped`); resume catch-up; recovery policy +
  queue + fencing; simulation executor; controller leadership; schedule --explain.
- **Simulated only:** Phase H execution (NOOP behind `--simulation`); GCP coordinator (design docs).
- **Approval-required:** push; starting monitor/leadership processes on Runner A/B; Runner B pull;
  `vm_lin` resolution; any live disruption or fleet probing; real recovery actions and stopped-VM
  resume path; monitor supervision/retention; exact live cooldown behaviour beyond code evidence.

**Exact next action (operator):** review `bda7018..HEAD`, decide `vm_lin`, approve push.
Then confirm migration `002_wake_states.sql` is applied before running any wake-enabled monitor loop (applied live 2026-12-12, §15).

## 15. Addendum 2026-12-12 — InstaBox auto-pause wake/recovery flow

Implemented and tested (no real VM contacted; disposable PG only; not pushed):

- **Flow** (`scripts/fleet_monitor.py`): timeouts ≥ sleep threshold (3) on a
  wake-eligible (enabled, scheduling-eligible, operational, non-local),
  idle-pause-possible node open a bounded wake episode instead of terminal
  probable-sleep: detection probe = attempt 1 → `AUTO_PAUSED`; further
  timeouts → `WAKE_PENDING`; transient SSH responses (`failed`/`refused`/`dns_failed`)
  mid-episode → `RESUMING`. Retries every `resume_timeout_seconds` (default 45,
  `--resume-timeout-seconds`) up to `wake_max_attempts` (default 3,
  `--wake-max-attempts`); `--no-wake` restores legacy probable-`SLEEPING`.
  Scheduler rechecks wake healths after the resume window (not failure backoff).
- **Outcomes distinguished** (recorded in latest-row `metrics`: `wake_attempts`,
  `wake_started_at`, `last_wake_attempt_at`, `wake_duration_seconds`):
  `resumed` (+`resume_duration_seconds`, → `AVAILABLE` + OS/runtime checks, never a
  recovery job) · still timing out at bound → probable-sleep/`SUSPECT` fallback with
  `wake_timeout`/`wake_exhausted` (never `UNAVAILABLE` from wake timeouts alone —
  evidence bar unchanged) · `provider_stopped` gateway refusal → `UNAVAILABLE`,
  episode aborted, **no retry loop** · auth/config → `SUSPECT`, episode aborted
  (`aborted_auth_failed`/`aborted_config_error`; auth never opens an episode) ·
  guest-alive evidence → `aborted_guest_alive`.
- **Concurrency:** per-node execution lease `wake:<node_id>` on the existing lease
  table via `WakeLeaseGuard` (no new tables): only the holder probes-to-wake;
  other-owner or fenced-out workers get a blocked row preserving state
  (`wake_outcome=blocked_concurrent`, zero SSH attempts); same-owner adopt+renew;
  episode TTL = attempts×resume_timeout+60 s; released when the episode closes.
  Layers on the existing loop flock + leadership fencing; wired into
  `monitor run` and `monitor check` (`--wake-db-url-env`).
- **Migration** `db/monitoring_migrations/002_wake_states.sql`: widens health CHECKs
  (+`AUTO_PAUSED`/`WAKE_PENDING`/`RESUMING`) and ssh CHECK (+`provider_stopped` —
  fixes a latent Priority C bug where persisting a provider-stopped row would
  violate the 001 constraint). Migration file only; **not applied to live Neon** —
  apply before running a wake-enabled loop.
- **Tests:** monitor unit suite 52→72 (+20 wake/guard tests incl. full
  paused→wake→available sequence, exhaustion, provider-stopped/auth/guest-alive
  aborts, blocked-concurrent, guard adopt/fencing/fail-closed), recovery policy
  14→15 (wake healths never create jobs), new disposable-PG integration
  `tests/test_wake_integration.py` (19 checks: persisted sequence
  SUSPECT→AUTO_PAUSED→WAKE_PENDING→AVAILABLE, lease release, cross-worker block,
  provider-stopped persistence + reset, generation-2 fencing takeover), gated by
  `INFRA_WAKE_INTEGRATION_TEST=1` + localhost `INFRA_WAKE_TEST_DATABASE_URL`.
  Existing probable-sleep tests updated to the new default (AUTO_PAUSED) with
  `--no-wake` legacy expectations retained. Also found during final gated
  verification: the registry integration suite's step 13 was pre-existingly
  broken (empty-host UPDATE rejected by `node_connections_host` CHECK; earlier
  "PASS" readings had masked the exit code through a pipe) — fixed to
  delete/re-insert the connection row; suite now passes with rc=0.
- **Limitations:** episode entry still keys on `timeout` category at threshold —
  a paused VM whose probes surface only as gateway `failed` (never `timeout`)
  stays `SUSPECT` without waking (conservative, by design); wake advances only
  when probing is allowed (`--no-probe` cycles reset episode counters like other
  counters); provider-known `paused` stays never-probed `SLEEPING` (lifecycle
  planner owns explicit wake); live behaviour not re-validated on a VM in this
  change (safety boundary) —   logic is covered by unit + disposable integration.
- **Readiness + live validation (2026-12-12):** DB-only inspection first (verdict
  READY conditional on migration approval; operator procedure in
  `docs/wake-validation-runbook.md`), then executed with operator approval:
  migration 002 applied live (06:00:52Z, constraints verified); wake check on the
  auto-paused `warm_brook` resumed it on the first SSH attempt (obs 35
  `AVAILABLE`, ~2 s), verification `--os --runtime` PASS (Docker 29.8.2) obs 36,
  **0 recovery jobs**, no other node probed. Immediate-resume path observed live;
  full episode sequence (`AUTO_PAUSED→WAKE_PENDING→RESUMING`) integration-tested
  but not forced live. `monitor check` also gained `--connect-timeout` (was run-only).

## 16. Addendum 2026-12-12 — multi-VM fleet monitoring readiness

DB-only fleet inspection (no VM contacted, no live writes, no processes
started; full detail `docs/fleet-monitoring-readiness.md`): 4 eligible
probed nodes (`brave_galaxy`, `quick_forest`, `sleepy_crane`, `warm_brook` —
all REGISTERED/enabled/scheduling-eligible, complete SSH connections,
`idle_pause_possible=true`); `worker_mgmt` excluded as local controller;
`vm_lin` excluded as `DISABLED` (known benign inconsistency:
`enabled`/`schedulingEligible` true under lifecycle `DISABLED`, untouched,
operator decision pending). No effective `controller`/`wake:*` leases, 0
recovery jobs, migration 002 verified applied live (2026-12-12T06:00:52Z).

- **Scheduler gap fixed:** pure `fleet_monitor.schedule_delay` now owns
  loop delays; post-wake-exhaustion rows (`wake_timeout`/`wake_exhausted`)
  cool down `excluded_interval × 4` (cap `backoff_cap`) instead of
  re-entering a wake episode every excluded cycle. `--excluded-interval`/
  `--stale-after` wired as `monitor run` flags. 7 new `ScheduleDelayTests`
  (monitor suite 79).
- **Recommended soak (operator-approved start, not started):** Runner A
  systemd loop, `--leadership` on, `--provider-state` on, tailscale evidence
  off initially, ssh 300 s / os+runtime 600 s / excluded 300 s /
  stale-after 900 s / max-workers 2, wake 3×45 s; external Neon-heartbeat
  watcher from the operator machine; GCP deferred. Procedure, example unit,
  verification and abort conditions: `docs/fleet-monitoring-readiness.md` §5–6.
- **Still approval-required:** starting the loop, push, `vm_lin` resolution,
  Runner B activation, GCP. Exact next action (operator): run §6.0–6.1
  pre-checks/classify-only trial, then decide on the supervised start.

## 17. Addendum 2026-12-12 — Runner A systemd deployment review

Deployment-correctness review of the §16 systemd proposal (no service
started, no VM contacted). Findings (verified on Runner A via transient
`systemd-run` probes): execution user is `user` (uid/gid 1000, home
`/data/home`) — the first-draft unit had no `User=` and would have run as
root, where `HOME` is unset and `import psycopg` fails (user site-packages
under `/data/home/.local`); as `user` all probes pass. Repo/secrets/SSH key/
known_hosts/state access is correct as `user` (0600/0700 perms). Python is
`/usr/bin/python3` 3.13.5; binaries resolve as `ssh=/usr/bin/ssh`,
`instabox=/usr/local/bin/instabox`, `tailscale=/usr/bin/tailscale`.
**InstaBox auth gap found:** the CLI authenticates only via the ambient
interactive `INSTABOX_API_KEY` (bare systemd env: `whoami`/`ls` rc=3); with
the key via `EnvironmentFile` under `User=user` both return rc=0. The unit
now requires an operator-provisioned least-privilege
`secrets/instabox-monitor.env` (`machines:read`, 0600) or dropping
`--provider-state`. Corrected unit in `docs/fleet-monitoring-readiness.md`
§5: explicit `User=/Group=`, empty `SupplementaryGroups=`, pinned
`HOME`/`PATH`, required env files, `ExecStartPre` file/import/binary
checks, `StartLimitBurst=12/600s` sized to outlast the ≤300 s leadership
TTL after SIGKILL, `TimeoutStopSec=90`, `KillMode=control-group` — systemd
single-PID + flock + leadership lease keep restarts duplicate-free.
Exact-environment preflight commands and log/stop/recovery operations are
documented there; extracted unit passes `systemd-analyze verify`.
**Readiness:** deployment-ready conditional on the operator provisioning
the scoped InstaBox key file; nothing started or pushed.

## 18. Addendum 2026-12-12 — fleet rotation & activity-persistence experiment

Implemented (simulation-tested only; **no VM contacted, no live migration, nothing pushed**; detail `docs/rotation-experiment.md`):

- **Wake policies:** `monitor run|check --wake-policy episode|none|manual|next_candidate` (default `episode` = legacy behaviour unchanged). Only `episode` wakes from the loop; rotation defaults to `NONE` and may wake at most one selected candidate once, under a global `rotation-wake` lease.
- **Activity agent** (`scripts/activity_agent.py`, `infra.py activity status|run|stop`): standalone bounded CPU (duty-cycled, % of one core) / memory workload with hard caps (25% / 512 MiB / 180 min), library defaults disabled, `--dry-run`, SIGTERM-clean, flock single-instance, reports actual CPU/RSS. Never auto-started by monitor/rotation.
- **Rotation** (`scripts/rotation.py`, `infra.py rotation status|plan|candidate|history|run`, dry-run default): randomised persisted 2–3 h schedule (seedable RNG, created once), registry-driven candidate selection (excludes disabled/maintenance/ineligible/non-controller/local/current/`vm_lin`, missing `ANSIBLE_RUNNER` default capability, incomplete SSH, cooldown; least-used, no immediate repeat), readiness from persisted evidence (fresh AVAILABLE/BUSY needs no wake), handover via existing `controller` lease generation fencing with restore-on-failure, interrupted-state recovery, full history. No recovery jobs touched.
- **Migration:** `db/control_migrations/002_rotation.sql` (rotation_state singleton + handover history). **Not applied live**; operator applies via `make recovery-migrate`.
- **Tests:** activity 12, rotation unit 28, gated disposable-PG rotation integration (schedule persistence, gen+1 takeover, old-leader fencing, duplicate refusal, mutex exclusivity, DB-down safety) wired into `run_all.sh`; full suite PASS (see commit).
- **Evidence separation:** activity-agent effect on InstaBox auto-pause **not validated on a real VM** (Phase B procedure in the doc, warm_brook only, not executed); multi-VM rotation **not validated live** (Phase D needs separate approval). Passing simulation establishes logic only.

## 19. Addendum 2026-12-12 — Phase B live activity trial on warm_brook: did NOT prevent auto-pause

Executed on warm_brook only (full record `docs/activity-trial-warm-brook-2026-12-12.md`): baseline `AVAILABLE` 16:37:23Z; activity agent 2% CPU (one core) + 64MiB from 16:37:57Z, no SSH during trial; guest `/proc/uptime` advanced only 1877.5s in 2972s wall (~1094s frozen, onset ≈17:09Z = T+31min, resumed by stop-SSH 17:27Z) — internal activity does not reset the inactivity timer at this load. Post-stop pause returned (onset ≈17:59:42Z). Tailscale `Online` stayed true through both freezes (unreliable signal here); provider `ls` under the Runner A key doesn't list warm_brook. Agent actuals: CPU 37.8s, RSS ~80.6MB, clean stop, VM files removed, 0 recovery jobs. Phase D live rotation still not executed and needs separate node-list approval. Nothing pushed.

## 20. Addendum 2026-12-13 — Phase C sleep-aware rotation hardening (simulation only)

Against the Phase C test matrix: readiness now distinguishes `provider_stopped` (abort, never wake-retried under any policy), `ssh_auth_or_config_failure`, `sleeping_auto_paused`, `auto_paused_wake_in_progress`; plan output adds `candidate_readiness`/`wake_required`; `rotation status` adds current leader/generation, next rotation time, selected candidate, and `monitoring_degraded`. New tests: provider-stopped no-wake (plan+execute), takeover-timeout leader restore, interrupted-handover recovery (finalised-success and restored-leader paths), at-most-one-wake across a 4-node fleet, recovery-subsystem untouched (rotation unit suite 36). Full gated suite PASS (disposable PG, container removed). Migration 002 still **not applied live**. **Real VM rotation remains NOT tested (NO)** — Phase C is implementation/simulation only per its live-operation restrictions; the earlier "real swarm test" prompt is superseded by that explicit restriction. Future live test needs separate approval with named nodes: apply migration, `rotation plan --dry-run`, review candidate, then `rotation run --execute --wake-policy NEXT_CANDIDATE --current-node <node>` with the loop on `--wake-policy next_candidate`.

## 21. Addendum 2026-12-13 — Phase D live multi-VM rotation executed and validated (lease level)

On explicit operator approval naming `brave_galaxy`, `quick_forest`, `sleepy_crane`, `warm_brook` (full record `docs/rotation-live-trial-2026-12-13.md`): migration 002 applied live via `make recovery-migrate`; a CLI parser bug (`--monitor-db-url-env` missing on rotation parsers) was found by the first live ensure, fixed with a regression test (rotation suite 37). Two executed handovers with forced due times (test control) and seeded selection: `worker_mgmt → sleepy_crane` gen 1→2 (06:22:24Z, seed 7) and `sleepy_crane → quick_forest` gen 2→3 (06:50:38Z, seed 9), both `wake_attempted=true` under `NEXT_CANDIDATE`, wake mutex released, 0 recovery jobs throughout. Candidate side was a temporary acquirer on the existing leadership module (not a full monitor loop), both candidates already awake — so takeover/fencing/history are proven live, leader workload and resume-from-suspended-pause are not re-proven here. Runner A restored manually gen 3→4 (history id 3, `worker_mgmt` is not SSH-candidate-selectable), `next_handover_at` preserved 09:32:14Z, candidate `~/rotationtest` dirs wiped on both VMs (only user-site `psycopg`/`pyyaml` libraries remain), `brave_galaxy`/`warm_brook` never contacted, `vm_lin` untouched. Default suite PASS; gated rotation integration PASS on disposable PG (container removed). Nothing pushed.

## 22. Addendum 2026-12-13 — Phase E-Live: first real monitoring handover executed and validated

One candidate only (`sleepy_crane`), Runner A start; `brave_galaxy`/`quick_forest`/`warm_brook`/`vm_lin` never contacted (their latest-row timestamps are byte-identical pre/post). Full record `docs/phase-e-live-monitoring-handover-2026-12-13.md`. Minimal enabling changes (this commit): `monitor run --leadership-wait` standby poll on the existing lease acquire (no cycle runs before acquisition; no-flag behaviour unchanged fail-closed), `monitor run --node` single-node scope guard, and rotation `--candidate` pin (`pinned_candidate`, fail-closed with no fallback — avoids least-used picking an unapproved VM, without editing live rotation state). Runner A re-acquired its expired leadership one-shot (gen 5), standby monitor (PID 10701) waited with zero DB writes, one pinned handover executed without SIGKILL: gen 5→6 at 12:31:44Z (history id 4, wake attempted), standby acquired gen 6 and the real loop wrote `scheduler` observations at 12:31:45Z/12:33:43Z plus a third deduped cycle (latest 12:35:56Z), heartbeat rolling. No simultaneous monitoring (single active generation at every instant; Runner A ran no loop). SIGTERM stopped the remote loop cleanly (lease released), Runner A restored at gen 7 with manual history id 5 and `next_handover_at` preserved 15:28:59Z; `~/phase-e` wiped from sleepy_crane (user-site psycopg/pyyaml remain). Bounds: loop ran `--node sleepy_crane --no-wake` (~4 min/3 cycles) — fleet-wide probing and wake episodes under a remote leader remain simulation-covered, not live-proven. Recovery jobs 0 throughout; no migrations; nothing pushed.

## 23. Addendum 2026-12-13 — continuous 24/7 rotation service implemented and running (first tick proven)

Operator-directed next step: always-one-leader continuous assessments until manual stop (full record `docs/continuous-rotation-service.md`). Changes (this commit): monitor `--leadership-wait` loss path now returns to standby (6 s delay lets the incoming standby win the released lease) instead of exiting; new `scripts/rotation_driver.py` (polls persisted state/lease every 30 s; only the leader-host driver executes the existing rotation CLI when due, `NEXT_CANDIDATE`, single-instance flock). Deployed `~/fleetmon/` (scripts, 0600 envs/SSH, deps) to all four eligible candidates; monitor+driver pairs started on all five hosts (fleet-wide loop, wake `episode` default; `vm_lin` classify-only as always). Runner A acquired gen 8; four standbys waited with zero writes. First deadline test-controlled to +90 s (Phase D precedent; all later ticks natural 2–3 h): at 13:46:17Z the Runner A driver unattendedly rotated `worker_mgmt → warm_brook` gen 8→9 (history id 6, wake not needed), warm_brook's real loop acquired and ran fleet cycles, Runner A's loop returned to standby. Verified: 10 processes alive, exactly one leader with rolling heartbeat, all latest rows fresh, recovery 0. Full suite PASS (incl. 7 new driver tests, rotation 40); gated rotation integration PASS on disposable PG (service unaffected). Processes are detached nohup (no systemd/auto-restart — restart/stop commands in the service doc); service left RUNNING per operator request. Nothing pushed.

## 24. Addendum 2026-12-13 — primary-only redesign: passive Tailscale monitoring, activity keeper, idle secondaries

Operator correction: the §23 version's fleet SSH probes (every ~2 min) reset every VM's idle timer, so all VMs would stay awake together, hit the ~8 h session maximum simultaneously, and enter cooldown with nobody awake to wake anyone. Service stopped everywhere and restarted primary-only (record `docs/continuous-rotation-service.md`): leader loop now `--no-probe --tailscale-evidence --no-wake` — classify-only from passive Tailscale control-plane presence (new classifier branch: alive→AVAILABLE, offline+idle-possible→SLEEPING, constraint-safe `ssh_state=skipped`; probed-mode semantics unchanged, fleet suite 81). New `activity_keeper.py` runs the bounded agent (10%/256 MiB/170 min) only on the leader host so the primary does not idle-pause mid-shift (empirical; Phase B light-load caveat documented). Standby cadences slowed (monitor startup poll 60 s, keeper 30 s, driver 60 s; rotation transfer timeout 300 s) so secondary guests can actually idle-pause. Restart churn (gens 10–14 failover-acquired during gaps) settled with Runner A leading gen 15, operator-synced persisted state (deadline preserved 15:47:23Z), activity agent only on Runner A, all other hosts standby-idle, recovery 0. First new-model rotation tick remains the persisted 15:47:23Z deadline. Nothing pushed.

## 25. Addendum 2026-12-13 — primary-only tick proofs: two races found/fixed, secondaries proven to pause

Tick 1 at the 15:47:23Z deadline failed (history id 7 `failed_leadership`): Tailscale-lag `AVAILABLE` evidence made paused brave look ready so no wake probe ran, and the ex-leader loop reacquired gen 16 inside 6 s, starving takeover until the 300 s timeout (abort rescheduled 17:57:24Z). Fixes (this commit): `rotation.readiness` treats `ssh_state=skipped` (Tailscale-only) rows as `tailscale_only_evidence` not-ready so shift change always wake-probes the candidate; ex-leader reacquire initial delay 6→90 s (beats the 60 s startup poll by design). Measured on sleepy_crane: monotonic advanced 1868 s vs 2125 s wall over an untouched 35-min window — secondaries freeze at the ~30 min idle threshold despite 30–60 s DB polls, so polling cadence does not defeat auto-pause. Tick 2 (deadline test-forced +120 s) succeeded 16:14:42Z (history id 8, gen 17→18, wake attempted on selected quick_forest) but brave's standby won the lease race; execute now persists the actual takeover holder as current (detail records selected vs actual; rotation tests 41). State aligned to brave_galaxy/gen 18, next deadline 18:32:11Z; keeper agent moved Runner A→brave; exactly one leader, recovery 0, all rows Tailscale-classified. Service left RUNNING. Nothing pushed.

## 26. Addendum 2026-12-14 — overnight fleet-wide freeze: root cause (outbound load does not reset idle timer) and leader self-SSH keepalive proven

Full record in `docs/continuous-rotation-service.md` (Overnight freeze section). Brave led gen 18 from 16:14:42Z and froze ~17:02–17:07Z despite its keeper agent running (pid 10619); all guest LastSeen clustered 17:07–17:09Z and Runner A's sandbox paused until 01:17Z. Conclusion: outbound DB polling + agent load do not reset the guest idle timer; only inbound SSH does (hairpin warm→self rc=0). Fixes: leader-only keeper self-SSH keepalive every 300 s (`--keepalive-seconds`, registry-resolved self-connection, Runner A proxied-local → disabled, standbys never SSH); monitor store reconnect on cycle failure (warm gen 21 had written zero observations on a dead post-thaw connection); prefix-insensitive rotation holder mapping (Runner A hostname vs `linux-workspace` instabox_name mis-recorded actual holder in history id 10). Deployed to all guests; brave took gen 23 at 01:41:05Z and, with last external SSH at 01:44:30Z, stayed leader renewing/cycling past the ~35 min milestone (02:03/02:12/02:21Z passive checks) until the 03:43:51Z tick executed unattended from brave's driver (history id 10, gen 23→24, wake attempted, 24× keepalive rc=0 in brave's keeper log); Runner A's standby won that takeover and leads gen 24, next tick 06:26:54Z. Tests: keeper 8, keeper+rotation 50, full suite and gated rotation integration PASS. Nothing pushed.
