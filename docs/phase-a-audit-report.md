# Phase A — Repository and Architecture Audit

**Date:** 2026-12-09  
**Repository:** `/data/home/infra-management`  
**Branch:** `development`  
**Mode:** Read-only inspection. No infrastructure, credentials, services, or playbook behavior were changed.  
**Deliverable:** This report. Phase B was subsequently approved; implementation is in progress. See `docs/README.md` for the registry/inventory workflow.

---

## 1. Executive summary

The repository is a working Ansible-based operations foundation, not yet a database-backed infrastructure control plane.

What works today:

- Static SSH inventory for 6 InstaBox VMs, with safe/default-off Docker and security roles.
- A read-only Instabox API inventory option, plus wake/certificate helpers.
- A local-only runtime host helper (`scripts/add_ssh_host.py`).
- A tested distributed execution lease in Neon (`infra_control`), with fencing and an Ansible guard callback.
- Age-encrypted secret backup/restore into Neon (`infra_secrets`), with a private off-host recovery copy.
- A manually activated second Ansible runner (`vm_lin` at `/opt/infra-management`) with read-only validation against all hosts.

What is missing relative to the target architecture:

- Neon is **not** the authoritative VM registry. No node tables, VM CRUD, outbox, inventory generation, validation, versioning, or reconciliation exist.
- Local YAML remains the practical source of truth for VM membership.
- No monitoring service, health-state model, sleeping-VM-aware polling, recovery policy engine, persistent job queue, controller heartbeat/election, or GCP coordinator.
- No split-brain prevention beyond the execution lease; there is no controller leadership lease.
- No Podman/Nomad runtime abstraction; Docker automation is baseline/audit only.

The user-reported problem — adding a VM sometimes updates only local inventory — is confirmed by design, not a transient bug: every VM registration path writes local files or reads the provider API, and none persists membership to Neon.

---

## 2. Scope and method

Inspected:

- Git state, branch, commits, working tree.
- `ansible.cfg`, `Makefile`, `requirements.yml`, policy and inventory files.
- Static inventory, group vars, host vars, optional dynamic inventory.
- Playbooks and roles (including Docker and security roles).
- Scripts: lifecycle, leases, runner selection, job locking, secret backup/restore, connectivity, runtime host addition.
- Tests and test runner.
- Documentation set, including gap analysis, architecture, recovery, runner, and lease docs.
- Live Neon catalog via read-only queries: schemas, tables, columns, constraints, roles, row counts.
- Remote runner state as previously validated; no new remote mutation was performed during this audit.

Constraints honored:

- No reboots, power operations, container deletion, volume deletion, firewall/SSH changes, credential rotation, cloud resource creation, Nomad/Podman/Swarm installation, or mass changes.
- No secret values printed.
- No implementation changes made for this phase.

---

## 3. Current architecture (as-is)

```text
Operator / Make / scripts
        |
        +--> inventory/hosts.yml  ----------------------+
        |      static SSH inventory (manual)           |
        |                                              |
        +--> scripts/add_ssh_host.py                    |
        |      writes runtime_hosts.yml (local only)   |
        |                                              |
        +--> inventory/instabox_dynamic.py              |
        |      read-only Instabox API listing          |
        |      (explicit -i only; no persistence)      |
        |                                              |
        +--> policy/vms.yml + scripts/lifecycle.py      |
        |      local policy + local ledger             |
        |                                              |
        +--> infra_control lease DB (Neon)              |
               execution_leases / execution_audit       |
               used by lease.py + run_with_lease.py      |
                                                        |
                                                        v
                                              Ansible controller A
                                              (worker_mgmt, manual)
                                                        |
                                       +----------------+----------------+
                                       |                                 |
                              managed InstaBox VMs                 standby runner B
                              via SSH gateway/tailnet              (vm_lin, manual)
                                                                   no automatic failover

No GCP coordinator exists. No database-backed inventory exists.
```

Logical layers:

