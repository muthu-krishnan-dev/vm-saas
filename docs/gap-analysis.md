# Gap Analysis — Current Implementation vs Intended Architecture

**Date:** 2026-12-08  
**Scope (read-only inspection):** `scripts/select_runner.py`, `scripts/job_lock.sh`, `playbooks/runner_bootstrap.yml`, `inventory/hosts.yml`, `inventory/group_vars/*`, `inventory/host_vars/*`, `ansible.cfg`, `policy/vms.yml`, `Makefile`, `scripts/*.sh`, `docs/*`, `tests/*`, git state. Live read-only checks: prior Ansible ping/diagnostics passed on 6/6 hosts; remote capability check confirmed runner prerequisites.

**Not done:** no infrastructure modified, no packages installed, no secrets exposed.

> **Phase 5.1 update (2026-12-09):** See `docs/operations/two-runner-architecture.md` and `docs/operations/execution-leases.md`. A distributed fenced execution lease now exists in `infra_control`; Runner B is installed at `/opt/infra-management`; the exposed owner credential was rotated; an encrypted off-host recovery copy exists in private GitHub repo `muthu-krishnan-dev/vm-saas-recovery`. Automatic failover, health election, and dynamic inventory for B remain out of scope/blocked.

---

## 1) Requirement Classification

| # | Intended requirement | Status | Evidence |
|---|---|---|---|
| 1 | All InstaBox VMs form a generic compute pool, not permanently assigned application servers | **Implemented but not fully tested** | `inventory/hosts.yml` defines `compute_nodes` containing all 6 hosts; `inventory/host_vars/*.yml` define `node` metadata (labels/capabilities/eligibility/maintenance/availability/runtimes/resources). Legacy `applications/databases/workers` groups still exist as “compatibility/preferences” and carry placeholder role vars (`server_tier`, `ansible_user: automation`) that can confuse consumers. No scheduler/policy-enforcement test beyond inventory/syntax/graph tests. |
| 2 | Any eligible VM can act as an Ansible execution runner | **Partially implemented** | All 6 hosts are marked `ansible_runner_eligible: true` and appear in `python3 scripts/select_runner.py` output (`count: 6`, tested). **Actual execution capability is missing on 5/6:** remote check shows only `worker_mgmt` has `ansible` + `ansible-playbook` + repo + `vault-pass` + SSH key. `quick_forest/brave_galaxy/sleepy_crane/warm_brook/vm_lin` have no Ansible, no repo, no secrets. `playbooks/runner_bootstrap.yml` only reports Ansible presence and optionally installs packages when `runner_install_packages=true`; it does **not** install Ansible, clone repo, or provision secrets/certs. |
| 3 | Only one runner is active under normal operation | **Not implemented** | No active-runner election, registry, heartbeat, or lease service. `select_runner.py` only prints a sorted candidate list (prefers `worker_mgmt`) and does not claim/record active ownership. No coordinator/runtime enforcement. |
| 4 | Standby runners remain idle and can automatically wake when needed | **Partially implemented** | Nodes can be idle in concept; `policy/vms.yml` is MANUAL (safe). Wake/lifecycle code exists: `scripts/ensure-running.sh` (wake/resume/start, cooldown wait), `scripts/lifecycle.py` (plan/apply/VM leases). No standby-runner registration, no automatic wake-on-failover, no coordinator trigger, no per-VM API key coverage (`secrets/instabox/` empty). |
| 5 | Future always-on GCP coordinator monitors active runner using WebSocket | **Documented only** | `docs/future-gcp-coordinator.md` and `docs/controller-resilience.md` describe coordinator role/fallback. No code, no WebSocket endpoint, no heartbeat protocol, no GCP component, no authn/authz schema. |
| 6 | If active runner fails, GCP selects and wakes another eligible runner | **Documented only** | Failure/fallback flow described in docs. No health monitor, no failure thresholds, no selection+claim transaction, no wake-on-failover automation. |
| 7 | Replacement runner takes over automation execution | **Not implemented** | No handoff mechanism. `select_runner.py` is informational; no job dispatch, no runner agent, no repo/secret bootstrap on replacement, no takeover command/workflow. |
| 8 | Persistent job queue and distributed leases prevent duplicate execution | **Partially implemented** | `scripts/job_lock.sh` provides a **local** file lock under `state/jobs` (tested: acquire blocks duplicate, release frees). Not a persistent job queue and not distributed. No TTL/renewal/fencing token/cross-VM visibility/job state machine. `scripts/lifecycle.py` “leases” are VM wake-hold leases, not execution leases. |
| 9 | Existing application workloads must continue operating if the Ansible controller or GCP coordinator becomes unavailable | **Implemented but not fully tested** | Architecturally consistent: no app workloads depend on controller; no coordinator exists; diagnostics observed no running app containers. No real workload/chaos test proving continuity during controller/coordinator loss. |
| 10 | Ansible project, inventory and secrets must be recoverable independently of any individual VM | **Partially implemented** | Git repo exists locally (6 commits) and DR docs provide manual recovery steps. **Not independently recoverable today:** no git remote, no off-host backup, secrets (`secrets/vault-pass`, `secrets/ssh/automation_ed25519`, known_hosts) exist only on `worker_mgmt` and are gitignored; other VMs have no repo/secrets; no encrypted escrow/secret manager. Controller loss means repo/secrets loss unless manually copied. |
| 11 | Future Nomad, Docker and Podman adoption should not require redesigning the generic compute-pool model | **Implemented but not fully tested** | Generic node metadata includes runtimes/labels/availability/resources; workload policy schema (`policies/workloads/*.yml`) separates runtime/placement; Docker role isolated; Nomad/Podman design docs exist. No Podman/Nomad integration test (out of scope). Minor drift: legacy role groups/defaults still imply fixed roles. |

