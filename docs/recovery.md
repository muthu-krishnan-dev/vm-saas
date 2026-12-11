# Recovery Policy + Job Queue — Phase E Part 1

Pipeline: **monitoring observations → recovery policy → persistent jobs →
claiming under the execution lease**. No job execution in this phase (Phase H);
nothing SSHes, wakes, or reconfigures any VM.

## Policy (`scripts/recovery_policy.py`, pure)

A job is proposed only when **all** hold: node registered + enabled +
scheduling-eligible + operational lifecycle (REGISTERED/AVAILABLE/BUSY/
SUSPECT/UNAVAILABLE); latest observation is fresh (≤900s), health
`UNAVAILABLE`, with ≥3 consecutive failures. Never from: SLEEPING (incl.
probable-sleep `timeout_probable_sleep`), SUSPECT, UNKNOWN, stale,
MAINTENANCE/DRAINING, DISABLED, deregistered, or maintenance mode.
Each decision records an evidence JSON (health, ssh/runtime states, failure
category+detail, counters, timestamps) so job creation is auditable.

## Jobs (`infra_control.recovery_jobs`, migration `db/control_migrations/001`)

States `PENDING → CLAIMED → RUNNING → SUCCEEDED/FAILED`, or `CANCELLED`.
Fields: node, type (`NODE_RECOVERY`), priority, reason, evidence, attempts,
claimed_by, claim expiry, lease generation, last_error, result, timestamps.
A **partial unique index** guarantees at most one active (PENDING/CLAIMED/
RUNNING) job per (node, type) — duplicates are impossible even under races;
a 30-min cooldown after any previous job is also applied at evaluate time.
Runtime role `infra_lease_runtime`: SELECT/INSERT/UPDATE (no DELETE).

## Claiming (`scripts/recovery_jobs.py`)

`recovery claim` requires `--active-controller`, acquires the execution
lease (scope `recovery`, existing fencing generation), then in **one
transaction**: recovers expired claims (CLAIMED/RUNNING past expiry →
PENDING), selects the oldest PENDING job `FOR UPDATE SKIP LOCKED`, marks it
CLAIMED with worker + generation + expiry, attempts++. The lease is
released after the claim transaction; Phase H executors will hold a lease
for the whole execution. This is claim safety, **not** controller leadership.

With `--leadership`, claim/execute instead fence on the **controller
leadership generation** (scope `controller`, see `docs/leadership.md`): the
job records that generation, so only the current leader can execute it.
`claim --leadership` adopts the running leader's session (same worker
identity) or acquires one held until `--ttl` expiry — it does not release,
because execution must present the same generation. `execute --leadership`
adopts when possible and releases only a session it acquired itself in the
same invocation.

## CLI

```bash
python3 scripts/infra.py recovery status
python3 scripts/infra.py recovery jobs [--status PENDING] [--node <name>] [--limit 50]
python3 scripts/infra.py recovery evaluate [--dry-run] [--required-failures 3] [--stale-seconds 900] [--cooldown-seconds 1800]
python3 scripts/infra.py recovery claim --active-controller [--worker-id <id>] [--ttl 900] [--leadership]
python3 scripts/infra.py recovery execute --active-controller --simulation [--leadership]
make recovery-migrate   # owner creds
make recovery-status
```

Live smoke (2026-12-10): migration applied; evaluate correctly created
**0 jobs** (4 remote observations stale/UNKNOWN, `vm_lin` excluded DISABLED,
local node stale) in both dry-run and real modes; claim on the empty queue
acquired lease generation 1, returned `claimed: null`, and released cleanly.

## Phase H minimal executor (simulation only)

`scripts/recovery_executor.py` builds on the queue above without redesigning
Phase E. `infra.py recovery execute --active-controller --simulation`
(simulation flag required as a safety guard) acquires the execution
lease, claims the next job, and executes it under fencing:

- Fenced transitions in the store: `CLAIMED → RUNNING` (`mark_running`),
  `RUNNING → SUCCEEDED/FAILED/CANCELLED` (`finish_job`), and
  `RUNNING → PENDING` (`retry_job`) — every UPDATE is fenced on
  `(claimed_by, lease_generation)`, so a lost/expired lease cannot move a job.
- Pre-action revalidation of the claimed job's stored evidence: status,
  UNAVAILABLE health, ≥3 consecutive failures, independent evidence
  (guest-offline or provider failed/stopped — never guest-alive), and
  freshness ≤900s. Failures end FAILED (`REVALIDATION_FAILED`) with no action.
- Only action registered: `NOOP` simulation. Unknown actions or actions
  returning `requires_manual_intervention` end terminally FAILED with
  `MANUAL_INTERVENTION_REQUIRED` in `last_error` + `result.manual_intervention`
  — provider/dashboard work is never retried over SSH, and nothing here ever
  powers off, reboots, or wakes a VM. SSH failure alone is never treated as
  proof a VM is stopped (Phase D evidence-gated classifier supplies the
  evidence; the executor re-checks it).
- Post-action verification goes through the monitoring abstraction: the CLI
  verifier re-reads the node's latest monitoring row and requires fresh
  AVAILABLE/BUSY. Unverified outcomes use bounded retries (attempts counted
  at claim; default max 3) returning the job to PENDING, then terminal
  manual-intervention FAILED. Dedup/cooldown from Phase E are untouched.
- Verified by 12 unit tests (`tests/test_recovery_executor.py`, in-memory
  fenced fake) and disposable-PostgreSQL E2E
  (`tests/test_recovery_executor_e2e_integration.py`): success, fencing,
  failure→retry→manual, manual-action, verification retry, stale
  revalidation — `SUCCEEDED=3 FAILED=3` persisted with timestamps/results.
  Real actions, provider resume paths, and Phase G leadership remain future
  work; the CLI execute path is intentionally not run against live data
  until an operator approves a real action set.
