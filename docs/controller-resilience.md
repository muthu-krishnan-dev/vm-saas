# Controller Resilience / Redundant Ansible Execution

## Goal
No single InstaBox VM is the only Ansible execution point. Any eligible runner can execute the same approved, versioned automation.

## Design (separate concerns)
- **Ansible Core**: execution engine only (no clustering/consensus).
- **Git**: source of truth for inventory/playbooks/roles/policies/docs.
- **Secret store**: independent from any single VM (vault pass/SSH keys/provider creds stored encrypted outside controller; never only on InstaBox).
- **Coordinator (future, GCP always-on)**: tracks runner health, leases jobs, selects runner, triggers wake via verified provider API, falls back to GCP runner.
- **Runners**: `ansible_runners` group (all compute nodes eligible by metadata) with reproducible bootstrap.

## Runner requirements
- Same Ansible version range + Python + collections (from `requirements.yml`).
- Checkout same git commit/tag of this repo.
- Access to secrets via approved mechanism (not hardcoded in repo).
- Write execution logs/artifacts to independent store (or shipped off-host).
- No runner owns sole copy of inventory/playbooks/secrets/logs.

## Job/lease model (future coordinator)
- Job: unique `job_id`, playbook, target scope, commit SHA, actor, dry-run flag, created_at.
- Lease: `lease_id`, `job_id`, `runner_id`, `expires_at`, heartbeat/renewal; only lease owner executes.
- State machine: queued -> leased -> running -> succeeded/failed/canceled/interrupted.
- Duplicate prevention: atomic lease acquire (single coordinator DB/lock service); runners refuse without valid lease.

## Failure handling
- Missed heartbeat != permanent failure. Thresholds configurable (e.g. N missed / T seconds).
- Do not wake idle VMs continuously for health checks; use provider state + passive heartbeat windows.
- If runner loses lease/heartbeats: coordinator marks unknown/interrupted; do not auto-rerun destructive jobs.
- Recovered runner cannot promote itself while another active lease exists.
- If coordinator unavailable: manual laptop/GCP execution with explicit lock file/check and recorded job ID.

## Fallback order
1. Preferred eligible awake runner (healthy heartbeat + valid lease).
2. Wake eligible idle-paused runner via verified InstaBox API/CLI (not blind SSH loops).
3. Execute on GCP fallback runner.
4. Manual operator laptop execution.

## InstaBox lifecycle integration (verify before automating)
- Verify official API/CLI for list/get/wake/start/stop/suspend/cooldown state.
- Respect cooldown/max-run; never restart/delete automatically.
- SSH may wake idle-paused VMs but cannot recover stopped/deleted/manual-off VMs.

## Current phase implemented
- Portable project structure, git-tracked config, documented runner model.
- Runner selection script (`scripts/select_runner.py`) for local/manual selection from inventory facts (no coordinator yet).
- Job record/lock helper (`scripts/job_lock.sh`) to prevent accidental duplicate local runs.
- Controller leadership (`scripts/leadership.py`, `docs/leadership.md`): DB-lease single-leader election with monotonic fencing generation over scope `controller`; `monitor run --leadership` heartbeats and exits fail-closed on fencing loss; recovery claim/execute can fence on the leadership generation. Runner B remains a manual standby — never auto-activated.
- Sleeping-aware fleet monitoring (Phase D) and the simulation-only recovery executor (Phase H) run on the leader only; see `docs/monitoring.md` and `docs/recovery.md`.
