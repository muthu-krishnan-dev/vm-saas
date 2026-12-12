# Runbook — Live Auto-Pause Wake Validation (`warm_brook` only)

Operator procedure to validate the wake flow (`7b36e2b`) against the one VM approved
for disruption/liveness testing. Companion docs: `docs/monitoring.md` (classifier/wake
rules), `docs/COMPLETE-PROJECT-REPORT.md` §15. **Do not improvise beyond this runbook;
any deviation stops the test (see Abort conditions).**

## Readiness verdict (inspection 2026-12-12, DB-only)

- **READY conditional on Step 1 (migration approval).** Code, CLI, leases, and DB state
  verified; the only hard blocker is migration `002_wake_states.sql`, which is **not yet
  applied** to live `infra_monitoring` (only `001` recorded; health/ssh CHECK constraints
  still reject `AUTO_PAUSED`/`WAKE_PENDING`/`RESUMING` and `ssh_state=provider_stopped`).
- `warm_brook` is wake-eligible (REGISTERED, enabled, scheduling-eligible,
  `idle_pause_possible=true`); latest monitoring row `AVAILABLE` @2026-12-11T05:07Z,
  counters 0 (stale → display `UNKNOWN`); untouched since ⇒ auto-paused.
- No monitor/leadership processes running; `state/monitor.lock` free; no `controller` or
  `wake:warm_brook` leases; 0 recovery jobs for `warm_brook` (baseline).

## 0. Pre-test checks (DB-only, no VM contact)

```bash
set -a; . secrets/neon-registry.env; . secrets/neon-monitoring.env; . secrets/neon-lease.env; set +a
python3 scripts/infra.py monitor node warm_brook        # expect stale AVAILABLE (display UNKNOWN), counters 0
python3 scripts/infra.py recovery jobs --node warm_brook # expect 0 jobs (baseline)
python3 scripts/infra.py leadership status               # expect leader_active=false
ps aux | grep -E "infra.py monitor|fleet_monitor" | grep -v grep   # expect nothing
```

Preconditions:

- [ ] `warm_brook` untouched (no SSH/dashboard wake) for **≥35 min** before Step 2 —
      any SSH attempt resets the idle-pause clock. (Verified threshold ≈30 min.)
- [ ] Approx. 10 min window; record all output with timestamps into the test log.
- [ ] Confirm from the dashboard (passive observation only) that the VM is not
      manually stopped/poweroff state — if it was ever powered off, this runbook does
      not apply (see Abort).

## 1. Apply migration 002 (OPERATOR APPROVAL REQUIRED)

Exact changes (file `db/monitoring_migrations/002_wake_states.sql`, sha256 `d9635a48…`):
replaces 3 CHECK constraints — `node_health_latest_health` and
`health_observations_health` gain `AUTO_PAUSED`, `WAKE_PENDING`, `RESUMING`;
`node_health_latest_ssh` gains `provider_stopped`. No data change, no new tables.
Migration 001 is already recorded (checksum `2479f719…`), so only 002 will apply.

```bash
# dry-run first (owner creds via Makefile env):
set -a; . secrets/neon-owner.env; set +a
python3 scripts/db_migrate.py --schema infra_monitoring \
  --migrations-dir db/monitoring_migrations --db-url-env NEON_OWNER_DATABASE_URL --dry-run
# expect: applied list contains only 002_wake_states.sql on the real run

make monitoring-migrate   # applies 002_wake_states.sql, records checksum
```

Verify afterwards (read-only):

```sql
SELECT version, left(checksum,12) FROM infra_monitoring.schema_migrations ORDER BY version;
SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint
WHERE conrelid = 'infra_monitoring.node_health_latest'::regclass AND contype = 'c';
-- expect health CHECK including AUTO_PAUSED/WAKE_PENDING/RESUMING,
-- ssh CHECK including provider_stopped
```

## 2. Controlled wake test (single node, one-shot checks)

Use repeated one-shot `monitor check` — **not** `monitor run` (the loop probes the
whole fleet; `--once` included). Each check is one bounded SSH attempt; the first
attempt itself can trigger the provider resume. Env from Step 0 still loaded.

```bash
# Attempt 1..N (stop as soon as AVAILABLE; sleep 45s between attempts once the
# wake episode opens, matching --resume-timeout-seconds default):
python3 scripts/infra.py monitor check --node warm_brook
python3 scripts/infra.py monitor node warm_brook    # DB-only: latest + counters + metrics
```

Expected sequences (either validates the wake path; record which occurred):

| Path | Observations | Meaning |
|---|---|---|
| Immediate resume | `SUSPECT`(timeout×1) → `AVAILABLE` on a later check, or straight `AVAILABLE` | SSH attempt triggered resume within connect timeout; no episode needed |
| Full episode | `SUSPECT`×2 → `AUTO_PAUSED` (attempt 1) → `WAKE_PENDING` (attempt 2) → `AVAILABLE` (`wake_outcome=resumed`) | Bounded wake flow engaged; transient `failed` instead of timeout shows `RESUMING` |
| Exhaustion | episode ends `SLEEPING`/`SUSPECT` with `wake_outcome=wake_timeout` after 3 attempts | VM did not resume in window — inspect, do not force (Abort) |

