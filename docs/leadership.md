# Controller Leadership

Single-leader election for the active controller (Runner A) with fencing,
built on the existing execution lease (`scripts/lease.py`). No consensus
protocol: the lease DB (`infra_control.execution_leases`, one row per scope)
is the coordination point, per `docs/controller-resilience.md`.

## Model (`scripts/leadership.py`)

- Fixed scope `controller`. One row per scope gives DB-level single-leader
  semantics: `acquire` succeeds only when the previous lease is released,
  expired, or failed.
- Every takeover increments `generation` monotonically. A session is
  `(job_id, owner, generation)`; renewals are fenced on all three, so a
  stale ex-leader cannot extend its lease or act.
- `heartbeat()` renews; on failure the session is marked lost
  (`is_leader == False`) and callers must stop (**fail closed** — DB errors
  are structured failures, never assumed leadership).
- `reacquire()` starts a fresh session (new `job_id`, higher generation).
  This is the sandbox-resume path: a lease that expired during a pause is
  reacquired under a new generation before any further writes.
- `leadership_status()` / `infra.py leadership status` are read-only.

## Wiring

- `monitor run --leadership [--leadership-ttl 300] [--runner-id <id>]`:
  acquires before the loop (refuses to run without it), heartbeats every
  iteration, reacquires once on loss (typical after sandbox resume), and
  exits fail-closed if reacquire fails. Releases on clean shutdown; an
  unclean exit leaves the lease to expire by TTL.
- `recovery claim --leadership` / `recovery execute --leadership`: jobs are
  claimed under the leadership generation (`lease_generation` column), so
  only the current leader can move them (store transitions are fenced on
  `(claimed_by, lease_generation)`). One-shot CLIs use
  `ensure_leadership`: adopt the running leader's session when the worker
  identity matches (generation unchanged), refuse when another identity
  holds it, otherwise acquire. `claim` deliberately does not release (the
  executing leader must present the same generation); `execute` releases
  only a session it acquired itself in the same invocation.

## Fencing layering (important)

Two independent gates, both required:

1. **Heartbeat gate (process level).** A leader that loses its lease stops
   before further writes. This is what fences a zombie/paused ex-leader
   whose job rows still carry its generation.
2. **Store fence (data level).** Recovery transitions match
   `(claimed_by, lease_generation)`. After claim expiry, the new leader
   recovers and reclaims the job under its generation; the ex-leader's
   generation then no longer matches and every transition is refused.

Expiry alone does not rewrite job rows — gate 1 stops the ex-leader, gate 2
catches it if it acts anyway after reclaim.

## Runner B

Standby only. It may acquire leadership only after Runner A's lease expires,
and only by an operator explicitly starting it (`monitor run --leadership`
on Runner B). Nothing activates Runner B automatically; there is no
automatic failover. `vm_lin` (Runner B) remains untouched pending the
operator decision on its registry inconsistency.

## Tests

- `tests/test_leadership.py` — fake-lease unit tests (acquire refusal,
  heartbeat, fencing, reacquire, adopt/refuse, fail-closed DB errors).
- `tests/test_leadership_integration.py` — disposable localhost PostgreSQL
  (`INFRA_LEADERSHIP_INTEGRATION_TEST=1` +
  `INFRA_LEADERSHIP_TEST_DATABASE_URL`): single leader, takeover after
  expiry, claim protection under the new generation, adopt semantics.
  Refuses non-localhost DB hosts; drops its schema afterwards.
