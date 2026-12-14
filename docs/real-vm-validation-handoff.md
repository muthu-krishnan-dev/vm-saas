# Real-VM Monitoring Validation — Consolidated Handoff for Analysis

**Purpose:** single-file record of everything monitored, every test performed, the exact techniques used, and the results — so another agent/operator can analyse the work without reconstructing it from chat or multiple reports. Detailed phase history remains in `docs/phase-a-b-report.md` (Parts I–X); this file consolidates the real-VM validation segment (2026-12-10 → 2026-12-11, UTC).

**Hard constraints honoured throughout:** SSH/Tailscale only — **no InstaBox CLI/SDK commands were run** (operator instruction). `worker_mgmt` (Runner A) used as controller only, never paused/stopped/woken as a target. `vm_lin` (Runner B/standby) never contacted — it has an unresolved lifecycle inconsistency (`DISABLED` but `enabled=true`, `schedulingEligible=true`). Only **one** remote VM was ever disrupted at a time: `warm_brook`. No Ansible remediation executed. No recovery jobs claimed/executed manually. No commits/pushes.

---

## 1. Repository and code state

- Repo: `/data/home/infra-management`, branch `development`, HEAD `97a09df` (local ahead of remote by 3 commits: `101a41a` monitoring core, `666fbff` registry, `97a09df` docs). Push pending operator approval.
- All Phase D Part 2 / Phase E / validation work below is **uncommitted working-tree state**:
  - Modified: `Makefile`, `docs/monitoring.md`, `docs/phase-a-b-report.md`, `scripts/fleet_monitor.py`, `scripts/infra.py`, `tests/run_all.sh`, `tests/test_fleet_monitor.py`
  - Untracked/new: `db/control_migrations/001_recovery_jobs.sql`, `docs/recovery.md`, `scripts/recovery_executor.py`, `scripts/recovery_jobs.py`, `scripts/recovery_policy.py`, `tests/test_recovery.py`, `tests/test_recovery_e2e_integration.py`, `tests/test_recovery_executor.py`, `tests/test_recovery_executor_e2e_integration.py`, and this file.
- Full suite: `./tests/run_all.sh` → **PASS all tests** (re-run after the last change, 2026-12-11). Recovery disposable-schema E2E now runs under `INFRA_RECOVERY_E2E_TEST=1` (§14/§15, local disposable PostgreSQL); the registry DB integration suite (`INFRA_REGISTRY_INTEGRATION_TEST=1`) is still opt-in and not run this segment.
- Secrets (`secrets/*.env`, SSH keys) and generated inventory (`inventory/generated/`) verified gitignored/untracked. Inventory freshness: registry version 18, in-sync, 0 pending outbox.

### Fleet (registry ground truth)

| Node | Lifecycle | Role in this validation |
|---|---|---|
| `worker_mgmt` | REGISTERED | Runner A / controller (this sandbox, host `instabox-linux-workspace`) |
| `warm_brook` | REGISTERED | **Selected test target** (only VM disrupted) |
| `quick_forest`, `brave_galaxy`, `sleepy_crane` | REGISTERED | Not probed in this segment (avoid waking; no need) |
| `vm_lin` | DISABLED (+ inconsistent enabled/scheduling flags) | Runner B — never contacted |

Neon schemas: `infra_registry` (inventory source of truth), `infra_monitoring` (`node_health_latest`, `health_observations`, `health_state_events`), `infra_control` (`recovery_jobs`, execution leases). Monitoring runtime role has SELECT/INSERT/UPDATE only (DELETE denied).

## 2. Techniques used

### 2.1 SSH-way probing (primary channel)

- `monitor check --node warm_brook [--os --runtime]` via `scripts/infra.py` (loads `secrets/neon-registry.env` + `secrets/neon-monitoring.env`): bounded OpenSSH probe (`true`, ConnectTimeout 10s), optional OS metrics (`free`/`df`/`loadavg` parse) and Docker runtime (`docker version`) as separate execs. Results classified by the pure `classify()` in `scripts/fleet_monitor.py` and persisted to Neon (latest row + deduped observation + state-change event).
- Direct read-only SSH for workload checks: `ssh -p 2222 -i secrets/ssh/automation_ed25519 ibssh_eg5pfpqgnskg2tv65okadea54u@ssh.instabox.sh` (details from registry `node get warm_brook`; BatchMode, known_hosts pinned).

### 2.2 Passive Tailscale observation (independent off/sleep witness)

- `tailscale status --json` from Runner A, filtered to `HostName=instabox-warm-brook-3886`, reading `Online` + `LastSeen`. **No `tailscale ping`** (active traffic avoided) and no SSH while observing off/sleep states — because SSH to an idle-paused VM wakes it, SSH cannot prove a VM *stayed* asleep. Key limitation found: Tailscale `Online` is a coarse proxy (lag up to ~30s, `LastSeen` sometimes epoch/stale for online nodes).

### 2.3 DB-only reads and Phase E evaluation

- `monitor status` / `monitor node warm_brook`, `recovery status|jobs|evaluate` — Neon reads/writes only, zero VM contact. `recovery evaluate` applies the pure policy (`scripts/recovery_policy.py`): job only for fresh (≤900s) `UNAVAILABLE` with ≥3 consecutive failures on enabled/eligible/operational nodes; sleeping/probable-sleep, SUSPECT, UNKNOWN, stale, MAINTENANCE, DISABLED always excluded. Jobs queue: `infra_control.recovery_jobs`, one active job per (node,type) enforced by partial unique index; claiming is lease-guarded (`FOR UPDATE SKIP LOCKED`). **No real job was ever executed** (minimal simulation-only executor added later — see §15).

### 2.4 Disruption techniques (all reversible-by-construction, `warm_brook` only)

1. **Guest poweroff:** `sudo systemctl poweroff` via SSH (sudo verified passwordless first). Provider state becomes `stopped`.
2. **iptables DROP with detached auto-revert (Option 1):** arm first — `setsid bash -c 'sleep 300; sudo /usr/sbin/iptables -D INPUT -p tcp --dport 22 -j DROP' &` — **then** in a separate session `sudo /usr/sbin/iptables -A INPUT -p tcp --dport 22 -j DROP`. Lesson learned the hard way: the guest user `PATH` lacks sbin, so a first sleeper using `$(command -v iptables)` would have silently failed; caught by precheck, killed, re-armed with the explicit path **before** any rule was added. The sleeper survives SSH session death and guarantees self-recovery even if the operator/VM connection is lost.
3. **sshd stop with delayed restart:** arm `sleep 240; sudo systemctl start ssh` detached, then `sudo systemctl stop ssh`. (Tailscale SSH would also survive an sshd stop — different server — but was not needed.)
4. **Flap cycles:** repeated DROP→auto-revert→recover cycles to verify counter resets.
5. **SIGSTOP freeze simulation (for §6):** `kill -STOP`/`kill -CONT` on the monitor loop process to simulate a frozen controller without pausing the sandbox.