Flags for the attempts: `--wake-max-attempts 3 --resume-timeout-seconds 45`
(defaults; explicit is better for the log) and, if the gateway is slow,
`--connect-timeout 20`. Do **not** pass `--no-wake`, `--no-persist`, or `--os/--runtime`
until the final verification check.

During an open episode (optional spot-check, DB-only):
`infra.py leadership status` stays `leader_active=false` (no controller lease needed
for one-shot checks); the per-node lease `wake:warm_brook` in
`infra_control.execution_leases` shows `state=active` while the episode is open and
`released` after it closes.

## 3. Verify OS + Docker after resume

```bash
python3 scripts/infra.py monitor check --node warm_brook --os --runtime
python3 scripts/infra.py monitor node warm_brook
```

Expect: `AVAILABLE`, `ssh_state=ok`, `runtime_state=ok`, counters 0/0,
`metrics.docker_server_version` present (was `29.8.2`), OS metrics present,
`metrics.wake_outcome=resumed` + `resume_duration_seconds` if an episode opened.

## 4. Verify no recovery job was created

```bash
python3 scripts/infra.py recovery jobs --node warm_brook   # expect still 0
# (do NOT run `recovery evaluate` as part of validation; if run separately it must
#  report warm_brook skipped unless genuinely UNAVAILABLE with evidence)
```

## 5. Cleanup / rollback

- No processes to stop (one-shot checks exit immediately). Wake leases auto-release
  on episode close; any orphan expires within its TTL (≤ `3×45+60`s ≈ 195 s).
- The VM is left running — that is the desired outcome; it will auto-pause again
  after ~30 min idle. Make no lifecycle changes.
- Migration rollback (only if required): re-run the 001 constraint definitions
  (drop/add the three CHECKs without the new values). **Warning:** rollback fails
  while rows contain `AUTO_PAUSED`/`WAKE_PENDING`/`RESUMING` health or
  `provider_stopped` ssh_state — delete/age those rows first. Keeping 002 applied
  is harmless and preferred (additive constraints only).

## 6. Abort conditions (stop immediately, preserve logs)

- Gateway reply says the machine **is stopped** / dashboard start required
  (`provider_stopped` → `UNAVAILABLE`): stop; wake cannot help; dashboard decision.
- `auth_failed`/`config_error`: stop; credential/config issue — wake logic must not
  be retried against it.
- Guest-alive evidence with SSH failing (management-path fault, not pause): stop.
- `wake_timeout` exhaustion or counters behaving unexpectedly: stop after the
  bounded episode; do not loop further checks hoping for a different result.
- Any recovery job appears for `warm_brook`, any other node gets probed, DB errors,
  or a second operator/process starts checking the same VM: stop and investigate.
- Checking shows the VM was awake all along (immediate `AVAILABLE`, no timeouts):
  test is inconclusive for the episode path — note it, wait ≥35 min idle, retry once.

## 7. Evidence to capture for the report

Timestamped outputs of: Step 0 baselines, each `monitor check` JSON (health, counters,
`metrics.wake_*`), `monitor node warm_brook` after each attempt, final `--os --runtime`
check, recovery-jobs listing (before/after), and the migration verify queries.

## Test record — 2026-12-12 (executed after operator approval)

- **06:00:52Z migration:** dry-run showed only `002_wake_states.sql` pending;
  `make monitoring-migrate` applied it (checksum `d9635a48…` recorded); CHECK
  constraints verified widened. No other live schema touched.
- **06:01:01Z wake check 1** (`monitor check --node warm_brook --wake-max-attempts 3
  --resume-timeout-seconds 45`): persisted obs 35 `AVAILABLE`/`ok` at 06:01:03Z —
  the SSH attempt resumed the auto-paused VM and connected within the connect
  window (~2 s). **Immediate-resume path**: no timeouts accrued, so no wake episode
  opened (no `AUTO_PAUSED`/`WAKE_PENDING` rows, no `wake:*` lease created);
  episode transitions remain covered by unit + disposable integration tests.
- **06:02:16Z verification check** (`--os --runtime`): obs 36 `AVAILABLE`,
  `runtime_state=ok`, Docker 29.8.2, RAM 464/7964 MB, root 34%, counters 0/0,
  `displayHealth=AVAILABLE` (not stale).
- **No recovery job:** `recovery jobs --node warm_brook` = 0 before and after.
- **Scope intact:** latest rows for all other nodes unchanged since 2026-12-11
  (`vm_lin` DISABLED untouched); no processes started; no `monitor run` used.
- **Verdict:** live wake validation **PASS** for the resume-on-SSH-attempt path;
  full `AUTO_PAUSED → WAKE_PENDING → RESUMING → AVAILABLE` episode sequence not
  observed live (requires resume slower than the connect window across ≥3 probes;
  not forced — would need another ≥35 min idle cycle and slower gateway resume).