**Status summary:** Fully implemented/tested: 0. Implemented but not fully tested: 2 (#1, #9, #11). Partially implemented: 3 (#2, #4, #8, #10). Documented only: 2 (#5, #6). Not implemented: 2 (#3, #7).

---

## 2) Specific Evidence

### `scripts/select_runner.py`
- Reads `inventory/hosts.yml` + `inventory/host_vars/*.yml`; filters `ansible_runner_eligible && enabled && !maintenance`.
- Sorts with `worker_mgmt` first; prints JSON. 
- No liveness probe, no wake, no claim/lease, no dispatch, no state write. Header states “Decision aid only”.

### `scripts/job_lock.sh`
- Local file lock: `state/jobs/<job-id>.lock`; stores job_id/owner/started_at.
- `acquire` fails if lock exists; `release` removes; `status` reports.
- No distributed backend, no TTL/expiry, no renewal/heartbeat, no fencing token. Comment: “Not a distributed coordinator”.

### `playbooks/runner_bootstrap.yml`
- Targets `ansible_runners`, `serial: 1`, `become: true`.
- Checks `ansible --version` and reports status.
- Optional package install only when `runner_install_packages=true` (default false).
- Missing: Ansible install path, repo clone/sync to pinned commit, secrets/cert provisioning, runner registration/heartbeat.

### Inventory / group vars
- `compute_nodes` and `ansible_runners` include all 6: `worker_mgmt`, `quick_forest`, `brave_galaxy`, `sleepy_crane`, `warm_brook`, `vm_lin`.
- Host vars contain node metadata (`enabled`, `maintenance`, `workload_eligible`, `ansible_runner_eligible`, labels, runtimes, resources, availability).
- Drift: legacy groups (`applications/databases/workers/unassigned`) remain with `server_tier` and `ansible_user: automation` defaults; actual remote access uses SSH gateway users (`ibssh_*`) per host.

### Ansible Vault / secrets
- `ansible.cfg`: `vault_password_file=/data/home/infra-management/secrets/vault-pass`, `private_key_file=.../secrets/ssh/automation_ed25519`.
- `inventory/group_vars/all/vault.yml` exists (vault-encrypted, 1003 bytes); `vault.example.yml` tracked.
- `secrets/` ignored by git; `secrets/.gitkeep` tracked. Vault pass and SSH key are local-only, not escrowed.

### Git / backup
- Local repo on `master`, no remote (`git remote -v` empty).
- Commits present (latest: `e3e2cbe feat(architecture): model generic compute pool and runner failover foundation`).
- Dirty working tree at inspection time: modified `policy/vms.yml`, `tests/test_syntax.sh`; untracked docs/tests/playbooks (`docs/compute-pool.md`, `docs/disaster-recovery.md`, `playbooks/preflight.yml`, etc.).
- No backup automation/cron (`crontab` unavailable).

### Tailscale / network
- Tailscale installed+active on all 6 hosts (worker_mgmt 100.73.14.117, quick_forest 100.84.29.32, brave_galaxy 100.77.234.96, sleepy_crane 100.103.94.81, warm_brook 100.79.255.43, vm_lin 100.104.255.93).
- No Tailscale coordination/ACL automation in code.

### Remote runner capability check (observed)
- `worker_mgmt`: `ansible=yes`, `git=yes`, `repo=yes`, `HAS_VAULT`, `HAS_SSH_KEY`.
- `quick_forest/brave_galaxy/sleepy_crane/warm_brook/vm_lin`: `ansible=no`, `git=yes`, `repo=no`, `NO_VAULT`, `NO_SSH_KEY`.

---

## 3) Direct Answers

1. **Can any machine other than the current controller independently execute Ansible?**  
   **No (today).** Only `worker_mgmt` has Ansible binaries, the repo, vault password, and SSH key.

2. **Does the current runner-selection logic actually transfer execution responsibility?**  
   **No.** It only outputs eligible candidates; no claim, lease, dispatch, or handoff.

3. **Does job locking work across different VMs or only locally?**  
   **Only locally** on the same runner filesystem (`state/jobs/*.lock`). No cross-VM/distributed lock.

4. **Can the infrastructure recover if the current controller disappears permanently?**  
   **Not safely with current state.** Nodes/apps remain reachable from another machine *if* repo+secrets are available, but repo has no remote and secrets are only on controller. Recovery is documented but not actually prepared.

5. **Are all required secrets and Git data backed up independently?**  
   **No.** Git has no remote/backup. Vault pass, SSH private key, known_hosts, and provider API keys are not independently escrowed.

6. **Is any current process continuously waking sleeping InstaBox VMs?**  
   **No continuous process found.** `ensure-running.sh` / `make wake` / `make ping` / `lifecycle.py apply` wake only when invoked; `policy/vms.yml` is MANUAL; no cron/systemd timer observed.

7. **What is required to introduce the GCP WebSocket coordinator?**  
   - Git remote + off-host encrypted secret store/escrow.
   - Real runner bootstrap: install Ansible, clone pinned commit, inject secrets/certs, self-health report.
   - Persistent job queue + distributed lease/lock (DB/Redis/etcd/Consul/Postgres/single coordinator store) with TTL/fencing/idempotency.
   - Runner agent: outbound WebSocket to GCP, heartbeat, job accept/ack/progress/result.
   - GCP coordinator service: authn/authz, job API, scheduler, verified InstaBox wake/status adapter, audit log.
   - Per-VM lifecycle credentials (least privilege) and idempotent job definitions.
   - Failover tests: controller vanished, runner mid-job, coordinator down, interrupted destructive-job handling.

---

## 4) Prioritized Roadmap (smallest safe next step first)

| Priority | Step | Risk | Outcome |
|---:|---|---|---|
| 1 | Commit dirty work; add Git remote; create encrypted off-host secret escrow (vault-pass, SSH key, known_hosts, API keys). | Low | Makes recovery independent of controller (closes #10 partially/fully). |
| 2 | Clean inventory drift (legacy role-group defaults vs generic pool; conflicting `ansible_user: automation`), define active-runner state schema, extend runner bootstrap to install Ansible + clone pinned repo (no secrets in git). | Low | Removes ambiguity; prepares real standby runners. |
| 3 | Bootstrap one standby runner canary (e.g., `vm_lin`): secure secret injection out-of-band, run read-only `--syntax-check`/`ping`/`diagnostics` from it. | Medium (secrets handling) | Proves #2 in practice. |
| 4 | Add portable job wrapper: `job_id`, execution record, log capture, distributed lock prototype (shared backend), idempotency guard. | Medium | Moves #8 from local-only toward safe multi-runner. |
| 5 | Verify InstaBox provider API/CLI for per-VM status/wake/start/suspend/cooldown; add least-privilege per-VM keys. | Low/Medium | Enables safe controlled wake (#4/#6 prerequisite). |
| 6 | Build GCP coordinator MVP: HTTPS job queue + runner outbound WebSocket heartbeat/poll, lease TTL/fencing, manual failover trigger (no auto-wake). | Medium | Starts #5/#6/#7 safely. |
| 7 | Add auto-wake failover, health thresholds, interrupted-job recovery rules, chaos/failover tests. | Higher | Productionizes failover. |

**Recommended immediate next step:** Priority 1 (backup/remote/secret escrow) — no VM runtime changes, highest risk reduction.