### 2.5 Long idle watch

Leave the VM completely untouched; poll **only** passive Tailscale at intervals (scheduled wakeups); at most one SSH wake attempt after an offline transition.

## 3. Tests performed and results (all UTC)

### Test A — Normal operation (`warm_brook`) — PASS
- 2026-12-10T16:04:57Z `monitor check --os --runtime` → `AVAILABLE`, SSH ok, runtime ok (Docker 29.8.2; RAM 478/7964 MB; root 34%). Persisted obs 11 + event.
- Direct SSH workload check: hostname `instabox-warm-brook-3886`, uptime 7h00, load 0.00, **zero Docker containers** → safe target. Tailscale Online=True corroborated.

### Test B — Automatic idle pause, first attempt — INCONCLUSIVE (≤36 min)
- Left untouched after last SSH 16:06:42Z; passive Tailscale still Online=True at 16:35Z and 16:42:40Z (~36 min). No transition captured; threshold not yet reached or timer only counts provider-visible activity.

### Test C — Intentional off via SSH `poweroff` (operator-approved) — PASS as off-test
- Precheck 16:42:47Z (sudo OK, still zero containers, uptime 7h32). `poweroff` issued 16:46:02Z → Tailscale Online=False detected **16:46:34Z** (~30s). Neon latest went stale → display `UNKNOWN` (correct, not failure). `recovery evaluate` → 0 jobs (stale).

### Test D — Resume after poweroff — SSH wake REFUTED; dashboard start PASS
- One SSH attempt 16:50:15Z refused by the gateway: `channel 0: open failed: administratively prohibited: machine ... is stopped; start it in the instabox dashboard` → `SUSPECT`/`failed`, obs 12 persisted. Tailscale stayed offline.
- Operator started VM from dashboard (~16:56Z). Tailscale Online=True 16:56:54Z; `monitor check --os --runtime` 16:57:11Z → `AVAILABLE`, counters 0/0, obs 13. No second SSH attempt was made against the stopped VM (gateway message was conclusive).
- **Conclusion:** `poweroff` = provider `stopped` = dashboard-only recovery. Wrong primitive for pause simulation — hence Option 1 below.

### S1 — iptables DROP 22 (300s auto-revert) — PASS
- Rule added 17:18:24Z. Tailscale Online=True throughout (guest alive; only SSH path down).
- Monitor checks ×3 (17:19:01/17:19:41/17:20:20Z): `SUSPECT`/`failed`, consec_fail 1→3, **consec_timeout stayed 0**. Evaluate → created 0 (`health is SUSPECT, not UNAVAILABLE`).
- Auto-revert fired ~17:23:13Z; check 17:24:52Z → `AVAILABLE`, counters reset (obs 15).

### S2 — sshd stop (240s delayed restart) — PASS
- Stopped 17:27:43Z; Tailscale Online=True. Checks ×3: `SUSPECT`/`failed`, detail `machine unreachable`, timeouts 0. Evaluate → 0 jobs, jobs table empty. Auto-restart → `AVAILABLE` 17:32:28Z (obs 17).

### S3 — DROP flap ×2 (120s auto-revert) — PASS
- Cycle 1: SUSPECT(17:35:12Z, obs 18) → AVAILABLE(17:37:42Z, obs 19). Cycle 2: SUSPECT(17:37:51Z, obs 20) → AVAILABLE(17:40:21Z, obs 21). Counters reset cleanly each cycle.

### S4 — Long idle watch — PASS (belated poll; see §5)
- Last SSH activity 17:40:18Z. Tailscale `LastSeen` froze at **18:11:55.1Z** = **31m37s** later → provider idle-pause. VM remained paused/offline ~7h.
- Belated single SSH wake attempt 2026-12-11T01:19:19Z → success in **~7s**, `AVAILABLE` (obs 22 01:19:22Z), full OS/runtime check `AVAILABLE` (obs 23 01:19:34Z, Docker 29.8.2, counters 0). Guest boot 2026-12-10T16:55Z with **uptime frozen at 1:16** — paused time excluded (CLOCK_BOOTTIME), proving suspend-style pause, not reboot. Tailscale Online=True after wake.
- **Idle-pause threshold ≈30 min of SSH-visible inactivity: VERIFIED. SSH-wakes-self-paused: VERIFIED.**

### Post-test restore checks
- After the §6 freeze test, classify-only (`--no-probe`) rows (e.g. obs 28 `UNKNOWN`) overwrote latest; restored truth with a real `monitor check --os --runtime` at 2026-12-11T03:58:49Z → `AVAILABLE` (obs 30, counters 0). Connection was fast (VM was awake or SSH-woke it).

## 4. Phase E live results

`recovery evaluate` was run against real data after every scenario. **Created jobs: 0, every time**, with correct reasons: `warm_brook` skipped as stale / `SUSPECT, not UNAVAILABLE` / `AVAILABLE, not UNAVAILABLE`; `vm_lin` skipped `excluded lifecycle/maintenance: DISABLED`; untouched fleet skipped as stale. `infra_control.recovery_jobs` remained empty; nothing claimed/executed.

This validates exclusions live but **not** job creation. Root cause is §7.

## 5. The observer-environment problem and pause/resume behaviour

The S4 polls (scheduled wakeups 18:20Z, ~19:00Z, ~19:40Z on 2026-12-10) **never fired**: the 18:20:44Z wakeup was still pending when the operator returned at 2026-12-11T01:17Z (cancelled then). Cause: the controller sandbox (`worker_mgmt`) is itself an InstaBox VM subject to the same idle-pause — **timers scheduled inside a paused sandbox cannot fire while it is paused**. Neon has no observations 17:40:21Z → 01:19:22Z; staleness correctly degraded display health to `UNKNOWN`.