1. **Application runtime:** none currently deployed; Docker is the intended first runtime.
2. **Future scheduling:** Nomad/Podman are design-only.
3. **Infrastructure configuration:** Ansible, Git-versioned.
4. **Control plane:** only execution leases and secret backup metadata exist in Neon.
5. **Management interfaces:** Make targets and Python/shell scripts; no unified `infra` CLI.

---

## 4. Existing components and status

| Component | Location | State | Notes |
|---|---|---|---|
| Static inventory | `inventory/hosts.yml` | Working | 6 hosts: `worker_mgmt`, `quick_forest`, `brave_galaxy`, `sleepy_crane`, `warm_brook`, `vm_lin`. All in `compute_nodes` and `ansible_runners`. |
| Host metadata | `inventory/host_vars/*.yml` | Working, static | `node` fields: enabled, maintenance, workload/runner eligibility, labels, runtimes, resources, availability. |
| Group defaults | `inventory/group_vars/all/` | Working | Non-secret defaults, SSH behavior, safety defaults, encrypted vault file. |
| Runtime host helper | `scripts/add_ssh_host.py` | Working | Parses pasted `ssh ...`, writes `inventory/runtime_hosts.yml`. No SSH execution, no DB write. |
| Dynamic inventory | `inventory/instabox_dynamic.py` | Working, read-only | `instabox ls --json`, multi-key, no create/start/stop/delete. Explicit `-i` only. |
| Lifecycle planner | `scripts/lifecycle.py` + `policy/vms.yml` | Working, conservative | All VMs `MANUAL`; local `state/ledger.json`; wake/resume/start/suspend/stop only. No DB. |
| Wake/connectivity | `scripts/ensure-running.sh`, `prepare-fleet.sh`, `verify-connectivity.sh` | Working | Operator-invoked; no continuous polling observed. |
| Execution lease | `infra_control.execution_leases`, `execution_audit`; `scripts/lease.py`, `run_with_lease.py`, `callback_plugins/lease_guard.py` | Implemented and tested | Fenced, expiring, audited. One lease per scope; not a job queue. |
| Local job lock | `scripts/job_lock.sh` | Working | Same-runner only; no TTL, renewal, fencing, or cross-VM authority. |
| Runner selection | `scripts/select_runner.py` | Informational | Sorts eligible nodes; does not claim or transfer execution. |
| Runner bootstrap | `playbooks/runner_bootstrap.yml` | Partial | Checks Ansible and optionally installs packages; does not fully install Ansible, clone pinned repo, or provision secrets. Runner B was bootstrapped manually. |
| Secret backup/restore | `scripts/secret_backup.py`, `secret_restore.py`, `infra_secrets` | Implemented | Age encryption, least-privilege runtime role, off-host private recovery repo. |
| Docker automation | `playbooks/docker.yml`, `roles/docker` | Baseline/audit | Opt-in; no container workload platform. |
| Security audit | security role/playbooks | Present | Apply changes disabled by default. |
| Tests | `tests/run_all.sh` | Passing | Inventory/syntax/runner-selection/add-host/lease tests. No CRUD/monitoring/failover tests. |

---

## 5. Current VM registration and inventory synchronization

There are four separate paths, and they do not share an authoritative store.

### 5.1 Static inventory

`inventory/hosts.yml` is edited manually. It contains all 6 nodes, generic groups, and connection details. There is no database write and no validation against Neon.

### 5.2 Runtime inventory helper

```text
ssh command -> scripts/add_ssh_host.py -> inventory/runtime_hosts.yml
```

- Parses host, port, user, and optionally key path.
- Ignores unsafe options such as `StrictHostKeyChecking=no` and `UserKnownHostsFile=NUL`.
- Writes only local YAML. It never contacts Neon or the Instabox API.
- `ansible.cfg` includes `inventory/runtime_hosts.yml` by default, so the host appears to Ansible despite having no persistent registry entry.

This is the clearest cause of “the VM was added only to local inventory.”

### 5.3 Dynamic inventory

```text
Instabox API keys -> inventory/instabox_dynamic.py -> Ansible JSON inventory
```

- Uses `instabox ls --json`, merging ambient and per-key credentials.
- Read-only; never creates, starts, stops, or deletes VMs.
- Not the default inventory; requires explicit `-i inventory/instabox_dynamic.py`.
- No database persistence, no stable node identity, no history.

