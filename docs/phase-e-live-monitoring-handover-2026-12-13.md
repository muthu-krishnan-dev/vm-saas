# Phase E-Live Record — first real monitoring handover (2026-12-13)

Limited live experiment executed 2026-12-13 on explicit operator
instruction. Scope held strictly: Runner A (`worker_mgmt` /
`instabox-linux-workspace`) and one remote candidate (`sleepy_crane` /
`instabox-sleepy-crane-7940`) only. `brave_galaxy`, `quick_forest`,
`warm_brook`, and `vm_lin` were not contacted, probed, woken, or modified
(proof below). No recovery actions executed, no power operations, Runner B
not activated, no live migrations, no GCP, nothing pushed. The previous
Phase D trial's state was **not** assumed; everything below was re-inspected.

## Verdict

**The real monitor loop ran as leader on sleepy_crane.** A standby
instance of the actual `monitor run` loop (existing leadership
implementation) waited without doing any monitoring work, acquired
leadership through the existing rotation handover (gen 5→6), wrote fresh
`scheduler`-sourced observations to Neon for ~4 minutes across 3 cycles
with a rolling heartbeat, and was then stopped gracefully (SIGTERM →
clean lease release). Runner A was restored at gen 7. At no point did two
leaders monitor simultaneously, and recovery jobs stayed at 0 throughout.

## Preflight (Step 1, 12:05:54Z)

- Repo: `b00461d` on `development`, clean tree; no monitor/rotation
  processes on Runner A.
- Controller lease: **no active leader** — gen-4 row owned by
  `instabox-linux-workspace`, expired 06:57:58Z (expected end-state of
  the Phase D restore one-shot). Not held by any unknown process.
- Rotation state: `ACTIVE`, `current_controller=worker_mgmt`,
  `leadership_generation=4`, `next_handover_at` 09:32:14.830478Z (already
  past — naturally due, **not** modified to force the experiment),
  `last_candidate=quick_forest`; history ids 1–3 intact.
- Recovery jobs: 0. `rotation-wake` lease released.
- Latest monitoring rows: `sleepy_crane` AVAILABLE observed 06:22:18Z
  (stale), `quick_forest` AVAILABLE 06:50:28Z, `warm_brook` AVAILABLE
  2026-12-12 18:06:39Z, `brave_galaxy` UNKNOWN 2026-12-11, `vm_lin`
  DISABLED. (These timestamps double as the post-experiment proof that
  the other nodes were never touched.)
- Candidate (SSH, approved scope): `instabox-sleepy-crane-7940` awake,
  no Python processes, no leftover `~/rotationtest`/`~/activityexp`,
  user-site `psycopg` 3.3.10 + `pyyaml` 6.0.4 present from Phase D.

No inconsistency required a stop; proceeded.

## Code added for the experiment (this commit)

Minimal, reusing existing mechanisms — no new lease system:

- `scripts/infra.py monitor run --leadership-wait`: standby mode. Polls
  the existing `ControllerLeadership.acquire()` every 5 s until held;
  **no cycle runs before acquisition**. Without the flag, behaviour is
  unchanged (fail-closed exit). `--leadership-wait` requires `--leadership`.
- `scripts/infra.py monitor run --node <id>`: restricts the loop to one
  registry node (validated against the registry at startup). This is the
  scope guard that makes a fleet-wide loop safe to run in a one-candidate
  experiment.
- `scripts/rotation.py RotationConfig.pinned_candidate` +
  `rotation ... --candidate <id>`: operator pin for single-candidate
  experiments. The pinned node must still pass every eligibility
  exclusion; if it is ineligible, selection fails closed with **no
  fallback** to any other candidate. Needed because least-used selection
  would otherwise have picked `brave_galaxy`/`warm_brook` (0 handovers)
  over `sleepy_crane` (1) — live rotation state was not edited to force
  the choice.
- Tests: rotation suite 37→40 (pin overrides counts/repeat, pin
  ineligible fails closed incl. `vm_lin`/current, CLI arg wiring).
  Full default suite PASS; gated rotation integration PASS on disposable
  PostgreSQL (container removed).

## Candidate preparation (Step 2, ~12:28Z)

Deployed to `sleepy_crane:~/phase-e/` (fresh dir; nothing pre-existing
touched): current `scripts/*.py` (md5-verified identical for
`infra.py`/`rotation.py`/`fleet_monitor.py`), the three Neon env files
and SSH key at mode 0600 (values never printed), `inventory/generated/
hosts.yml` (Ansible inventory artifact; the monitor prober itself uses
registry SSH connection fields), plus `state/` and `logs/` directories.
Dependencies `psycopg`/`pyyaml` were already present user-site.

## Standby start (Step 3, ~12:30Z)

Sequencing note: with the gen-4 lease expired, a standby starting
immediately would have acquired leadership itself and the rotation
execute on Runner A would have refused (`held_by_other`). Runner A
therefore first re-acquired **its own** leadership with the existing
one-shot `ensure_leadership` (gen 5, acquired 12:29:13Z, expiry
12:34:13Z) — the candidate's persisted `current_controller`. Then:

```
setsid nohup python3 scripts/infra.py monitor run --active-controller \
  --leadership --leadership-wait --node sleepy_crane --no-wake \
  > logs/monitor.log 2>&1 &
```

PID 10701. Log: `monitor: restricted to node=sleepy_crane`, then
`monitor: standby waiting for controller leadership (reason=lease_held)`.
Verified in Neon that sleepy_crane's latest row was still the 06:22:18Z
observation — the standby process did zero monitoring work and wrote
nothing while waiting (recovery execution is a separate CLI and was
never invoked; `--no-wake` disables wake episodes in the loop, which is
also the only sane setting when a host probes itself).