**Implemented fix (monitor loop, `scripts/fleet_monitor.py` + `scripts/infra.py`):** on each iteration the loop compares wall vs monotonic deltas (`loop_resume_gap`):
- *Sandbox pause:* wall jumps, monotonic frozen → drift criterion.
- *Process stall (SIGSTOP-like):* both clocks advance but no iteration ran → stall criterion (wall gap > 90s; note a plain SIGSTOP does not freeze monotonic — the first live test exposed this and motivated the stall criterion).
- On detection: log `resume detected after ~Ns sandbox pause; running catch-up cycle`, clear due-times, run one immediate full cycle with `source=scheduler_catchup`, then resume normal jittered scheduling. **No backfill** for the paused gap; flock held throughout; no fake-healthy rows (stale→UNKNOWN while paused).
- Verified: 8 new unit tests (`ResumeGapTests`, 36 monitoring tests total) + full suite PASS + live SIGSTOP 100s freeze → resume log → immediate 6-node catch-up cycle → clean SIGTERM exit.

**Later-phase external check (operator-confirmed scope):** the Phase G GCP coordinator will ping/heartbeat **the controller VM only** (Runner A; Runner B only after failover) — *not* the fleet VMs. Fleet monitoring stays delegated to the controller and reported via Neon. If controller heartbeat stops beyond threshold: mark paused/unknown, wake it or fail leadership over after lease expiry; a resumed sandbox must re-validate leadership before probing (no split-brain).

## 6. Verified vs uncertain InstaBox behaviour

| Behaviour | Status | Evidence |
|---|---|---|
| Idle-pause after ~30 min inactivity | **Verified** | Tailscale LastSeen 18:11:55Z, 31m37s after last SSH 17:40:18Z; frozen uptime 1:16 |
| SSH wakes self-paused VM | **Verified** | 01:19:19Z attempt, AVAILABLE in ~7s |
| Guest `poweroff` → provider `stopped`, SSH refused, dashboard start required | **Verified** | Gateway `administratively prohibited ... is stopped; start it in the instabox dashboard` |
| Guest suspend-to-RAM available | **Refuted on this VM** | `/sys/power/state` = `disk` only; no `mem`, no `rtcwake` (hibernate would also power off) |
| Paused time excluded from uptime/session budget | **Verified (uptime)** | boot 16:55Z, uptime 1:16 at 01:19Z next day |
| Exact idle threshold constant (30:00?) / what counts as activity | Uncertain | ~31m37s observed incl. Tailscale lag; earlier ≤36 min watch saw no transition (activity definition unclear) |
| ~8h max-run session + cooldown length | Uncertain | Local policy default 480m (`policy/vms.yml`); provider `maxRunMinutes`/`cooldownUntil` fields exist in `scripts/lifecycle.py` but were not read live (no-CLI direction); active guest time never approached 8h in these tests |
| Provider state for all 6 VMs under current credentials | Not queried | CLI forbidden in this segment; Neon `provider_state` remains `unknown`; Tailscale used as proxy |
| Manual pause/stop/resume operations | Documented, not executed | `scripts/lifecycle.py:375` mapping paused→wake, suspended→resume, stopped→start; `inventory/instabox_dynamic.py:13` SSH-wake semantics — both consistent with live results |

## 7. Key classifier finding (affects Phase E/H)

Through the InstaBox gateway, **both** iptables-DROP and sshd-stop surfaced as SSH category `failed` (`machine unreachable`) with `consecutive_timeouts=0` — never `timeout`. In current code (`classify()` escalates on timeouts; refused/failed threshold check also keys on timeouts):

- The timeout ladder (×1–2 SUSPECT → ×3 probable-SLEEPING for idle-pause-possible nodes) **cannot trigger via this gateway path**.
- Failed/refused results stay `SUSPECT` forever, never `UNAVAILABLE` → **Phase E can never create a job from gateway-mediated failures**, regardless of repeats.
- This contradicts `docs/monitoring.md` ("Refused/DNS/other → SUSPECT, escalating to UNAVAILABLE at the threshold").

**Recommended fix (next work):** decide deliberately — escalate on `consecutive_failures` for failed/refused categories, and/or map gateway `machine unreachable`/timeout details into the timeout category — with unit tests, then re-run S1/S2 expecting `UNAVAILABLE` at ×3, exactly one deduped job on repeated evaluate, and a lease-guarded claim (never execute until Phase H).

## 8. Current state (refreshed 2026-12-11T16:54Z, after §13 fix + §14 E2E + §15 Phase H)

- `warm_brook` latest: `AVAILABLE` obs 34 at 05:07:11Z, counters 0 — stale (display `UNKNOWN` at 16:54Z, correct; no loop running to refresh). Tailscale **Online=False at 16:54Z** — self-paused again (untouched since 05:07Z; ~30-min idle-pause, §3 S4); a single SSH wakes it (verified behaviour). Recent sequence: obs 31 SUSPECT (S1′ DROP) → obs 32 AVAILABLE (05:01:27Z) → obs 33 SUSPECT (S2′ sshd-stop) → obs 34 AVAILABLE (05:07:11Z). Segment since then (classifier fix, Phase E/H E2E) touched no VMs.
- Recovery jobs: **none** (table empty at 05:44Z). Monitor loop: **not running** (lock free, no systemd — deliberate: fleet-wide SSH loop without provider-state-first gating would wake idle-paused VMs every cycle; in-sandbox scheduling also pause-prone per §5).
- Classifier: evidence-gated fix (§13) implemented, unit-tested, and live-validated. Nothing committed or pushed. `vm_lin` untouched, inconsistency unresolved.

## 9. Limitations

Single test VM; Tailscale is a coarse/laggy witness; idle threshold measured once (S4) with an earlier inconclusive ≤36 min watch; 8h/cooldown never triggered; job-creation path resolved later (§13 classifier fix, §14 disposable E2E — live creation correctly still 0 by exclusion); classify-only test rows polluted latest state once (restored, obs 28→30); registry DB integration suite still not run on disposable schema (§14 covers recovery flows only).

## 10. Next milestones