### 5.4 Lifecycle planner

```text
policy/vms.yml + provider state + state/ledger.json -> plan/apply
```

- Local ledger, not a database registry.
- All VMs are `MANUAL`; no automatic lifecycle action.
- Not connected to inventory generation or VM CRUD.

### 5.5 Registration workflow gap

The desired workflow is:

```text
validate -> persist in Neon -> commit -> generate inventory -> validate -> publish -> report
```

The current workflow is:

```text
edit YAML or call helper -> local file written -> Ansible may see it
```

There is no:

- Stable database node identity.
- Transactional registration.
- Idempotent duplicate handling.
- Outbox or reconciliation.
- Inventory version/hash.
- Last-known-good inventory preservation.
- Sync failure reporting.
- Retry of failed synchronization.

---

## 6. Live Neon database audit

Observed read-only on 2026-12-09:

- Database: `neondb`, PostgreSQL 18.7.
- Schemas: `infra_control`, `infra_secrets`, `public`.
- No infrastructure-node, inventory, job, monitoring, or controller-leadership tables.

### 6.1 `infra_control`

`execution_leases`:

- `scope` (primary key)
- `job_id` uuid
- `runner_id`
- `lease_owner`
- `generation` bigint, default 1
- `acquired_at`, `renewed_at`, `expires_at`
- `state` default `active`
- `last_error`
- CHECK: `expires_at > acquired_at`

`execution_audit`:

- `audit_id` bigint sequence
- `ts`
- `scope`
- `job_id` uuid
- `generation`
- `runner_id`
- `event`
- `detail` jsonb
- Event CHECK includes `acquire`, `renew`, `release`, `expire`, `preempt`, `abort`.

Observed volume: 35 lease rows and 128 audit rows, including test/smoke entries and an active `cross3` lease on `worker_mgmt`.

### 6.2 `infra_secrets`

Tables: `access_audit`, `backup_items`, `backup_snapshots`, `secret_metadata`, `secret_versions`.

Observed volume: 4 snapshots, 20 items, 5 metadata rows, 20 versions, 6 access-audit rows.

### 6.3 Roles and privileges

- `neondb_owner`: schema/object owner.
- `infra_secrets_runtime`: least-privilege secret backup/restore access.
- `infra_lease_runtime`: SELECT/INSERT/UPDATE leases, SELECT/INSERT audit, sequence use; no DELETE.
- `cloud_admin`: superuser-like role observed; likely Neon platform-managed, but security-relevant.
- `neon_service`: broad privileges including role/database creation and superuser membership; accepted residual risk in current docs, unchanged.

### 6.4 Missing schema

No equivalent of:

- `infrastructure_nodes`
- `node_connections`
- `node_capabilities`
- `node_labels`
- `node_runtime_configurations`
- `node_state_history`
- `node_health_checks`
- `node_maintenance_windows`
- `node_registration_events`
- inventory versions/outbox/reconciliation records
- jobs/job attempts/job events/job locks
- controller leadership/heartbeat tables

No migration framework or schema-version artifact exists in the repository. The live schema is the only schema record.

---

## 7. Sources of truth and drift

Current practical sources:

1. `inventory/hosts.yml` — static membership and connection data.
2. `inventory/runtime_hosts.yml` — runtime additions.
3. `inventory/instabox_dynamic.py` — provider-observed VMs.
4. `inventory/host_vars/*.yml` — node metadata.
5. `inventory/group_vars/*` — defaults.
6. `policy/vms.yml` — lifecycle policy.
7. `state/ledger.json` — local lifecycle ledger (currently absent).
8. Neon `infra_control` — execution ownership only.
9. Neon `infra_secrets` — secret backup metadata only.

Consequences:

- A VM can exist in Ansible but not in any database.
- A lease can reference a scope with no corresponding registered node.
- Host metadata can disagree between host vars, policy, and provider state.
- No detection of stale/deleted provider VMs in static inventory.
- No way to answer authoritatively: “what nodes are in the pool, and what is their identity?”

