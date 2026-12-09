# Distributed Execution Leases

## Purpose
Prevent two Ansible runners from executing infrastructure jobs at the same time.
The lease is stored in Neon schema `infra_control`; the local `scripts/job_lock.sh` remains a same-runner convenience lock only.

## Components
- `infra_control.execution_leases`: one active lease per `scope`, with `job_id`, `runner_id`, `lease_owner`, monotonically increasing `generation`, and expiry.
- `infra_control.execution_audit`: append-only acquire/renew/release/abort audit rows.
- `infra_lease_runtime`: least-privilege LOGIN role (SELECT/INSERT/UPDATE leases, SELECT/INSERT audit, sequence use; no DELETE).
- `scripts/lease.py`: acquire/renew/release/abort/status/list CLI and importable client.
- `scripts/run_with_lease.py`: acquires a lease, runs a command, renews in the background, writes a guard file, kills the child on lease loss, and releases on completion.
- `callback_plugins/lease_guard.py`: Ansible callback that exits before a task if the guard file is missing, expired, not active, or generation-mismatched.

## Credential
- Local env file: `secrets/neon-lease.env` (0600, gitignored), key `NEON_LEASE_DATABASE_URL`.
- Do not print the URL or copy it into Git/logs/chat.
- The runtime lease role is separate from the secrets backup role.

## Direct CLI
```bash
cd /data/home/infra-management
set -a && . secrets/neon-lease.env && set +a

python3 scripts/lease.py acquire --scope fleet --job-id "$(uuidgen)" \
  --runner-id worker_mgmt --owner worker_mgmt:$$ --ttl 300
python3 scripts/lease.py renew --scope fleet --job-id <job-id> --owner <owner> --generation <n> --ttl 300
python3 scripts/lease.py release --scope fleet --job-id <job-id> --owner <owner> --generation <n>
python3 scripts/lease.py status --scope fleet
python3 scripts/lease.py list
```

Acquire fails with `lease_held` while an unexpired active lease exists. An expired or released lease can be taken over; the generation increases and old-generation renew/release calls fail with `lease_lost`.

## Wrapped Ansible run (recommended)
```bash
cd /data/home/infra-management
set -a && . secrets/neon-lease.env && set +a
python3 scripts/run_with_lease.py --scope fleet --runner-id "$(hostname)" --ttl 300 -- \
  ansible-playbook -i inventory/hosts.yml playbooks/ping.yml --limit all
```

The wrapper sets `LEASE_GUARD_FILE`, `LEASE_JOB_ID`, `LEASE_OWNER`, `LEASE_GENERATION`, and enables the `lease_guard` callback. It uses a 300-second default TTL and renews every TTL/3 (minimum 5 seconds). A child exit code is preserved; lease loss returns 76; acquire failure returns 75; release failure returns 77.

## Enforcement boundary
- The DB lease fences new acquire/renew/release operations and the Ansible callback stops before the next task.
- It **cannot undo a remote module already running** on a managed host when the lease is lost. Keep mutating tasks short, idempotent, and observable.
- On detected loss, the wrapper sends SIGTERM to the child process group, then SIGKILL after a grace period. It leaves the lease unusable by the old generation; the new owner can take over after expiry/release.
- The callback exits with code 86 (fail closed) when the guard is invalid. This is intentional.

## Tests
```bash
cd /data/home/infra-management
set -a && . secrets/neon-lease.env && set +a
python3 tests/test_lease.py
```
Tests cover contention, generation fencing, expiry takeover, wrapper abort on lease loss, and callback fail-closed behavior.

## Recovery
- If a runner dies while holding a lease, wait for expiry, then acquire; do not edit the row manually.
- If a job is interrupted, inspect target state with read-only diagnostics before retrying.
- If the lease DB is unavailable, do not run mutating jobs; use read-only diagnostics only.