## Live handover (Step 4, 12:31:26Z–12:31:45Z)

One handover, one candidate, no SIGKILL anywhere:

```
rotation run --execute --candidate sleepy_crane \
  --wake-policy NEXT_CANDIDATE --current-node worker_mgmt
```

(Preceded by a read-only pinned plan: due, candidate `sleepy_crane`,
`stale_evidence`, exclusions only `vm_lin` and `worker_mgmt`.)

| Time (UTC) | Event |
|---|---|
| 12:31:26 | Execute starts on Runner A; adopts gen-5 leadership |
| 12:31:35 | Rotation wake probe persists sleepy_crane observation (`source=rotation_wake`, AVAILABLE) |
| 12:31:44 | History id 4: `worker_mgmt → sleepy_crane`, `succeeded`, gen 5→6, `wake_attempted=true`; next handover persisted 15:28:59.372585Z |
| 12:31:45 | Standby acquires gen 6 (log: `controller leadership acquired generation=6 ttl=300s`); first loop cycle writes `scheduler` observation 12:31:45Z |
| 12:33:43 | Second scheduler observation; heartbeat `renewed_at` advanced 12:31:45→12:33:43Z, expiry rolling +300 s |
| ~12:35:44 | Third cycle: latest upserted (observed 12:35:56Z), observation row deduped (`observations=0`) |

Verification at 12:34Z: leader `instabox-sleepy-crane-7940` gen 6;
exactly one monitor process (PID 10701) on sleepy_crane; **no** monitor
process on Runner A; sleepy_crane latest = `AVAILABLE`/`ok` observed
12:33:43Z with `source=scheduler` rows — i.e. fresh observations from
the real loop running *on the candidate*, not from the wake probe.

## Restore (Step 5, 12:36Z)

- SIGTERM to PID 10701: log ends `monitor: shutdown requested; exiting
  cleanly`; lease gen 6 **released** (leadership verified inactive
  immediately, not merely expired).
- Runner A `ensure_leadership` acquired gen 7 (12:36:28Z). Manual
  history id 5: `sleepy_crane → worker_mgmt`, gen 6→7,
  `detail.manual_restore=true`, experiment tag `phase-e-live`
  (`worker_mgmt` is not SSH-candidate-selectable, as in Phase D).
  `rotation_state` saved `current_controller=worker_mgmt`,
  `leadership_generation=7`, **`next_handover_at` preserved**
  15:28:59.372585Z.
- Cleanup: `rm -rf ~/phase-e` on sleepy_crane (scripts, envs, key copy,
  logs, state) — verified absent, no Python processes remain. Only the
  user-site dependency libraries (`psycopg`, `pyyaml`) remain installed,
  which Step 5 permits ("keep only necessary dependencies").
- Final DB state: `controller` gen 7 active holder
  `instabox-linux-workspace` (one-shot session, expires 12:41:27Z — the
  pre-existing pattern; no loop is running on Runner A to renew it);
  `rotation-wake` gen 3 released; recovery jobs 0; history ids 4–5 as
  above; latest rows for `brave_galaxy` (2026-12-11T03:58:16Z),
  `quick_forest` (06:50:28Z), `warm_brook` (2026-12-12T18:06:39Z),
  `vm_lin` (DISABLED, 2026-12-11T03:58:06Z), `worker_mgmt`
  (2026-12-11T03:58:06Z) **byte-identical to preflight** — those VMs
  were not probed or written during the experiment.
  sleepy_crane latest: AVAILABLE 12:35:56Z (its own loop's last cycle).

## Simultaneous monitoring?

**No.** Timeline by generation: gen 5 = Runner A one-shot (no loop ran
anywhere); execute adopted and released gen 5; gen 6 = sleepy_crane loop
(single holder, heartbeat-fenced); SIGTERM released gen 6 before gen 7
was acquired by Runner A. The standby wrote nothing before acquiring
(gen-5 period latest row stayed at 06:22:18Z), and Runner A ran no
monitor process at any point. Exactly one fencing generation was active
at each instant, and the lease table has a single row per scope.

## Limitations

- **Single-node loop:** the remote monitor ran with `--node sleepy_crane`
  and `--no-wake` — deliberate experiment scope guards. A production
  leader loop (fleet targets, wake episodes) was not exercised here;
  fleet probing under leadership remains covered by simulation/gated
  suites. Removing either guard is an operator decision.
- **Short leadership window:** ~4 minutes / 3 cycles as leader. No
  longer soak, no leader-loss/reacquire event, no sandbox-pause resume
  was exercised on the remote loop (its loss path exits fail-closed
  after one reacquire attempt, unchanged).
- **Standby poll is a loop addition:** `--leadership-wait` polls the
  existing acquire every 5 s; it does not add a second lease or bypass
  fencing, but a resident standby in production would more naturally be
  loop-integrated. The pin flag likewise is operator-facing experiment
  tooling that fails closed by design.
- **Runner A gen-7 one-shot** expires 300 s after acquire (12:41:27Z)
  unless a Runner A loop renews it — identical to the pre-Phase-D gen-1
  pattern. Persisted rotation state (gen 7, deadline 15:28:59Z) is
  unaffected.
- Candidate `psycopg`/`pyyaml` user-site installs from Phase D remain
  on sleepy_crane (libraries only; no processes, services, or config).