Stable identity is weak today: `instabox_id` is empty for most hosts in static inventory; hostnames are used as identity.

---

## 8. Execution and controller coordination

### 8.1 Implemented

- Distributed execution lease with:
  - One active lease per scope.
  - Monotonic generation/fencing.
  - Expiry and takeover.
  - Append-only audit.
  - Wrapper renewal and child-process termination on lease loss.
  - Ansible callback that fails closed before the next task.
- All mutating jobs are expected to run through `run_with_lease.py`.
- Runner B can use the least-privilege lease credential.

### 8.2 Not implemented

- No controller leadership lease separate from job execution.
- No heartbeat from active controller.
- No election, promotion, or wake-on-failover.
- No GCP coordinator code or protocol.
- No stale-controller fencing at the controller level.
- No persistent job queue or state machine.
- No per-job idempotency keys, retry policy, or post-recovery verification.
- The lease role can acquire/renew/release any scope; scope discipline is operational, not enforced per scope.

### 8.3 Enforcement boundary

The lease prevents two runners from starting the same scoped job, and the callback stops before the next task on loss. It cannot roll back a remote module already executing. This is documented, but it means the future job system must keep mutating tasks short and idempotent.

---

## 9. Security findings

Positive controls:

- No tracked secrets found; `secrets/` is gitignored.
- Ansible Vault is used; only an example file is tracked.
- SSH host-key checking is enabled globally, with a pinned known-hosts file.
- SSH uses `BatchMode` and `IdentitiesOnly`.
- Lease runtime role has no DELETE.
- Secret backup uses Age; offline recovery identity is not on Runner B.
- No Docker TCP API exposure observed.
- No automatic destructive actions by default.

Risks and gaps:

- **Public repository:** intentional, and no secrets are tracked; however, hostnames and inventory structure are public. Keep credentials strictly out of repo.
- **`StrictHostKeyChecking=accept-new`:** verifies known hosts but trusts new host keys on first contact. Consider pinning keys for managed hosts.
- **`neon_service`:** elevated privileges remain; accepted residual risk. This should be revisited before production-style operation.
- **No DB-backed registration:** registration is not authenticated or audited centrally; local file edits bypass any policy.
- **No inventory validation against secrets/credentials:** a local host entry can point at an arbitrary SSH endpoint.
- **No centralized audit for VM CRUD:** current audit covers leases and secret access, not membership changes.
- **No per-scope lease authorization:** lease role can act on any scope.
- **Controller bootstrap secrets:** Runner B has only the primary Age identity; offline recovery identity is intentionally absent. Recovery requires the off-host private repo and operator action.

---

## 10. Gap analysis by phase

### Phase B — Database-backed VM CRUD and inventory

Status: **Not implemented.**

Missing:

- Versioned migrations.
- Node schema and constraints.
- CRUD/CLI.
- Stable identity and idempotency.
- Outbox/reconciliation.
- Inventory generation/validation/diff/status.
- Last-known-good and atomic publish.
- Tests for registration, failure, retry, and deletion.

### Phase C — Membership, capabilities, policies

Status: **Static only.**

- Metadata exists in host vars, but there is no lifecycle state machine.
- Labels/capabilities are static lists.
- No eligibility/maintenance transitions, desired-vs-observed model, or placement engine.

### Phase D — Lightweight monitoring

Status: **Not implemented.**

- No monitor process, check scheduler, sleeping-VM-aware backoff, health-state persistence, or event pipeline.
- No Go monitor or equivalent.

### Phase E — Recovery policy and jobs

Status: **Partial foundation only.**

- Execution lease exists.
- No job queue, recovery policy engine, retries, idempotency, escalation, or post-recovery verification.

### Phase F — Second runner readiness

Status: **Partially done.**

- Runner B exists with restored secrets and read-only validation.
- Passive/manual only; no automatic bootstrap or promotion.

### Phase G — Controller failover

Status: **Design-only.**

- GCP coordinator and election are documented, not implemented.
- No heartbeat, leadership lease, replacement selection, wake, or split-brain test.