1. **Classifier fix (§7)** — DONE (§13 evidence-gated classification + live S1′/S2′ re-validation; S1/S2 correctly stay SUSPECT). Remaining from original item: first *live* deduped job still pending trustworthy UNAVAILABLE evidence (disposable E2E §14 proved creation/dedup/claim).
2. **Phase H:** recovery executor (lease-held claim → RUNNING → operator-approved actions → SUCCEEDED/FAILED + post-recovery verification). Prereq: safe stopped-VM resume path (provider API/dashboard, operator-approved).
3. **Phase G:** always-on GCP coordinator heartbeat/leadership for the controller VM only (§5), replacing manual `--active-controller`.
4. **Phase F (operational):** commit/push decision, Runner B pull/verification, `vm_lin` lifecycle decision, retention + supervision choices.

## 11. Reproduction cheat-sheet (no secret values)

```bash
# env (never commit): secrets/neon-registry.env, secrets/neon-monitoring.env, secrets/neon-lease.env
set -a; . secrets/neon-registry.env; . secrets/neon-monitoring.env; . secrets/neon-lease.env; set +a

python3 scripts/infra.py monitor check --node warm_brook --os --runtime   # Test A style probe
python3 scripts/infra.py monitor check --node warm_brook --tailscale-evidence  # + passive guest-liveness evidence (§13)
python3 scripts/infra.py monitor node warm_brook                          # latest + observations (DB only)
python3 scripts/infra.py recovery evaluate                                # Phase E policy (never claim/execute yet)
tailscale status --json | <filter HostName=instabox-warm-brook-3886>      # passive Online/LastSeen

# Option-1 disruption (arm FIRST, verify sleeper, then add rule):
ssh ...warm_brook... "setsid bash -c 'sleep 300; sudo /usr/sbin/iptables -D INPUT -p tcp --dport 22 -j DROP' </dev/null >/dev/null 2>&1 &"
ssh ...warm_brook... "sudo /usr/sbin/iptables -A INPUT -p tcp --dport 22 -j DROP"

./tests/run_all.sh                                                        # full suite
```

## 12. Open questions for the operator

1. Approve the §7 classifier fix direction (failures-based escalation vs gateway-detail remapping)?
2. `vm_lin`: resolve `DISABLED` vs enabled/scheduling-eligible inconsistency, and Runner B pull once push is approved?
3. Supervision for the monitor loop (none / systemd timer) once provider-state-first or single-node probing is approved?
4. Commit/push the current working tree (Phase D Part 2 + E + validation fixes)?

## 13. Classifier fix and live re-validation (2026-12-11, addendum)

**Root cause:** the classifier keyed `UNAVAILABLE` escalation on `consecutive_timeouts`, but gateway-mediated failures (DROP/sshd-stop) categorise as `failed` with timeouts=0 — while `docs/monitoring.md` claimed refused/other escalated at threshold. Fixed deliberately, **without** blindly escalating SSH failures:

- `classify()` now takes `guest_evidence` (`alive|offline|None`) + `consecutive_failures`. Rules: guest-alive caps any failure at `SUSPECT`; auth/config always `SUSPECT`; provider `failed`/`stopped` → `UNAVAILABLE` (independent evidence, unless guest-alive contradicts); timeout×3 → `SLEEPING` probable if idle-pause possible, else `UNAVAILABLE` only with guest-offline evidence (unknown evidence → `SUSPECT` unproven); refused/dns/`failed`×3 → `UNAVAILABLE` only with offline evidence + idle-pause impossible. Counters documented: failures = consecutive non-ok (any category), timeouts = consecutive timeout-category only.
- New passive `fetch_tailscale_evidence()` (`tailscale status --json`, no VM traffic) + opt-in `--tailscale-evidence` on `monitor check`/`monitor run`; evidence stored in `metrics.guest_evidence` and propagated into Phase E job evidence (`provider_state`, `guest_evidence`). Phase E logic otherwise unchanged (UNAVAILABLE + ≥3 + fresh + exclusions + dedup/cooldown/lease intact).
- Tests: 11 new evidence tests (monitor suite 47, recovery 14 incl. guest-alive-never-creates + evidence propagation), `./tests/run_all.sh` **PASS all tests**. `docs/monitoring.md` discrepancy rewritten.
- **Live re-validation (operator-approved, `warm_brook` only, timestamps UTC):** S1′ DROP (300s verified auto-revert): 3 evidenced checks `SUSPECT`/`failed` evidence=alive (04:55–04:56Z), 4th unevidenced check `SUSPECT` consec_fail=4 with "do not by themselves prove VM unavailable", evaluate created=0, auto-revert → `AVAILABLE` 05:01:25Z. S2′ sshd-stop (240s verified delayed restart): 3 evidenced checks `SUSPECT` evidence=alive (05:03Z), evaluate=0 jobs, restart → `AVAILABLE` 05:07:11Z. SSH-only failure is now distinguished from VM failure live.
- **Can Phase E safely create NODE_RECOVERY now?** Yes — *when the classifier can honestly reach* `UNAVAILABLE`: provider failed/stopped, or offline-evidence + repeated failures + idle-pause impossible, each + ≥3 consecutive failures + fresh ≤900s. SSH-only failures (blocked/stopped-sshd/gateway-unreachable) can never reach it. Remaining blockers before Phase H: executor itself, safe stopped-VM resume path, Phase G leadership (controller-VM-only heartbeat), `vm_lin` decision, retention/supervision, commit/push approval.

## 14. Phase E end-to-end DB validation (2026-12-11, addendum)

Disposable-schema E2E (`tests/test_recovery_e2e_integration.py`, gated by `INFRA_RECOVERY_E2E_TEST=1`, wired into `run_all.sh`): creates random `e2e_reg/mon/ctl_*` schemas (refuses live names), applies all migrations, registers synthetic nodes, inserts synthetic latest evidence, then verifies: eligible UNAVAILABLE+offline evidence → exactly one `NODE_RECOVERY` job via the real CLI (`recovery evaluate` with disposable schema args) with evidence persisted (`guest_evidence`, failure count); repeated evaluate → no duplicate (cooldown + partial-index dedup); `guest_evidence=alive` + 5 failures → skip; stale/disabled/ineligible → skip; store-level claim with valid generation → CLAIMED (attempts/generation/expiry recorded), second claim → None (no steal), expired claim → recovered + re-claimed (attempts=2, new generation), never executed. Lease *acquire* itself is not exercised against disposable schema (`lease.py` hardcodes live `infra_control`); generation fencing is verified at claim layer, acquire covered by lease suite.

