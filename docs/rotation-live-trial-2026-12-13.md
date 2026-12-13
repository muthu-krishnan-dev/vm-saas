# Rotation Live Trial Record — multi-VM (2026-12-13, Phase D executed)

Live multi-VM rotation experiment per `docs/rotation-experiment.md` §7,
executed 2026-12-13 on explicit operator approval naming the eligible VMs
`brave_galaxy`, `quick_forest`, `sleepy_crane`, `warm_brook`. Runner A
(`worker_mgmt`, host `instabox-linux-workspace`) was the starting
controller. `vm_lin` (Runner B/standby) was excluded and never contacted,
probed, woken, or modified. No GCP deployment, no push, no power-off or
reboot, no Ansible VM operations, no recovery actions.

## Verdict

**Two live handovers succeeded end-to-end at the leadership-lease level,
and Runner A leadership was restored afterwards.** Generation fencing
incremented monotonically 1→2→3→4 across executed handovers plus the
manual restore; both executed handovers attempted exactly one wake under
`NEXT_CANDIDATE` and released the global `rotation-wake` mutex; history
rows 1–3 persisted in `infra_control.rotation_handover_history`; 0
recovery jobs existed before, during, and after. Caveats below bound
what this does *not* prove (candidate side was a temporary lease
acquirer, not a full monitor loop; both candidates were already awake;
due times were forced as a test control).

## Preconditions and migration

- 06:12:26Z read-only check: no monitor/rotation processes on Runner A;
  `infra_control.rotation_state` / `rotation_handover_history` absent;
  no active controller lease; latest health `brave_galaxy`/`quick_forest`/
  `sleepy_crane` = `UNKNOWN` (2026-12-11 evidence), `vm_lin` = `DISABLED`,
  `warm_brook` = `AVAILABLE` (2026-12-12 18:06:39Z Phase B endpoint),
  `worker_mgmt` = `AVAILABLE`; recovery jobs 0.
- Migration `db/control_migrations/002_rotation.sql`: dry-run showed only
  002 pending; applied live via `make recovery-migrate`; tables verified
  present with 0 state rows.
- First `rotation run --execute` ensure failed fast (no state change):
  `AttributeError: 'Namespace' object has no attribute 'monitor_db_url_env'`
  (`scripts/infra.py` `_monitor_store` via `_rotation_inputs`). Fix in this
  commit: `--monitor-db-url-env` (default `monitor.DEFAULT_DB_URL_ENV`)
  added to `_add_rotation_conns`, plus regression test
  `CliParserTests.test_rotation_parsers_carry_all_connection_args`.
- Ensure rerun persisted the randomised schedule: outcome `wait`
  (9819 s), `next_handover_at` 09:02:39.944087Z, leadership generation 1
  holder `instabox-linux-workspace`, persisted wake policy `NONE`.

## Test control: forced due times

Natural expiry is randomised 2–3 h, too slow for a trial window, so
`next_handover_at` was set to `now() - 1 minute` by SQL on
`infra_control.rotation_state` (existing lease-role connection) before
each executed handover. Candidate selection was seeded (`--schedule-seed`)
after a reviewed `--dry-run` plan, per the §7 procedure.

## Handover 1 — worker_mgmt → sleepy_crane (gen 1→2)

- Dry-run plan (seed 7, `--current-node worker_mgmt`): candidate
  `sleepy_crane`, readiness `stale_evidence`, `wake_required=true`,
  action `abort` under default `NONE`. Exclusions: `sleepy_crane` none;
  `vm_lin` = `runner_b_forbidden`, `lifecycle_not_operational:DISABLED`;
  `worker_mgmt` = `current_controller`, `local_node`, `connection_not_ssh`.
- Temporary candidate acquirer deployed to `sleepy_crane`
  (`instabox-sleepy-crane-7940`, `~/rotationtest/`): the repo's existing
  `lease.py`/`leadership.py` plus a minimal poll/heartbeat/release script
  (5 s poll, SIGTERM/SIGINT clean release) and a lease-env file holding
  only `NEON_LEASE_DATABASE_URL` (mode 0600). No new lease system.
  `psycopg` was absent: installed user-site `psycopg[binary]` 3.3.10
  (`pip install --user --break-system-packages`, PEP 668 host); first
  acquirer died on import, restarted as PID 10342, then polled
  `lease_held` while gen 1 led.
- Executed 06:22:09Z from Runner A:
  `rotation run --execute --wake-policy NEXT_CANDIDATE --schedule-seed 7 --current-node worker_mgmt`
  → `outcome=succeeded`, candidate `sleepy_crane`, `wake_attempted=true`,
  generation 1→2, `next_handover_at` 08:32:30.335863Z. History id 1 at
  06:22:24Z, detail holder `instabox-sleepy-crane-7940`.
- Verified 06:23:16Z: leader `instabox-sleepy-crane-7940` gen 2; acquirer
  log shows `lease_held` polls then `acquire ok=True gen=2`;
  `rotation status` plan `wait`, `monitoring_degraded=false`.

## Handover 2 — sleepy_crane → quick_forest (gen 2→3)

- Full controller stack copied to `sleepy_crane:~/rotationtest`
  (`scripts/*.py` byte-identical to Runner A, the three Neon env files
  0600, SSH key + `known_hosts`) while its acquirer still held gen 2.
  First plan attempt failed `ModuleNotFoundError: yaml`
  (`scripts/add_ssh_host.py:19`); installed user-site `pyyaml` 6.0.4.