### Phase H — Controlled remediation

Status: **Not implemented.**

- No approved recovery actions.

### Phase I — Runtime and scheduler readiness

Status: **Documentation only.**

- Docker baseline; no Podman/Nomad integration.

---

## 11. Recommended migration plan

### Phase B0 — Preparation

- Freeze the rule: Neon is authoritative; YAML is generated output.
- Choose schema name and least-privilege role (for example, a dedicated `infra_registry` schema/role).
- Add a versioned migration mechanism and baseline the existing `infra_control`/`infra_secrets` schemas.
- Back up current inventory and DB schema metadata.
- Define stable node identity (`instabox_id` where available, otherwise a generated immutable ID).
- Define connection-secret references without plaintext storage.

### Phase B1 — Node registry and CRUD

- Add node, connection, capability, label, runtime, and registration-event tables with constraints/indexes.
- Implement register/get/list/update/enable/disable/maintenance/drain/deregister/restore/validate.
- Make operations idempotent and transactional.
- Add audit records for CRUD.
- Add unit/integration tests against a disposable schema.

### Phase B2 — Inventory projection

- Implement `inventory sync|validate|diff|status`.
- Read from Neon, validate, generate Ansible YAML/JSON, run `ansible-inventory` validation, publish atomically, preserve last-known-good.
- Add outbox/reconciliation for DB-to-inventory updates.
- Report synchronization status and errors.

### Phase B3 — Migration and cutover

- Import the current 6 hosts into Neon idempotently.
- Dual-run: compare generated inventory with static inventory; report drift.
- Cut over the default inventory to generated output only after validation.
- Keep a read-only static fallback for disaster recovery.

### Later phases

Follow the brief’s order: C membership/policies, D monitoring, E jobs/recovery, F runner readiness, G failover, H remediation, I runtime/scheduler boundaries. Do not combine B and G, and do not add monitoring before the registry is authoritative.

---

## 12. Decisions required before Phase B

1. Schema placement: reuse `infra_control` or add a dedicated `infra_registry` schema.
2. CLI shape: extend Python scripts with an `infra` entrypoint, or add Make targets only.
3. Stable ID: use provider `instabox_id` where available; define fallback for missing IDs.
4. Connection storage: reference to secret files/env vars, or an external secret manager; no plaintext.
5. Static fallback: keep `hosts.yml` as a disaster-recovery fallback, or remove after cutover.
6. Inventory format: generated YAML group/host vars vs JSON dynamic inventory script.
7. Scope of Phase B: exclude monitoring, jobs, and failover as required.

---

## 13. Risks and unknowns

- The live Neon schema is the only schema record; without migrations, future changes are hard to audit and roll back.
- Public repo plus static inventory means hostnames are visible; never add credentials.
- `neon_service` privileges are a residual risk.
- Static inventory can drift from the provider without warning.
- Execution lease is not a job queue; using it as one would be unsafe.
- A controller can lose its lease mid-run; already-running remote modules are not rolled back.
- Runner B readiness is manual; there is no automatic promotion or wake.
- Sleep/wake behavior depends on provider APIs/CLI details; avoid inventing endpoints.

---

## 14. Tests and verification status

Passing:

- Inventory structure and Ansible syntax checks.
- Runner selection output.
- `add_ssh_host.py` parsing and safety tests.
- Lease contention, generation fencing, expiry takeover, wrapper abort, callback fail-closed.
- Read-only ping/diagnostics from both runners against all 6 hosts (previously validated).

Not present:

- VM CRUD and DB persistence tests.
- Inventory generation/reconciliation tests.
- Monitoring and sleeping-VM classification tests.
- Recovery policy/job queue tests.
- Controller election/split-brain tests.
- Security tests for registration authorization and lease-scope isolation.

---

## 15. Audit artifact and next gate

This report is the Phase A deliverable. No infrastructure or code behavior was changed.

**Next gate:** approve Phase B scope, schema name, CLI shape, and stable-ID strategy. Then implement Phase B only: database-backed VM CRUD and generated inventory, with migrations and tests, and no monitoring or failover.