**Bug found and fixed by this E2E:** `RecoveryJobsStore` connections were not commit-safe — `registry.connect` uses autocommit=False, its `conn.transaction()` blocks became savepoints inside an outer implicit transaction, and CLI `close()` rolled back every insert (RETURNING row visible, then gone; sequence advanced). Invisible in live smokes because evaluate had always created 0 jobs. Fix mirrors `MonitoringStore`: enable autocommit on the dedicated store connection, keep explicit transactions for writes (`scripts/recovery_jobs.py`). Note Neon runtime roles cannot CREATE schemas (`has_database_privilege=false`), so E2E ran against a disposable local PostgreSQL (docker `postgres:16-alpine`, removed after); live schemas verified untouched (recovery table empty, no e2e nodes). Full suite with E2E wired in: **PASS all tests**.

## 15. Phase H minimal executor (2026-12-11, addendum)

`scripts/recovery_executor.py` (new) + fenced transitions in `scripts/recovery_jobs.py` (`mark_running`, `finish_job`, `retry_job` — all fenced on claimed_by+lease_generation; attempts counted at claim as before) + CLI `infra.py recovery execute --active-controller --simulation [--max-attempts N]` (simulation flag required; lease-guarded like claim; verifier re-reads latest monitoring row via `MonitoringStore`, requires fresh AVAILABLE/BUSY). Behaviour: revalidate before action (fresh ≤900s evidence, UNAVAILABLE, ≥3 failures, independent evidence, never guest-alive) → RUNNING → NOOP action → verification → SUCCEEDED, else bounded retry to PENDING (default max 3 attempts) → terminal FAILED with `MANUAL_INTERVENTION_REQUIRED` + `result.manual_intervention=true`; unknown actions and `requires_manual_intervention` results are terminal manual immediately; fencing loss changes nothing and runs no action. Nothing powers off/reboots/wakes; SSH failure alone never proves stopped. Tests: 12 unit (`tests/test_recovery_executor.py`) + disposable-PG E2E (`tests/test_recovery_executor_e2e_integration.py`: success, fencing, failure→retry→manual, manual-action, verification retry, stale revalidation; final SUCCEEDED=3/FAILED=3 persisted with timestamps/results/errors); full suite with E2E enabled **PASS all tests**; live Neon untouched (recovery table empty, disposable container removed). Remaining before real execution: operator-approved real action set + stopped-VM resume path, Phase G leadership, `vm_lin` decision, retention/supervision, commit/push approval. Current fleet state unchanged from §8 refresh except timestamps (no loop running; VMs untouched this segment).

## 16. Overnight autonomous hardening (2026-12-11, addendum)

Session 2026-12-11T17:09Z→~17:55Z (well inside the sandbox window), branch `development`, local commits only, **nothing pushed**. Pre-existing Phase D2/E/H work was checkpoint-committed first (`bda7018`), then: Priority A leadership (`c153fbe`), Priority C/D (`b4b4492`), docs (this addendum). No VM was contacted, no live Neon schema written, `vm_lin` untouched, disposable PG container removed afterwards; live fleet state therefore unchanged from §8/§15 except timestamps.

**Priority A — controller leadership/fencing (implemented + tested).** `scripts/leadership.py` wraps the execution lease with fixed scope `controller`: DB-level single leader, monotonic `generation`, fenced heartbeat, fail-closed on DB errors, `reacquire()` for sandbox-resume. Wiring: `monitor run --leadership` acquires before the loop, heartbeats each iteration, reacquires once after loss (the resume case), exits 2 fail-closed otherwise, releases on clean shutdown; `recovery claim/execute --leadership` fence jobs on the leadership generation via `ensure_leadership` (adopt same-identity session unchanged / refuse other holder / acquire fresh; claim does not release, execute releases only self-acquired sessions); new read-only `leadership status` CLI. Also fixed `recovery claim` proceeding without checking lease `ok`. Fencing is two-layered (heartbeat gate stops zombies; store fence on `(claimed_by, generation)` catches post-reclaim acts) — expiry alone does not rewrite job rows, verified explicitly by the integration test after an initial wrong expectation was caught and corrected. Tests: 17 unit (fake lease mirroring SQL semantics) + disposable-PG integration (`tests/test_leadership_integration.py`, localhost-only guard, 19 checks: single leader, takeover at gen 2, reclaim fencing, adopt/refuse, release→gen 3) + 7-step CLI smoke on disposable PG (status → monitor --once acquire gen 1/release → claim gen 2 held → execute adopts gen 2 → other-identity claim refused). Runner B remains manual standby; **no automatic failover** (see `docs/leadership.md`).

**Priority B — recovery E2E safety.** Re-ran the gated suites on a fresh disposable PostgreSQL: recovery E2E + executor E2E pass and drop their schemas; leadership integration likewise; disposable DB verified clean (only `public`) and container removed. Live schemas untouched throughout.

**Priority C — provider-stopped classification (implemented + tested).** The gateway refusal `administratively prohibited: machine ... is stopped` (observed live in Test D) now categorizes as `provider_stopped`: that refusal is itself provider evidence, so `classify()` returns `UNAVAILABLE` immediately (guest-alive still caps at `SUSPECT`; `administratively prohibited` without “stopped” stays generic `failed`). `evaluate_node` records `provider_state=stopped` + `metrics.provider_evidence=ssh_gateway_refused_stopped`, which makes recovery-policy/executor independent-evidence checks work end-to-end under SSH-only operation (no opt-in provider-state fetch needed for this case). Cooldown boundary verified from code only: `cooldownUntil` is a `lifecycle.py` field, not a provider state; during cooldown the machine state is `paused` → monitor `SLEEPING`, never probed. No provider APIs invented. 5 new monitor tests (suite 52).

**Priority D — practical CLI (implemented + tested).** `node schedule --explain` lists excluded nodes with reasons via new pure `explain_ineligibility()` mirroring `get_eligible_nodes` filters (disabled, scheduling-ineligible, maintenance, lifecycle, environment/runtime mismatch, missing capabilities/labels, insufficient cpu/memory). Output shape unchanged without the flag. 4 new registry tests.

**Priority E — docs.** `docs/leadership.md` (new), updates to `docs/monitoring.md`, `docs/recovery.md`, `docs/controller-resilience.md`, this §16, and `docs/overnight-progress.md` (session report with exact state).