- Due forced again; dry-run plan (seed 9, `--current-node sleepy_crane`):
  candidate `quick_forest`, `stale_evidence`, `wake_required=true`;
  exclusions `sleepy_crane`=`current_controller`, `vm_lin` as before,
  `worker_mgmt`=`local_node`/`connection_not_ssh`.
- Minimal acquirer deployed to `quick_forest`
  (`instabox-quick-forest-3791`, same pattern; `psycopg` 3.3.10 installed
  user-site), PID 40986 polling `lease_held`.
- The sleepy_crane acquirer (PID 10342) was sent SIGKILL deliberately:
  the gen-2 lease then stays active and adoptable by the same-owner
  rotation CLI session (`ensure_leadership` adoption, designed for
  one-shot leader-host CLIs), which removes the race where a still-live
  acquirer could reacquire the lease itself after release. Executed from
  sleepy_crane's stack:
  `rotation run --execute --wake-policy NEXT_CANDIDATE --schedule-seed 9 --current-node sleepy_crane`
  → `outcome=succeeded`, candidate `quick_forest`, `wake_attempted=true`,
  generation 2→3, `next_handover_at` 09:32:14.830478Z. History id 2 at
  06:50:38Z, detail holder `instabox-quick-forest-3791`.
- Verified: leader `instabox-quick-forest-3791` gen 3; its acquirer log
  ends `acquire ok=True gen=3` and heartbeats continued.

## Restore — quick_forest → worker_mgmt (gen 3→4, manual)

`worker_mgmt` is never an SSH rotation candidate (`local_node`), so no
`execute_rotation` path can hand back to Runner A; restore was manual,
using only existing mechanisms:

- SIGTERM to the quick_forest acquirer (PID 40986): clean release
  (`acquirer releasing leadership`), leadership verified inactive.
- Runner A `ensure_leadership` acquired gen 4 (mode `acquired`, owner
  `instabox-linux-workspace`). The one-shot session was not released,
  matching the pre-trial gen-1 pattern; the lease stays active until its
  300 s TTL (expires 06:57:58Z) unless a Runner A monitor loop renews it.
- Manual history id 3 at 06:52:59Z: `quick_forest → worker_mgmt`,
  `outcome=succeeded`, gen 3→4, `wake_attempted=false`,
  detail `manual_restore: true` with the reason recorded.
- `rotation_state` saved: `current_controller=worker_mgmt`,
  `leadership_generation=4`, state `ACTIVE`, and `next_handover_at`
  **preserved** at 09:32:14.830478Z (`last_candidate=quick_forest`).

## Cleanup and final state

- `rm -rf ~/rotationtest` on both `sleepy_crane` and `quick_forest`
  (stack, env files, SSH key copy, acquirer, state) — verified absent,
  no Python processes remain on either VM. Residual, harmless: user-site
  libraries installed for the trial (`psycopg` on both, `pyyaml` on
  sleepy_crane); no services or processes were left running.
- `brave_galaxy` and `warm_brook` were in the approved eligible pool but
  were never selected and never contacted in this phase. `vm_lin`
  untouched throughout (its lifecycle inconsistency remains an operator
  decision, unchanged).
- Final DB check: `recovery_jobs` = 0; `rotation-wake` lease released
  (generation 2 — one acquire/release per executed handover);
  `controller` lease gen 4 active holder `instabox-linux-workspace`;
  history rows exactly ids 1–3 above.
- Migration 002 remains applied live (intended); rotation state is
  `ACTIVE` with Runner A current and the next handover persisted at
  09:32:14Z — nothing is scheduled by any running loop; a future
  invocation of `rotation run --execute` would act on that persisted
  due time.

## Tests

- Default suite `tests/run_all.sh`: PASS (rotation unit suite 37,
  including the new parser regression test).
- Gated rotation integration on disposable PostgreSQL
  (`INFRA_ROTATION_INTEGRATION_TEST=1`, container `infra-e2e-pg`
  postgres:16-alpine on 127.0.0.1:15432): PASS, rc=0; disposable schema
  dropped by the suite and the container removed afterwards. Live Neon
  rotation state above is from the trial itself, not the tests.

## Limitations — what this does not prove

- **Candidate workload:** takeover was verified with a temporary minimal
  acquirer built on the existing leadership module (acquire/heartbeat/
  release). No full monitor loop ran as leader on `sleepy_crane` or
  `quick_forest`, so leader-side monitoring/recovery work under a
  rotated leader was not exercised live. (Monitor-under-leadership is
  covered by the gated wake/leadership integration suites.)
- **Wake from suspended pause:** both candidates were already awake with
  acquirers running for hours, so `wake_attempted=true` exercised the
  bounded wake-probe path (`evaluate_node` under the mutex) but did not
  prove provider resume of a suspended VM. That path was validated live
  separately on `warm_brook` (2026-12-12, observation 36).
- **Schedule:** due times were forced (test control) and selection
  seeded; natural 2–3 h expiry was not waited out.
- **Handover-2 expedient:** SIGKILL-adoption is a trial technique to
  make the same-owner CLI session deterministic, not a product
  mechanism. A resident leader must release controllably — as the
  quick_forest acquirer did on SIGTERM for the restore.
- **Handback:** restore to Runner A is manual by design until/unless
  `worker_mgmt` becomes a selectable candidate type; the history detail
  records this explicitly.