**Verification.** `./tests/run_all.sh` PASS (lease suite included), and with all gates enabled on disposable PG (`INFRA_RECOVERY_E2E_TEST=1`, `INFRA_LEADERSHIP_INTEGRATION_TEST=1`, `INFRA_REGISTRY_INTEGRATION_TEST=1` — the registry suite's first disposable run, previously never executed): **PASS all tests**, rc=0, zero FAILs. Counts: monitor 52, recovery 14, executor 12, leadership 17, registry 35, lease 4.

**Implemented/tested vs simulated vs approval-required.** Implemented+tested: leadership election/fencing (unit+integration+CLI smoke), provider-stopped classification, schedule --explain, recovery claim ok-check. Simulated only: Phase H executor (NOOP; `execute` requires `--simulation`). Approval-required, unchanged: push (local commits ahead of `origin/development` — operator to approve), any live disruption or fleet probing, `vm_lin` inconsistency resolution + Runner B pull, monitor supervision/retention, real recovery actions + stopped-VM resume path, leadership operation on Runner A/B hosts (code ready; not started anywhere), exact provider cooldown behaviour beyond code evidence. Next action for the operator: review diffs `bda7018..HEAD`, decide on `vm_lin`, then approve push.

## 17. Auto-pause wake flow (2026-12-12, addendum)

Implemented the explicit `AUTO_PAUSED / WAKE_PENDING / RESUMING` flow in `scripts/fleet_monitor.py` (full detail: `docs/monitoring.md` "Auto-pause wake flow" + `docs/COMPLETE-PROJECT-REPORT.md` §15). Entry is still the established timeout ladder (×3) on wake-eligible, idle-pause-possible nodes — auth/config never enter, guest-alive caps/aborts, provider-stopped aborts to `UNAVAILABLE` with no retry loop. Bounded retries (`--wake-max-attempts` 3, `--resume-timeout-seconds` 45, `--no-wake` legacy), per-node `wake:<node>` execution lease (`WakeLeaseGuard`, existing lease table) prevents concurrent wakes on top of flock/leadership; attempts/outcomes/durations in latest-row metrics. Successful resume → `AVAILABLE`, never a recovery job (policy test added); wake timeouts never become `UNAVAILABLE`. Migration `db/monitoring_migrations/002_wake_states.sql` widens health/ssh CHECKs (also fixes latent `provider_stopped` ssh_state persistence) — **not applied live**. Tests: monitor 72 unit (+20), recovery 15 (+1), new disposable-PG `tests/test_wake_integration.py` (19 checks, localhost-gated; container removed after). No VM contacted, no live Neon writes, no processes started, nothing pushed. Limitation: entry keys on timeout category; gateway-`failed`-only pauses stay `SUSPECT` (conservative). Also fixed en route: registry integration step 13 (empty-host UPDATE vs `node_connections_host` CHECK — earlier pass readings had masked rc through a pipe); suite now truly passes rc=0 on disposable PG.

## 18. Live wake validation readiness (2026-12-12, addendum)

DB-only readiness inspection for validating §17 on `warm_brook` (no VM contact, no migration applied, no processes started): `warm_brook` REGISTERED/enabled/scheduling-eligible/`idle_pause_possible=true`, latest `AVAILABLE` 2026-12-11T05:07Z counters 0 (stale; untouched ⇒ auto-paused), 0 recovery jobs, no `controller`/`wake:warm_brook` leases, `state/monitor.lock` free, no monitor processes. Live `infra_monitoring` has only migration 001 recorded (checksum `2479f719…` matches file); **002 is required** before wake/provider-stopped rows can persist — exact change = 3 widened CHECK constraints (`d9635a48…`), no data change. Verdict: **READY conditional on operator-approved `make monitoring-migrate`** plus ≥35 min untouched precondition; procedure/abort/cleanup in `docs/wake-validation-runbook.md` (single-node repeated `monitor check` only — never `monitor run`, which would probe the fleet). `monitor check` gained `--connect-timeout` (was run-only). Nothing pushed.

## 19. Live wake validation executed (2026-12-12, addendum)

Operator approved and the runbook was executed against `warm_brook` only (full record: `docs/wake-validation-runbook.md` "Test record"): migration 002 applied via `make monitoring-migrate` at 06:00:52Z (dry-run first; constraints verified widened); baselines confirmed (stale `AVAILABLE`, 0 jobs, no leader/leases/processes); wake check 1 at 06:01:01Z persisted obs 35 `AVAILABLE`/`ok` — the SSH attempt resumed the auto-paused VM within the connect window (~2 s, immediate-resume path; no episode opened, no `wake:*` lease created); verification check `--os --runtime` obs 36 `AVAILABLE`, Docker 29.8.2, counters 0/0; recovery jobs still 0; all other nodes' latest rows unchanged since 2026-12-11 (`vm_lin` untouched). **PASS** for live resume-on-attempt; the full `AUTO_PAUSED→WAKE_PENDING→RESUMING→AVAILABLE` episode was not observed live (needs slower resume across ≥3 probes; integration-tested, not forced). VM left running (will re-pause after ~30 min idle); no processes running.

## 20. Multi-VM fleet monitoring readiness (2026-12-12, addendum)

DB-only inspection for supervised multi-VM monitoring (full report + operator procedure: `docs/fleet-monitoring-readiness.md`): eligible/probed = `brave_galaxy`, `quick_forest`, `sleepy_crane`, `warm_brook` (REGISTERED, enabled, scheduling-eligible, complete SSH connections, idle-pause possible); excluded = `worker_mgmt` (local controller, classify-only) and `vm_lin` (`DISABLED` lifecycle under `enabled=true`/`schedulingEligible=true` — benign for all gates, untouched, decision pending). No effective controller/wake leases, 0 recovery jobs, migration 002 verified applied live, no monitor processes running. Scheduler gap fixed: `fleet_monitor.schedule_delay` gives post-wake-exhaustion rows an `excluded_interval × 4` cooldown (cap `backoff_cap`) instead of a fresh wake episode every excluded cycle; `--excluded-interval`/`--stale-after` wired on `monitor run` (+7 tests, suite 79). Recommended (not started): Runner A systemd soak (leadership on, provider-state on, ssh 300 s, os/runtime 600 s, workers 2, wake 3×45 s) + external Neon-heartbeat watcher; GCP deferred. No VM contacted, nothing pushed.

## 21. Runner A systemd deployment review (2026-12-12, addendum)

Deployment-correctness only (no service started, no VM contacted; detail in `docs/fleet-monitoring-readiness.md` §5): execution user is `user` (1000/1000, home `/data/home`) — the draft unit lacked `User=` and would run as root, where psycopg (user site-packages) fails to import; verified broken as root, working as `user`. Repo/secrets (0600)/SSH key/known_hosts/state access correct as `user`. Binaries: python `/usr/bin/python3`, ssh `/usr/bin/ssh`, instabox `/usr/local/bin/instabox`, tailscale `/usr/bin/tailscale`. Auth gap: InstaBox CLI has no credential in a bare systemd env (rc=3; ambient interactive key only) — unit now requires operator-provisioned `secrets/instabox-monitor.env` (scoped `machines:read`, 0600; verified rc=0 via transient probe with temp file) or dropping `--provider-state`. Corrected unit: explicit `User/Group`, pinned `HOME/PATH`, required env files, `ExecStartPre` checks, `StartLimitBurst=12/600s` (> leadership TTL 300 s / RestartSec 30 s), `TimeoutStopSec=90`; systemd single-PID + flock + leadership prevent duplicate monitors on restart. Exact-env preflight + journal/stop/recovery commands documented; unit passes `systemd-analyze verify`. Not started; nothing pushed.

## 22. Fleet rotation & activity experiment implemented, simulation only (2026-12-12, addendum)

Full detail: `docs/rotation-experiment.md`. Wake policies added to monitor (`--wake-policy`, default legacy `episode`; loop never wakes under `none|manual|next_candidate`); standalone bounded activity agent (`infra.py activity status|run|stop`, caps 25% CPU/512MiB/180min, defaults disabled, `--dry-run`); rotation scheduler (`infra.py rotation status|plan|candidate|history|run`, dry-run default) with persisted randomised 2–3h schedule, registry candidate selection excluding `vm_lin`/disabled/maintenance/ineligible/non-controller/local/current/cooldown, at most one candidate woken once under a global wake lease, handover over the existing controller lease generations. Migration `db/control_migrations/002_rotation.sql` written and disposable-PG tested, **not applied live**. Tests: activity 12 + rotation 28 unit, gated integration PASS. **Not validated on real VMs:** Phase B warm_brook activity trial not executed (procedure documented; passive provider-state observation only, no SSH during trial), Phase D live rotation not executed and needs separate approval. No VM contacted, `vm_lin` untouched, nothing pushed.

## 23. Phase B live activity trial executed — activity did not prevent pause (2026-12-12, addendum)

warm_brook only (full record: `docs/activity-trial-warm-brook-2026-12-12.md`): baseline resumed 16:37:23Z; agent (2% of one core, 64MiB, pid 3756) ran from 16:37:57Z with zero SSH during the trial; Tailscale polls stayed Online=True throughout (unreliable — proven by guest monotonic); trial-end SSH 17:27:20Z showed /proc/uptime delta 1877.5s vs 2972s wall (~1094s frozen from ≈17:09Z, T+31min, agent CPU 37.8s/RSS 80.6MB, clean stop). Post-stop endpoint 18:06:35Z: another ~413s frozen, onset ≈17:59:42Z — normal pause returned. Verdict: 2%/64MiB internal activity does NOT prevent InstaBox auto-pause; higher loads untested. VM left running (endpoint check), trial files removed from VM, 0 recovery jobs. Phase D live rotation still requires separate approval with explicit node list. Nothing pushed.

## 24. Phase C sleep-aware rotation hardening, simulation only (2026-12-13, addendum)

Hardened the §18 rotation implementation against the 20-point Phase C matrix (detail `docs/rotation-experiment.md` §6): distinct readiness reasons with provider-stopped candidates aborting WITHOUT any wake under every policy; `wake_required`/`candidate_readiness` in plan output; `monitoring_degraded` + leader/generation/next-rotation fields in `rotation status`; tests for takeover-timeout restore, interrupted-handover recovery (both outcomes), one-wake-across-fleet, recovery-untouched (rotation suite 36, full gated suite PASS on disposable PG). Migration 002_rotation still NOT applied live; no VM contacted. **Real VM rotation: NO (not tested)** — Phase C live restrictions forbid it in this phase; future live run needs separate approval naming nodes, then: `make recovery-migrate`, `infra.py rotation plan --dry-run`, `infra.py rotation run --execute --wake-policy NEXT_CANDIDATE --current-node <id>` (loop on `--wake-policy next_candidate`). Nothing pushed.

## 25. Phase D live multi-VM rotation executed — validated at lease level (2026-12-13, addendum)

Executed on the operator-approved node list (full record: `docs/rotation-live-trial-2026-12-13.md`): migration 002_rotation applied live (`make recovery-migrate`); first live ensure exposed a real CLI bug (`monitor_db_url_env` missing on rotation parsers) — fixed in `scripts/infra.py` with regression test. Handovers with forced due times + seeded plans: `worker_mgmt → sleepy_crane` gen 1→2 at 06:22:24Z (seed 7, wake attempted), `sleepy_crane → quick_forest` gen 2→3 at 06:50:38Z (seed 9, wake attempted, executed from sleepy_crane's copied stack after SIGKILL-adopting its acquirer session); candidate takeover verified by temporary acquirers on the existing leadership module in both cases. Runner A then restored manually to gen 4 (SIGTERM release from quick_forest, `ensure_leadership` acquire, manual history id 3 with `manual_restore` detail, state `current_controller=worker_mgmt`, next handover preserved 09:32:14Z). `~/rotationtest` wiped from both candidate VMs (verified absent; user-site psycopg/pyyaml libraries remain, no processes); 0 recovery jobs throughout; `brave_galaxy`/`warm_brook` never contacted; `vm_lin` untouched. Bounds: no full monitor loop ran as rotated leader and both candidates were already awake, so leader workload and provider resume-from-pause remain covered by simulation/gated suites and the 2026-12-12 warm_brook wake validation respectively, not by this trial. Default + gated disposable-PG suites PASS. Nothing pushed.

## 26. Phase E-Live first real monitoring handover executed (2026-12-13, addendum)

Full record: `docs/phase-e-live-monitoring-handover-2026-12-13.md`. Scope: Runner A + `sleepy_crane` only; other four VMs untouched (latest-row timestamps unchanged). New minimal mechanisms: `monitor run --leadership-wait` (standby poll of existing acquire; zero work/writes before held — verified), `monitor run --node` (single-node guard), rotation `--candidate` pin (fail-closed, no fallback). Sequence: preflight (gen-4 expired, rotation naturally due 09:32:14Z, state not modified) → scripts/envs (0600) deployed to `sleepy_crane:~/phase-e` → Runner A one-shot re-acquire gen 5 → standby PID 10701 waiting on `lease_held` → one pinned `NEXT_CANDIDATE` handover (no SIGKILL): history id 4 gen 5→6 at 12:31:44Z → real loop acquired gen 6, heartbeat rolling, `scheduler` observations 12:31:45Z + 12:33:43Z, third cycle latest 12:35:56Z → SIGTERM clean stop/release → Runner A gen 7 manual restore (history id 5, deadline preserved 15:28:59Z), `~/phase-e` wiped. No simultaneous leaders at any instant (Runner A loop never ran); 0 recovery jobs; recovery execution never invoked (remote loop `--no-wake`, `--node sleepy_crane` — fleet/wake behaviour under remote leadership remains simulation-covered). Gen-7 one-shot expires 12:41:27Z absent a Runner A loop (pre-existing pattern). Default + gated suites PASS (rotation 40). Nothing pushed.

## 27. Continuous 24/7 rotation service running — first unattended tick proven (2026-12-13, addendum)

Full record: `docs/continuous-rotation-service.md` (architecture, status/stop/restart commands, limitations). Monitor `--leadership-wait` loops now return to standby on leadership loss (instead of exiting) so ex-leaders wait for their next turn; new per-host `rotation_driver.py` polls state/lease every 30 s and only the leader host's driver executes the existing rotation CLI at the persisted deadline (`NEXT_CANDIDATE`). Deployed to `brave_galaxy`, `quick_forest`, `sleepy_crane`, `warm_brook` (`~/fleetmon/`, 0600 secrets, psycopg/pyyaml) plus Runner A local: monitor+driver pairs on all five hosts, fleet-wide loop with default wake episodes, `vm_lin` never a candidate/probe target (classify-only row). Runner A led gen 8 with four standbys waiting; first deadline forced +90 s as a tick proof (later ticks natural 2–3 h persisted): 13:46:17Z history id 6 `worker_mgmt → warm_brook` gen 8→9 unattended, warm_brook loop acquired gen 9 and cycles the fleet, Runner A loop back to standby, all 10 processes alive, one rolling-heartbeat leader, recovery 0, next deadline 15:47:23Z. Service left RUNNING (detached nohup, no systemd supervision — host reboot needs the documented restart commands). Full + gated suites PASS. Nothing pushed.

## 28. Primary-only redesign live — Tailscale-passive leader, activity keeper, secondaries idle (2026-12-13, addendum)

Supersedes §27's probing model (full record `docs/continuous-rotation-service.md`): fleet SSH probes every ~2 min kept every VM awake (idle timers reset by probes), guaranteeing simultaneous ~8 h session-max cooldown with no awake waker. Stopped everywhere and restarted: leader `--no-probe --tailscale-evidence --no-wake` (classify from passive Tailscale only — new probe-None classifier branch, `ssh_state=skipped` for the DB constraint; fleet tests 81), `activity_keeper.py` running the bounded agent (10% CPU/256 MiB/170 min) only on the leader, slowed standby polls (60 s startup monitor / 30 s keeper / 60 s driver), rotation transfer timeout 300 s, rotation wake remains the single shift-change wake. Restart gens 10–14 were failover-acquired during gaps; settled state: Runner A leader gen 15 (agent pid on Runner A only), persisted rotation aligned (worker_mgmt/gen15, deadline 15:47:23Z preserved), brave/quick/sleepy/warm standby-idle with keepers not running agents, Tailscale-classified rows flowing, recovery 0. Caveats documented in the service doc: primary anti-pause is empirical (Phase B), Tailscale Online lags freezes, 8 h cap assumed wall-clock-independent for paused guests. Secondary pause to be confirmed passively via Tailscale peer state (SSH checks would reset idle timers). Nothing pushed.

## 29. Primary-only rotation tick proofs — races fixed, pause measured, tick 2 succeeded (2026-12-13, addendum)

Details in `docs/continuous-rotation-service.md` (Tick proofs section). Tick 1 (15:47:23Z deadline) failed as history id 7: paused brave looked Tailscale-ready (Online lag), so no wake probe; ex-leader reacquired gen 16 in 6 s; 300 s takeover timeout; abort rescheduled. Fixes: readiness() returns `tailscale_only_evidence` for `ssh_state=skipped` rows (always wake-probe at shift change); ex-leader initial reacquire delay 90 s. Sleepy monotonic proof (1868 s vs 2125 s wall over untouched 35 min): secondaries freeze at ~30 min despite 30–60 s polls. Tick 2 (+120 s forced) succeeded 16:14:42Z history id 8 gen 17→18 with wake attempted on selected quick_forest, but brave's standby won the race; execute now persists actual holder as current (selected vs actual in history detail; tests 41). Aligned state: brave_galaxy/gen 18, next 18:32:11Z; keeper agent Runner A→brave; one leader, recovery 0. Service RUNNING. Nothing pushed.

## 30. Overnight freeze root cause + leader self-SSH keepalive proven at the 03:43:51Z tick (2026-12-14, addendum)

Details in `docs/continuous-rotation-service.md` (Overnight freeze section). Brave/gen 18 froze ~17:07Z despite its keeper agent running; Runner A sandbox paused to 01:17Z; overdue tick id 9 restored warm/gen 21 but warm's monitor spun on a dead post-thaw DB connection (zero observations). Root cause: outbound polling/agent load do not reset the guest idle timer — only inbound SSH (hairpin self-SSH verified rc=0). Fixes deployed everywhere: keeper leader-only self-SSH keepalive every 300 s (registry-resolved; Runner A local → disabled; standbys never); monitor store reconnect on cycle failure; prefix-insensitive rotation holder mapping (`rotation.py` one-shot CLI, no restarts). Brave gen 23 from 01:41:05Z, last external SSH 01:44:30Z, passive DB watch confirmed renewals/cycles past the ~35 min milestone (02:21Z) and 24× keepalive rc=0; tick 03:43:51Z executed from brave's driver (history id 10, gen 23→24), Runner A standby won takeover and leads gen 24 writing rows, next tick 06:26:54Z, persisted current still lags actual leader until next successful tick re-syncs. Tests: keeper 8, keeper+rotation 50, full suite + gated rotation integration PASS. Service RUNNING. Nothing pushed.
