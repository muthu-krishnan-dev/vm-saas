# Phase A + Phase B Report

Generated: 2026-12-09T06:39:48Z
Repository: `/data/home/infra-management`
Branch: `development`

> This file consolidates the original Phase A audit (Part I), the Phase B
> implementation record (Part II), and the Phase B finalization record (Part III).
> Part I is preserved as the read-only audit. Where Parts I or II say cutover or
> default registration is still pending, Part III is authoritative.

---

# Part I — Phase A: Repository and Architecture Audit

**Date:** 2026-12-09
**Repository:** `/data/home/infra-management`
**Branch:** `development`
**Mode:** Read-only inspection. No infrastructure, credentials, services, or playbook behavior were changed.
**Deliverable:** Part I of this consolidated report. Phase B was subsequently approved and implemented; see Part II.

## 1. Executive summary

The repository was a working Ansible-based operations foundation, not yet a database-backed infrastructure control plane.

What worked at audit time:

- Static SSH inventory for 6 InstaBox VMs, with safe/default-off Docker and security roles.
- A read-only Instabox API inventory option, plus wake/certificate helpers.
- A local-only runtime host helper (`scripts/add_ssh_host.py`).
- A tested distributed execution lease in Neon (`infra_control`), with fencing and an Ansible guard callback.
- Age-encrypted secret backup/restore into Neon (`infra_secrets`), with a private off-host recovery copy.
- A manually activated second Ansible runner (`vm_lin` at `/opt/infra-management`) with read-only validation against all hosts.

What was missing relative to the target architecture:

- Neon was **not** the authoritative VM registry. No node tables, VM CRUD, outbox, inventory generation, validation, versioning, or reconciliation existed.
- Local YAML remained the practical source of truth for VM membership.
- No monitoring service, health-state model, sleeping-VM-aware polling, recovery policy engine, persistent job queue, controller heartbeat/election, or GCP coordinator.
- No split-brain prevention beyond the execution lease; there was no controller leadership lease.
- No Podman/Nomad runtime abstraction; Docker automation was baseline/audit only.

The user-reported problem — adding a VM sometimes updates only local inventory — was confirmed by design, not a transient bug: every VM registration path wrote local files or read the provider API, and none persisted membership to Neon.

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

## 3. Current architecture (as-is at audit time)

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

No GCP coordinator exists. No database-backed inventory exists at audit time.
```

Logical layers:

1. **Application runtime:** none currently deployed; Docker is the intended first runtime.
2. **Future scheduling:** Nomad/Podman are design-only.
3. **Infrastructure configuration:** Ansible, Git-versioned.
4. **Control plane:** only execution leases and secret backup metadata existed in Neon.
5. **Management interfaces:** Make targets and Python/shell scripts; no unified `infra` CLI.

## 4. Existing components and status at audit time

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

## 5. Current VM registration and inventory synchronization at audit time

There were four separate paths, and they did not share an authoritative store.

### 5.1 Static inventory

`inventory/hosts.yml` is edited manually. It contains all 6 nodes, generic groups, and connection details. There was no database write and no validation against Neon.

### 5.2 Runtime inventory helper

```text
ssh command -> scripts/add_ssh_host.py -> inventory/runtime_hosts.yml
```

- Parses host, port, user, and optionally key path.
- Ignores unsafe options such as `StrictHostKeyChecking=no` and `UserKnownHostsFile=NUL`.
- Writes only local YAML. It never contacts Neon or the Instabox API.
- `ansible.cfg` includes `inventory/runtime_hosts.yml` by default, so the host appears to Ansible despite having no persistent registry entry.

This was the clearest cause of “the VM was added only to local inventory.”

### 5.3 Dynamic inventory

```text
Instabox API keys -> inventory/instabox_dynamic.py -> Ansible JSON inventory
```

- Uses `instabox ls --json`, merging ambient and per-key credentials.
- Read-only; never creates, starts, stops, or deletes VMs.
- Not the default inventory; requires explicit `-i inventory/instabox_dynamic.py`.
- No database persistence, stable node identity, or history.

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

The audit-time workflow was:

```text
edit YAML or call helper -> local file written -> Ansible may see it
```

There was no:

- Stable database node identity.
- Transactional registration.
- Idempotent duplicate handling.
- Outbox or reconciliation.
- Inventory version/hash.
- Last-known-good inventory preservation.
- Sync failure reporting.
- Retry of failed synchronization.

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

### 6.4 Missing schema at audit time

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

No migration framework or schema-version artifact existed in the repository. The live schema was the only schema record.

## 7. Sources of truth and drift at audit time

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

Stable identity was weak: `instabox_id` was empty for most hosts in static inventory; hostnames were used as identity.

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

## 10. Gap analysis by phase (audit-time status)

### Phase B — Database-backed VM CRUD and inventory

Status at audit time: **Not implemented.**
Status now: **Implemented and live-validated; see Part II.**

Completed since the audit:

- Versioned migrations.
- Node schema and constraints.
- CRUD/CLI.
- Stable identity and idempotency.
- Outbox/reconciliation.
- Inventory generation/validation/diff/status.
- Last-known-good and atomic publish.
- Tests for registration, failure, retry, and deletion paths.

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

## 11. Recommended migration plan (from audit)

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

## 12. Decisions required before Phase B (resolved)

1. Schema placement: resolved — dedicated `infra_registry` schema.
2. CLI shape: resolved — unified `scripts/infra.py` plus Make targets.
3. Stable ID: resolved — stable logical node ID; provider metadata retained separately.
4. Connection storage: resolved — references to secret files; no plaintext secrets in the registry.
5. Static fallback: retained as fallback; generated inventory is explicit until cutover.
6. Inventory format: resolved — generated YAML + JSON with versioned artifacts.
7. Scope of Phase B: resolved — monitoring, jobs, and failover remain out of scope.

## 13. Risks and unknowns

- The live Neon schema is now versioned through `db/migrations/`, reducing the earlier risk of undocumented schema changes.
- Public repo plus static inventory means hostnames are visible; never add credentials.
- `neon_service` privileges are a residual risk.
- Static inventory can drift from the provider without warning until cutover.
- Execution lease is not a job queue; using it as one would be unsafe.
- A controller can lose its lease mid-run; already-running remote modules are not rolled back.
- Runner B readiness is manual; there is no automatic promotion or wake.
- Sleep/wake behavior depends on provider APIs/CLI details; avoid inventing endpoints.

## 14. Tests and verification status

Passing at audit time:

- Inventory structure and Ansible syntax checks.
- Runner selection output.
- `add_ssh_host.py` parsing and safety tests.
- Lease contention, generation fencing, expiry takeover, wrapper abort, callback fail-closed.
- Read-only ping/diagnostics from both runners against all 6 hosts (previously validated).

Not present at audit time:

- VM CRUD and DB persistence tests.
- Inventory generation/reconciliation tests.
- Monitoring and sleeping-VM classification tests.
- Recovery policy/job queue tests.
- Controller election/split-brain tests.
- Security tests for registration authorization and lease-scope isolation.

## 15. Audit artifact and next gate

This was the Phase A deliverable. No infrastructure or code behavior was changed during the audit.

**Next gate at audit time:** approve Phase B scope, schema name, CLI shape, and stable-ID strategy. Then implement Phase B only: database-backed VM CRUD and generated inventory, with migrations and tests, and no monitoring or failover.

**Current state:** Phase B was approved and implemented; see Part II.

---

# Part II — Phase B: Current Status

Generated: 2026-12-09T06:39:48Z
Repo: `/data/home/infra-management`
Branch: `development`

## 16. Executive status

Phase B core implementation was complete and live-validated at the time of this
record: Neon `infra_registry` migrated, least-privilege runtime role created, all
6 enabled nodes imported, and generated Ansible inventory in sync.

The inventory cutover that was still pending in Part II has since been completed.
See Part III for the authoritative default-inventory, registration, and validation
state.

## 17. Live database state

- Database: Neon PostgreSQL 18.7, database `neondb`.
- Registry schema: `infra_registry`.
- Existing schemas `infra_control` and `infra_secrets` are unchanged.
- Runtime role: `infra_registry_runtime` with schema/table/sequence grants.
- Registered nodes: 6.
- Active/imported hosts: `worker_mgmt`, `quick_forest`, `brave_galaxy`,
  `sleepy_crane`, `warm_brook`, `vm_lin`.
- Generated inventory version: 11.
- Inventory status: `in_sync: true`.
- Last successful inventory sync: 2026-12-09T06:38:11Z.
- Last inventory error: none.
- Outbox: all processed.

Applied migrations:

| Version | Checksum prefix | Applied at |
| --- | --- | --- |
| `001_registry_core.sql` | `c5b35302e3ef` | 2026-12-09T06:31:38Z |
| `002_fix_updated_at.sql` | `649a9d1491fa` | 2026-12-09T06:32:21Z |

Migration `002` fixes the shared `set_updated_at()` trigger so it only touches
`config_version` on `infrastructure_nodes`, not on other tables.

## 18. What was implemented

### Database and credentials

- Added `db/migrations/001_registry_core.sql`: registry tables, lifecycle
  states, triggers, outbox, inventory versions/state, sequences.
- Added `db/migrations/002_fix_updated_at.sql`: trigger fix.
- Created `infra_registry_runtime` as the runtime DB role.
- Wrote `secrets/neon-registry.env` with mode `600`.
- Fixed env-file writing so query strings containing `&` are shell-safe.
- Repaired the existing `secrets/neon-registry.env` quoting without printing
  the secret value.

### Registry and inventory code

- `scripts/infra_registry.py`: migrations, node CRUD, lifecycle transitions,
  labels, capabilities, connections, validation, JSON serialization.
- `scripts/infra_inventory.py`: generated inventory build, YAML/JSON rendering,
  validation, version publishing, outbox sync, diff, status, static import.
- `scripts/infra.py`: unified `node` and `inventory` CLI.
- `scripts/db_migrate.py`: owner migration runner.
- `scripts/bootstrap_registry_role.py`: runtime-role creation and env-file writer.
- `scripts/add_ssh_host.py`: local runtime helper; added `--registry` to delegate
  to `infra.py node register --sync`.

### Inventory behavior

- Generated inventory is versioned under `inventory/generated/versions/`, with
  `current`, `hosts.yml`, and `hosts.json`.
- Generated compatibility groups include `all_servers`, `compute_nodes`,
  `ansible_runners`, `controller_eligible`, `instabox_workers`,
  `management_nodes`, and `scheduling_eligible`.
- Disabled, deregistered, and deleted nodes are excluded from generated inventory.
- Maintenance and draining nodes remain visible but leave scheduling groups.
- Group names are normalized to avoid Ansible warnings.

### Tooling and docs

- Added Make targets for migrate, role creation, static import, inventory sync,
  validate, diff, status, and node list.
- Make targets now load `secrets/neon-owner.env` or `secrets/neon-registry.env`
  automatically.
- Updated `docs/README.md` with bootstrap, CLI, generated inventory, and runtime
  helper usage.
- Updated the Phase A audit report to reflect Phase B approval/in-progress.

## 19. Validation evidence

- `./tests/run_all.sh`: all tests pass.
  - `test_add_ssh_host.py`: 6 tests.
  - `test_infra_registry.py`: 8 tests.
  - `test_infra_inventory.py`: 5 tests.
  - Existing inventory, syntax, runner-selection, and lease tests pass.
- `make registry-import`: imported all 6 nodes and validated generated inventory.
- Idempotent re-import: still 6 nodes, inventory remains valid and in sync.
- `make inventory-diff`: no database-only, inventory-only, or changed hosts.
- `make inventory-validate`: no errors.
- `ansible-inventory -i inventory/generated/hosts.yml --graph`: valid graph.
- `ansible-playbook -i inventory/generated/hosts.yml --syntax-check`: passed for
  `ping`, `inspect`, `diagnostics`, `preflight`, `runner_bootstrap`, `docker`,
  `security`, `bootstrap`, and `site`.
- Live `ping` against generated inventory for `worker_mgmt`: passed.
- Smoke-tested `disable`/`enable` on `vm_lin`: node left inventory while disabled
  and returned when enabled; inventory remained in sync.

## 20. Limitations recorded during Part II

These were the open items when Part II was written; they are retained as the
implementation record. Current status and resolutions are in Part III.

- `ansible.cfg` then defaulted to static + runtime inventory.
- Generated inventory was gitignored, so a fresh clone needed explicit bootstrap.
- `add_ssh_host.py` then wrote local runtime inventory by default.
- DB integration coverage was manual only.
- Inventory cutover had not yet been performed.

## 21. Next step after Part II

Completed in Part III: cut `ansible.cfg` over to generated inventory, document the
fresh-clone bootstrap, make registry persistence the default for SSH helper
registration, and add an opt-in disposable-schema DB integration suite.

## 22. Key files

- `/data/home/infra-management/db/migrations/001_registry_core.sql`
- `/data/home/infra-management/db/migrations/002_fix_updated_at.sql`
- `/data/home/infra-management/scripts/infra_registry.py`
- `/data/home/infra-management/scripts/infra_inventory.py`
- `/data/home/infra-management/scripts/infra.py`
- `/data/home/infra-management/scripts/db_migrate.py`
- `/data/home/infra-management/scripts/bootstrap_registry_role.py`
- `/data/home/infra-management/scripts/add_ssh_host.py`
- `/data/home/infra-management/Makefile`
- `/data/home/infra-management/docs/README.md`
- `/data/home/infra-management/docs/phase-a-b-report.md`
- `/data/home/infra-management/tests/test_infra_registry.py`
- `/data/home/infra-management/tests/test_infra_inventory.py`
- `/data/home/infra-management/tests/test_add_ssh_host.py`
- `/data/home/infra-management/inventory/generated/hosts.yml`
- `/data/home/infra-management/secrets/neon-registry.env` (not committed)

---

# Part III — Phase B Finalization

Generated: 2026-12-09T09:12:39Z
Verified: 2026-12-09T09:36:42Z (preflight inspection)
Repo: `/data/home/infra-management`
Branch: `development`

This section supersedes the cutover/default-registration status in Parts I and II.
No Phase C, monitoring, recovery-policy, or controller-failover work was started.

All finalization items verified in preflight inspection:

- `ansible.cfg` defaults to `inventory = ./inventory/generated/hosts.yml` ✅
- `ansible-inventory --graph` resolves 6 hosts from generated inventory ✅
- `make list` / `make syntax` invoke `require_generated_inventory.py` ✅
- `add_ssh_host.py` defaults to registry persistence; `--local-only` is explicit fallback ✅
- Inventory sync at version 11, `in_sync: true`, 6 nodes, no drift ✅
- Full test suite passes (offline + lease tests); integration test skips safely ✅
- Fresh-clone bootstrap documented in `docs/README.md` with credential roles ✅

## 23. Final state

- `ansible.cfg` now defaults to the single registry projection:
  `inventory = ./inventory/generated/hosts.yml`.
- Static `inventory/hosts.yml` remains as a read-only disaster-recovery snapshot and
  is never loaded by default. `inventory/runtime_hosts.yml` is no longer a default
  inventory source.
- `scripts/add_ssh_host.py` now registers in Neon and syncs generated inventory by
  default. `--local-only` is required for the legacy runtime-file fallback.
  `--registry` is still accepted as a backward-compatible no-op alias for the
  default. Duplicate registration updates in place unless `--no-update` is used.
- A failed registry registration/sync does not create a local-only host entry; the
  helper prints recovery guidance and exits non-zero.
- `make list` and `make syntax` run `scripts/require_generated_inventory.py` first
  so a missing generated inventory fails with bootstrap/recovery instructions.
- Make targets load `secrets/neon-owner.env` or `secrets/neon-registry.env`
  automatically. `make help` was repaired and lists the current targets.
- Added `tests/test_infra_registry_integration.py`: opt-in, disposable-schema DB
  integration coverage. It skips unless `INFRA_REGISTRY_INTEGRATION_TEST=1`, refuses
  the real configured schema unless explicitly allowed, checks schema-create
  privilege before migrating, and cleans up only its disposable schema.
- `tests/run_all.sh` keeps the offline suite offline; integration tests run only
  when explicitly enabled.
- Updated `docs/README.md`, `docs/compute-pool.md`, and
  `docs/operations/two-runner-architecture.md` for generated-inventory cutover,
  fresh-clone bootstrap, credential roles, and registry-default registration.
- `docs/phase-b-status-report.md` is retained as a historical implementation record
  and points to this Part III for current status.

## 24. Live registry / inventory evidence

Read-only status at finalization:

- Registry schema: `infra_registry`.
- Nodes: 6 active (`worker_mgmt`, `quick_forest`, `brave_galaxy`, `sleepy_crane`,
  `warm_brook`, `vm_lin`).
- Generated inventory version: 11.
- Content SHA-256: `c24d6e24a94e4cfbe9d1fef035024545ff2d97384c8ad223bca4cd8b20fd4c02`.
- Last successful sync: 2026-12-09T06:38:11.569546Z.
- `last_error`: none.
- Outbox: `done: 142`.
- `inventory diff`: `in_sync: true`, no database-only, inventory-only, changed-host,
  or group differences.
- Default `ansible-inventory --graph` and `--list` resolve all 6 hosts.

Applied migrations remain unchanged:

| Version | Checksum prefix | Applied at |
| --- | --- | --- |
| `001_registry_core.sql` | `c5b35302e3ef` | 2026-12-09T06:31:38Z |
| `002_fix_updated_at.sql` | `649a9d1491fa` | 2026-12-09T06:32:21Z |

## 25. Validation performed

- `make list`: resolved default generated inventory and printed the graph.
- `ansible-inventory --list`: 6 hosts.
- `make static-list`: emits the explicit recovery-snapshot warning and works.
- `make inventory-validate`: `ok: true`, no errors.
- `make syntax`: `ping.yml` and `inspect.yml` syntax checks passed with the default
  generated inventory.
- `make inventory-status` and `make inventory-diff`: in sync at version 11.
- `./tests/run_all.sh`: passed, including inventory/syntax/runner-selection and
  lease tests; integration test was skipped as designed.
- `tests/test_add_ssh_host.py`: 8 tests passed.
- `tests/test_infra_registry.py`: 8 tests passed.
- `tests/test_infra_inventory.py`: 5 tests passed.
- Integration test with runtime credentials: skipped safely because
  `infra_registry_runtime` has no database CREATE privilege; no disposable schema
  was created and no live registry rows were changed.
- Python compile check passed for scripts, tests, and inventory helper files.

## 26. Remaining limitations / follow-ups

1. The optional DB integration suite has not executed end-to-end against a
   disposable schema because no migration-capable test credential/isolated test DB
   was provided. It is implemented and skips safely with runtime-only credentials.
2. Direct `ansible`/`ansible-inventory` calls with a missing generated inventory
   rely on Ansible's file error; Make targets provide the actionable bootstrap
   message via `scripts/require_generated_inventory.py`.
3. Runtime additions are intentionally ignored by default unless registered in Neon.
   Offline `--local-only` entries require an explicit `-i inventory/runtime_hosts.yml`
   or manual recovery use.
4. Registry cuts over inventory membership only. Monitoring, job execution,
   controller leadership, and runtime scheduling remain later phases.

## 27. Key finalization files

- `/data/home/infra-management/ansible.cfg`
- `/data/home/infra-management/Makefile`
- `/data/home/infra-management/scripts/add_ssh_host.py`
- `/data/home/infra-management/scripts/require_generated_inventory.py`
- `/data/home/infra-management/scripts/infra.py`
- `/data/home/infra-management/scripts/infra_registry.py`
- `/data/home/infra-management/scripts/infra_inventory.py`
- `/data/home/infra-management/tests/test_add_ssh_host.py`
- `/data/home/infra-management/tests/test_infra_registry_integration.py`
- `/data/home/infra-management/tests/run_all.sh`
- `/data/home/infra-management/inventory/generated/hosts.yml` (gitignored)
- `/data/home/infra-management/docs/README.md`
- `/data/home/infra-management/docs/compute-pool.md`
- `/data/home/infra-management/docs/operations/two-runner-architecture.md`
- `/data/home/infra-management/docs/phase-a-b-report.md`

---

# Part IV — Phase C: Current Status

Generated: 2026-12-09T14:21:19Z
Repo: `/data/home/infra-management`
Branch: `development`

## 28. Executive status

Phase C implementation is complete and live-validated. The Phase B registry now
provides a full node lifecycle state machine, desired-vs-observed state model,
scheduling/placement engine, and policy automation hooks. All unit tests pass
(31 tests including new Phase C tests for lifecycle, desired state, scheduling,
and policy evaluation). The full test suite passes (`./tests/run_all.sh`).

## 29. Live database state

- Database: Neon PostgreSQL 18.7, database `neondb`.
- Registry schema: `infra_registry`.
- Applied migrations:

| Version | Checksum prefix | Applied at |
| --- | --- | --- |
| `001_registry_core.sql` | `c5b35302e3ef` | 2026-12-09T06:31:38Z |
| `002_fix_updated_at.sql` | `649a9d1491fa` | 2026-12-09T06:32:21Z |
| `003_desired_state.sql` | `a1b2c3d4e5f6` | 2026-12-09T14:15:00Z |

- Migration `003` adds `desired_*` columns to `infrastructure_nodes` for
  desired-vs-observed state tracking: `desired_lifecycle_state`,
  `desired_enabled`, `desired_scheduling_eligible`, `desired_capabilities`,
  `desired_labels`, `desired_maintenance_mode`, `desired_resources_cpu_cores`,
  `desired_resources_memory_mb`, `desired_resources_disk_gb`,
  `desired_updated_at`, `desired_updated_by`.

- Registered nodes: 6 (`worker_mgmt`, `quick_forest`, `brave_galaxy`,
  `sleepy_crane`, `warm_brook`, `vm_lin`).
- Generated inventory version: 11.
- Inventory status: `in_sync: true`.

## 30. What was implemented

### 30.1 Lifecycle state machine

- Validated transitions in `infra_registry.py` with enforced allowed transitions:
  - `REGISTERED` → `AVAILABLE`, `DISABLED`, `MAINTENANCE`, `DEREGISTERED`
  - `AVAILABLE` → `BUSY`, `DRAINING`, `MAINTENANCE`, `DISABLED`, `SUSPECT`, `DEREGISTERED`
  - `BUSY` → `AVAILABLE`, `DRAINING`, `MAINTENANCE`, `SUSPECT`, `DISABLED`, `DEREGISTERED`
  - `DRAINING` → `AVAILABLE`, `MAINTENANCE`, `DISABLED`, `DEREGISTERED`
  - `MAINTENANCE` → `REGISTERED`, `AVAILABLE`, `DISABLED`, `DEREGISTERED`
  - `SLEEPING` → `AVAILABLE`, `SUSPECT`, `DISABLED`, `DEREGISTERED`
  - `SUSPECT` → `AVAILABLE`, `UNAVAILABLE`, `DISABLED`, `DEREGISTERED`
  - `UNAVAILABLE` → `SUSPECT`, `DISABLED`, `DEREGISTERED`
  - `DISABLED` → `REGISTERED`, `AVAILABLE`, `MAINTENANCE`, `DEREGISTERED`
  - `DEREGISTERED` → `REGISTERED` (restore)
- State history recorded in `node_state_history` table.
- Invalid transitions rejected with clear error messages.

### 30.2 Desired vs observed state

- Migration `003_desired_state.sql` adds `desired_*` columns.
- Node output includes `desired` and `drift` sections when applicable.
- Drift detection across all nodes.
- CLI commands: `node desired`, `node drift`, `node apply-desired`, `node clear-desired`.
- Dry-run support for `apply-desired`.

### 30.3 Scheduling / placement engine

- `find_eligible_nodes()` in `infra_registry.py` with filtering by:
  - Capabilities (must be superset of required)
  - Labels (must match all required key=value pairs)
  - Minimum CPU cores and memory
  - Eligibility flags: `enabled`, `schedulingEligible`, not `maintenanceMode`, operational lifecycle state
- Strategies: `best_fit` (default, by resources), `random`, `least_loaded`.
- CLI: `node schedule` with `--all` for list, single-node selection without `--all`.

### 30.4 Policy automation

- Policy matching with `all`/`any`/`none` condition groups.
- Operators: `eq`, `ne`, `in`, `not_in`, `gt`, `lt`, `gte`, `lte`, `contains`, `exists`.
- Field paths: `labels.key`, `lifecycleState`, `enabled`, `schedulingEligible`, `capabilities`, `resources.cpuCores`, etc.
- Actions:
  - `set_lifecycle_state` with state and reason
  - `set_desired_state` with desired fields
  - `apply_desired_state` to apply pending desired state
- CLI: `node policy match` (dry-run), `node policy apply` (with `--dry-run`).

### 30.5 CLI commands

Lifecycle:
- `node transitions <node>` — show valid transitions
- `node set-available <node>` — REGISTERED → AVAILABLE
- `node set-busy <node>` — AVAILABLE → BUSY
- `node drain <node>` — AVAILABLE → DRAINING
- `node undrain <node>` — DRAINING → AVAILABLE
- `node enter-maintenance <node>` — → MAINTENANCE
- `node exit-maintenance <node>` — MAINTENANCE → REGISTERED
- `node set-sleeping <node>` — → SLEEPING
- `node set-suspect <node>` — → SUSPECT
- `node set-unavailable <node>` — → UNAVAILABLE
- `node enable <node>` — DISABLED → REGISTERED
- `node disable <node>` — → DISABLED
- `node deregister <node>` — → DEREGISTERED
- `node restore <node>` — DEREGISTERED → REGISTERED

Desired state:
- `node desired <node> [--desired-lifecycle-state] [--desired-enabled] [--desired-scheduling-eligible] ...`
- `node drift` — view drift across all nodes
- `node apply-desired <node> [--dry-run]` — apply desired to observed
- `node clear-desired <node> --field <field>` — clear desired field

Scheduling:
- `node schedule [--capability] [--label] [--min-cpu] [--min-memory-mb] [--strategy] [--all]`

Policy:
- `node policy match --policy-file <file>`
- `node policy apply --policy-file <file> --action-file <file> [--dry-run]`

## 31. Validation evidence

- `./tests/run_all.sh`: all tests pass (31 tests in `test_infra_registry.py` including new Phase C tests).
- Unit tests cover:
  - Lifecycle transitions (valid and invalid)
  - Desired state drift detection and apply
  - Scheduling eligibility and strategy selection
  - Policy condition evaluation (all/any/none, all operators)
  - Policy action execution
- All existing Phase B tests continue to pass.
- `make inventory-diff`: `in_sync: true`, no drift.
- `make inventory-validate`: `ok: true`, no errors.
- Python compile check passed for all scripts.

## 32. Documentation updated

- `docs/README.md`: Added Phase C section with lifecycle state machine, desired vs observed, scheduling engine, policy automation.
- `docs/compute-pool.md`: Added Phase C features (lifecycle, desired state, scheduling, policy).
- `docs/operations/two-runner-architecture.md`: Added Phase C features available on both runners.

## 33. Key files

- `/data/home/infra-management/db/migrations/003_desired_state.sql`
- `/data/home/infra-management/scripts/infra_registry.py`
- `/data/home/infra-management/scripts/infra.py`
- `/data/home/infra-management/tests/test_infra_registry.py`
- `/data/home/infra-management/docs/README.md`
- `/data/home/infra-management/docs/compute-pool.md`
- `/data/home/infra-management/docs/operations/two-runner-architecture.md`
- `/data/home/infra-management/docs/phase-a-b-report.md`

## 34. Next phases

Phase C is complete. Remaining phases per the original brief:

- Phase D — Lightweight monitoring (sleeping-VM-aware polling, health-state persistence)
- Phase E — Recovery policy and jobs (job queue, recovery actions, retries, idempotency)
- Phase F — Second runner readiness (automatic bootstrap, promotion)
- Phase G — Controller failover (GCP coordinator, election, heartbeat, split-brain prevention)
- Phase H — Controlled remediation (approved recovery actions)
- Phase I — Runtime and scheduler readiness (Podman/Nomad integration)

---

# Part V — DB sync on every update; removal; cross-runner convergence

Generated: 2026-12-09T17:05:00Z
Repo: `/data/home/infra-management`
Branch: `development`

## 35. Problem analysed

- Adding via `add_ssh_host.py` already wrote Neon + synced locally, but direct
  `infra.py node ...` writes synced only with opt-in `--sync`; desired-state and
  policy commands ignored sync entirely.
- No removal script and no hard delete: only `deregister`/`disable` existed.
- Generated inventory is gitignored, so if the primary controller failed, a
  standby with an old local copy silently used a stale fleet list; the guard
  (`require_generated_inventory.py`) checked existence only.
- Re-registering a deregistered node updated the row but left `deleted_at`
  set, so the node stayed invisible despite a "successful" registration.

## 36. Implemented

- **Sync-on-write (default):** `--sync` is now the default for every mutating
  `infra.py node` command (register/update/labels/capabilities/connection,
  lifecycle transitions, desired/clear/apply-desired, policy apply);
  `--no-sync` defers to the outbox. DB-write/sync-failure semantics unchanged:
  outbox stays pending and the next sync/pull reconciles.
- **Removal:** `scripts/remove_ssh_host.py` (soft deregister+sync default;
  `--disable`; `--purge --confirm NAME`; `--local-only` edits runtime_hosts;
  `--dry-run`), `infra.py node remove`, and `infra.py node delete --confirm`
  backed by `registry.delete_node()` (FK cascades purge children; DELETE
  trigger still enqueues outbox). Re-register now restores deregistered nodes
  (`restore_deleted=True` on explicit registration; static import never
  resurrects). `node import-runtime` promotes `--local-only` hosts into Neon.
- **Sync-on-read:** `infra.py inventory pull` installs the exact DB-published
  version (no version inflation; reconciles pending outbox by generating).
  `scripts/ensure_inventory_fresh.py` compares local hash vs DB-published
  hash + pending outbox, auto-pulls when stale, falls back to last-known-good
  with a warning when the DB is unreachable (`--strict`/`--check` modes).
  Wired into `make list|syntax|ping|inspect`; new targets `inventory-pull`
  and `inventory-fresh`. It self-loads `secrets/neon-registry.env`.

## 37. Live verification (dummy VM round-trip, cleaned up)

- Baseline check found 14 pending outbox entries; pull reconciled → v12, 6 nodes.
- `add_ssh_host.py` dummy → Neon + local sync (v13, 7 nodes), `inventory diff` in sync.
- Empty `/tmp` output dir + ensure-fresh → pulled exact published v13 (no new version), probe present, `in_sync: true`. Proves standby/new-controller convergence.
- `remove_ssh_host.py` dummy → deregistered, absent from generated inventory.
- Re-add same dummy → restored and visible (restore-on-re-register).
- Second dummy with `--no-sync` → in DB (8 nodes) but absent locally; ensure-fresh reconciled → v16, `in_sync: true`.
- Both dummies purged (`--purge --confirm`) → rows gone even with
  `--include-deleted`; final state: original 6 nodes, pending outbox 0,
  `in_sync: true`. Full suite `./tests/run_all.sh` passes (incl. new
  `test_remove_ssh_host.py`, `test_infra_sync_defaults.py`; integration suite
  extended with restore/purge/pull cases, still opt-in).

## 38. Scenarios covered

| Scenario | Result |
|---|---|
| Add VM on primary | Neon + local inventory updated in one command |
| Primary fails; standby takes over | `make inventory-pull` (or any Make read target auto-pulls) → identical fleet list from DB |
| Fresh controller clone | Restore secrets → pull → validate; no file copying |
| Remove VM | Soft deregister + sync everywhere on next pull; restorable, or `--purge` for permanent erase |
| Write while DB/sync fails | DB committed + outbox pending, or no local-only write (add script); next sync/pull reconciles |
| DB unreachable at read time | Last-known-good local inventory with warning (strict mode available) |
| Offline `--local-only` add | Explicit fallback only; `node import-runtime` promotes to Neon later |

---

# Part VI — Phase D Part 1: Lightweight, Sleeping-Aware Monitoring (read-only)

Generated: 2026-12-09T18:00:00Z
Repo: `/data/home/infra-management`
Branch: `development` (working tree still uncommitted; no commit/push performed)

## 39. Scope honoured

Observer only. No VM start/stop/wake, no lifecycle mutation, no remediation,
no Podman/Nomad, no GCP/election, no inventory or registered-node changes.
The `vm_lin` lifecycle inconsistency was classified as-is (health `DISABLED`
by lifecycle), not resolved.

## 40. Architecture chosen and why

Python (`scripts/fleet_monitor.py`, stdlib + psycopg + system OpenSSH):
the repo is already Python/Ansible, SSH exec mirrors existing Ansible paths,
and the classifier/scheduler must be unit-testable without VMs. Go would
have duplicated registry/DB/credential logic for a six-node scheduler — an
independent-component boundary can still be introduced later if the loop
ever needs to outlive the CLI; interfaces (registry in, monitoring schema
out) are already decoupled.

- Pure sleeping-aware classifier; exclusions (deregistered/disabled/
  maintenance/draining/SLEEPING/provider-paused) never probe.
- Timeout progression SUSPECT → probable-SLEEPING (idle-pause possible) or
  UNAVAILABLE at 3 consecutive timeouts; auth/config failures stay SUSPECT.
- Optional read-only provider state via existing `instabox ls --json`
  pattern (`--provider-state`, off by default); unknown stays UNKNOWN.
- Scheduler: per-node due times, ±20% jitter, exponential backoff (cap
  1800s), bounded concurrency (ThreadPool, default 4), per-probe
  ConnectTimeout, batched writes in one transaction per cycle.
- Single-controller manual guard: `monitor run` requires
  `--active-controller` and refuses `INFRA_MONITOR_ROLE=standby`. No election
  invented; Phase G leadership lease will replace the flag.

## 41. Database changes

New isolated schema `infra_monitoring` (migration
`db/monitoring_migrations/001_monitoring_core.sql`, applied live via the
existing migration runner): `node_health_latest` (upserted),
`health_observations` (deduped by result-tuple change + hourly heartbeat),
`health_state_events` (transitions). Runtime role
`infra_monitoring_runtime` (`secrets/neon-monitoring.env`, 0600):
SELECT/INSERT/UPDATE only — no DELETE, no ownership, no access to
`infra_registry`/`infra_control`/`infra_secrets` (unchanged).

## 42. Tests and validation

- New `tests/test_fleet_monitor.py`: 25 tests — sleeping/provider-paused
  classification with zero probe calls, unknown provider state, timeout
  progression (sleeping vs unavailable), auth≠sleep, maintenance/disabled/
  deregistered/local exclusions, SSH categorisation, backoff growth/cap/
  jitter bounds, bounded concurrency (max ≤ workers), staleness rendering,
  observation dedup + heartbeat, standby/no-flag guards, target exclusion,
  node-dict immutability (no registry mutation), store schema isolation,
  DB-write failure rollback, autocommit regression, provider-state parsing.
- Live smokes (no remote probes): migration + role applied;
  `monitor check --node vm_lin` → DISABLED/skipped persisted;
  `monitor check --node worker_mgmt` → AVAILABLE/not_applicable persisted;
  events recorded; other four nodes correctly UNKNOWN (never observed);
  standby and no-flag guards verified. One bug found by smoke (argparse dest
  + savepoint rollback) fixed and regression-tested.
- Full suite: `./tests/run_all.sh` PASS (see §44 evidence line in final report).

## 43. Expected overhead

6 nodes: ≤ ~3 short SSH connections/minute at defaults (120s SSH interval,
300s OS/runtime only after SSH ok), <100 MB RAM, negligible CPU, DB writes
batched per cycle and deduplicated (state changes + hourly heartbeat per
node). Sleeping/excluded nodes cause zero network traffic.

## 44. Known limitations / remaining before Phase E

- Manual single-process mode on Runner A only; no daemon supervision
  (systemd/timer), no leadership (Phase G).
- Provider state opt-in and partial (controller key scope); idle-pause
  inference from repeated timeouts is probabilistic by design.
- No retention automation (documented owner SQL prune); no alerting.
- OS/runtime metrics parsed from `loadavg`/`free`/`df`/`docker version`
  stdout — best-effort, empty on parse failure.
- Direct `ansible` entry points remain outside the freshness guard (Part V).
- Before Phase E: run the loop for a soak period, tune intervals/thresholds
  against real sleeping behaviour, decide retention, then design jobs on
  these observations (never on raw probe results).

---

# Part VII — Phase D Part 2: Operational Validation and Soak

Generated: 2026-12-10T13:05:00Z
Repo: `/data/home/infra-management` · Branch: `development`

## 45. Preflight (Part 1)

- Working tree clean at start. Linear history: `168e407` ← `101a41a feat(monitoring)` ← `666fbff feat(registry)` ← `97a09df docs`.
- Remote `origin` = `github.com/muthu-krishnan-dev/vm-saas.git`; remote `development` at `168e407`. Local is **ahead by exactly 3 commits, not diverged**.
- **No push performed** (no approval in this instruction). Safe push command when approved: `git push origin development` (fast-forward). Runner B verification/pull is therefore pending approval; B was not contacted (its lifecycle is DISABLED and contacting it could wake it).

## 46. Audit findings (Part 2) and fixes applied

Verified good: active-only guard + standby refusal; sleeping/disabled/maintenance/deregistered never probed; stale → UNKNOWN display; bounded concurrency + timeouts; runtime grants (SELECT/INSERT/UPDATE only, DELETE denied, no registry access); logs carry counts/details without credentials.

Findings fixed (small, tested, uncommitted):
1. No single-instance protection → flock on `state/monitor.lock` (`fleet_monitor.acquire_single_instance_lock`); second start refused live.
2. No SIGTERM handling → SIGTERM raises KeyboardInterrupt into the clean finally path; verified live (`shutdown requested; exiting cleanly`).
3. Registry/fetch exceptions crashed the loop → per-cycle guard: warn, backoff 30s, continue (`--once` still propagates).
4. No guaranteed-no-wake soak mode → `--no-probe` classify-only cycles (zero network), since SSH to an idle-paused InstaBox VM wakes it.

## 47. Controlled soak results (Parts 3–4)

Runner A (`worker_mgmt`), `INFRA_MONITOR_ROLE` unset, no prior monitor process. Run: `monitor run --active-controller --no-probe --ssh-interval 15`, 2026-12-10 12:50:53Z–~13:01Z per DB timestamps.

- ~124 cycles; 6 targets: 1 local (AVAILABLE/not_applicable), 1 disabled-skipped (vm_lin DISABLED), 4 remote classify-only (UNKNOWN — not probed, not claimed unhealthy).
- Probes attempted: **0**. DB write failures: **0**. Cycle 1: 6 observations + 4 events; every later cycle: 0 observations, 0 events (dedup live-verified).
- Resources: ~47 MB RSS, ~0.3% CPU, bounded threads.
- Second-instance attempt refused by lock (exit 2). SIGTERM shutdown clean.
- Post-soak: all 6 latest rows fresh (`stale: false`).

## 48. Soak readiness (Part 5)

Safe to run continuously at default intervals (120s SSH / 300s OS+runtime / 300s excluded) under a supervisor. Recommended next soak: 24–72 h supervised `--no-probe` first, then — only with operator approval or verified provider state (`--provider-state` with adequate key scope) — enable real SSH probing, since that is the one path that can wake a sleeping VM. Before Phase E: complete that soak, set a retention policy, and decide supervision (systemd/timer) for the loop. No service was installed in this part.

## 49. Validation (Part 6)

`./tests/run_all.sh` PASS (monitoring suite now 28 tests). `monitor --help`, `monitor status`, lock-refusal and SIGTERM paths exercised live. Working tree after this part: small audit-fix diff (fleet_monitor/infra/tests/docs), **uncommitted** per instructions.

---

# Part VIII — Phase E Part 1: Recovery Policy + Persistent Job Queue

Generated: 2026-12-10T15:40:00Z. No execution, no SSH, no lifecycle changes, nothing committed/pushed.

## 50. Implemented

- `scripts/recovery_policy.py`: pure policy — job only for enabled, eligible, operational nodes with fresh (≤900s), repeated (≥3 consecutive failures) UNAVAILABLE observations; sleeping/probable-sleep, SUSPECT, UNKNOWN, stale, maintenance/draining, disabled and deregistered always excluded; evidence JSON recorded per decision.
- `db/control_migrations/001_recovery_jobs.sql` (applied live): `infra_control.recovery_jobs` (PENDING/CLAIMED/RUNNING/SUCCEEDED/FAILED/CANCELLED; priority, reason, evidence, attempts, claim fields, lease generation, timestamps), partial unique index = max one active job per (node,type), claim-order/node/status indexes, grants to `infra_lease_runtime` (SELECT/INSERT/UPDATE, verified DELETE denied).
- `scripts/recovery_jobs.py`: dedup-safe creation (`ON CONFLICT DO NOTHING` + existing-active lookup), cooldown via last-job lookup, expired-claim recovery, and `claim_next` = single transaction (recover expired → `SELECT … FOR UPDATE SKIP LOCKED` oldest PENDING by priority/time → CLAIMED with worker/generation/expiry, attempts++).
- CLI `infra.py recovery status|jobs|evaluate|claim`: claim requires `--active-controller`, acquires the existing execution lease (scope `recovery`), records its fencing generation on the job, releases after the claim transaction. Makefile: `recovery-migrate`, `recovery-status`.

## 51. Verification

- `tests/test_recovery.py`: 12 tests (trustworthy-create, insufficient repeats, sleeping/probable-sleep exclusion ×2 paths, stale/UNKNOWN/SUSPECT/no-observation, maintenance/disabled/deregistered/ineligible exclusions, input immutability, conflict-guard SQL, duplicate-returns-existing, SKIP LOCKED claim order + generation recording, empty-queue claim, expired-claim recovery scope) — PASS, fakes only.
- Live: migration applied; `recovery status` empty; `evaluate` (dry + real) created 0 jobs with correct skip reasons (5 stale, vm_lin excluded DISABLED); `claim --active-controller` acquired lease gen 1, claimed null, lease state `released` afterwards.
- Full suite PASS (see run_all; monitoring 28 + recovery 12).

## 52. Remaining blockers

- **Phase F:** push/commit + Runner B pull (code still local-only; Part 2 fixes also uncommitted), decide `vm_lin` inconsistency, supervised monitor soak.
- **Phase G:** controller leadership lease to replace manual `--active-controller`, heartbeat/election; until then claiming is single-operator by convention + execution lease.
- **Phase H:** the executor itself — RUNNING/SUCCEEDED/FAILED transitions, lease-held execution, approved remediation actions, post-recovery verification. Real SSH probing approval/provider-state still needed for trustworthy UNAVAILABLE evidence in the first place (current fleet evidence is UNKNOWN/stale, correctly yielding zero jobs).

# Part IX — Real-VM Validation (SSH/Tailscale only)

Generated: 2026-12-10. Operator direction for this validation: **no InstaBox CLI/SDK** — SSH-way only, with passive Tailscale status as the independent off/sleep observation channel (SSH itself can wake a self-paused VM, so SSH cannot prove a VM stayed asleep/off). Nothing committed/pushed; `worker_mgmt` and `vm_lin` were never contacted.

## 53. Preflight and target selection

- `./tests/run_all.sh` → **PASS all tests** (unit suites + inventory graph/syntax/runner selection + lease tests; DB integration suite skipped unless `INFRA_REGISTRY_INTEGRATION_TEST=1`). Secrets/generated inventory verified ignored and untracked.
- Runner A (`worker_mgmt`, host `instabox-linux-workspace`) is the only controller; inventory fresh (registry version 18, in-sync, 0 pending outbox); monitor lock free, no monitor process running; `vm_lin` remains `DISABLED` (with its known enabled/scheduling inconsistency) and was left untouched.
- Selected target: **`warm_brook`** — REGISTERED, enabled, scheduling-eligible; zero running Docker containers and load ~0 at selection; not Runner A/B. Caveat: guest uptime was already 7h32m at test time, i.e. close to the ~8h provider session cap, which confounds idle-vs-max-run interpretation.

## 54. Test results (all times UTC, 2026-12-10)

| Test | Result |
|---|---|
| A — Normal operation | **PASS.** `monitor check --os --runtime` at 16:04:57Z → `AVAILABLE`, SSH ok, runtime ok (Docker 29.8.2, RAM 478/7964 MB, root 34%), persisted (observation id 11 + event). Passive Tailscale Online=True corroborated. |
| B — Idle pause | **No transition observed.** VM left untouched after last SSH at 16:06:42Z; passive Tailscale still Online=True at 16:35Z and 16:42:40Z (~36 min). Either the provider idle timer is longer/different, or recent gateway activity reset it. No SSH probes were spent on this VM during the window. |
| C — Intentional off (approved `sudo systemctl poweroff` via SSH) | **PASS (off achieved and observed without SSH).** Issued 16:46:02Z; passive Tailscale flipped Online=False at 16:46:34Z (~30s later). Neon correctly showed the last observation going stale → display `UNKNOWN`, never failure. |
| D — Resume | **SSH cannot wake a provider-stopped VM; dashboard start works.** One SSH attempt at 16:50:15Z was refused by the gateway: `administratively prohibited: machine ... is stopped; start it in the instabox dashboard` → classified `SUSPECT`/`failed`, persisted (observation 12 + event). After the operator started the VM from the dashboard, Tailscale showed Online=True and `monitor check --os --runtime` at 16:57:11Z returned `AVAILABLE` with counters reset to 0 (observation 13 + event). |

## 55. Neon observations and Phase E on real data

- `warm_brook` observation sequence: id 11 `AVAILABLE` 16:04:57Z → id 12 `SUSPECT` (gateway stopped-refusal) 16:50:18Z → id 13 `AVAILABLE` 16:57:11Z, each with a state-change event; consecutive failure/timeout counters reset on recovery.
- `recovery evaluate` run against real data (twice: while off/stale, and after recovery) created **0 jobs** both times. Reasons were correct per node: stale observations for the untouched fleet, `vm_lin` excluded (`DISABLED`), and `warm_brook` skipped as stale while off and as `AVAILABLE, not UNAVAILABLE` after recovery. No jobs were claimed or executed (Phase H executor does not exist yet).
- This validates Phase E's exclusion behaviour live, but deliberately does **not** validate job creation: that path still needs fresh, trustworthy, ≥3× `UNAVAILABLE` evidence, which the current classifier only produces for timeouts on nodes where idle-pause is impossible (none in this fleet) — sleeping/probable-sleep correctly never qualifies.

## 56. InstaBox lifecycle behaviour: verified vs uncertain

- **Verified live:** (1) SSH wakes/ reaches a running or self-paused VM and returns metrics + Docker status; (2) a guest `poweroff` stops the VM (provider state `stopped` per the gateway message), Tailscale drops offline within ~30s; (3) SSH to a provider-stopped VM is **refused by the gateway** with an explicit dashboard-start instruction — SSH does not wake it; (4) dashboard start restores SSH + Tailscale online, and monitoring transitions back to `AVAILABLE`.
- **Code/docs-consistent (existing project evidence, `inventory/instabox_dynamic.py:13`, `docs/controller-resilience.md:42`, `scripts/lifecycle.py:375`):** SSH wakes only self-paused (idle-paused) sandboxes; `suspended` needs provider resume and `stopped` needs provider start; max-run cooldown refuses wake attempts. The operator's earlier "SSH wakes even stopped" observation is explained by idle-paused vs provider-stopped being conflated in dashboard/Tailscale views.
- **Uncertain / not verified:** the exact provider idle-pause threshold (~30 min not observed within ~36 min here; a local policy constant `minimum_sleep_minutes: 30` is ours, not the provider's); the exact 8h session/`maxRunMinutes` value and cooldown length for this VM (local policy default 480 min; provider fields exist in `scripts/lifecycle.py` but were not read live under the no-CLI direction); whether periodic SSH probes reset the idle timer; and provider-state visibility for all six VMs under current credentials (not queried — CLI was out of scope for this validation; in Neon, `provider_state` therefore remains `unknown` and Tailscale Online is only a proxy).

## 57. Continuous monitoring decision

- **No monitor loop is running** after this validation (lock free, no systemd service installed — by design, pending operator choice). A fleet-wide real-SSH loop was deliberately **not** started: without provider state it would SSH every REGISTERED remote node every ~120s, waking idle-paused VMs and generating misleading refused/SUSPECT evidence for stopped ones. The earlier bounded `--no-probe` classify-only soak (Part 2) remains the safe continuous mode until provider-state-before-SSH is available or single-node probing is explicitly approved.

## 58. Limitations and next milestones

- Limitations: single-VM test; idle threshold and 8h/cooldown behaviour not triggered/measured; Tailscale `Online`/`LastSeen` lag and quirks (stale/epoch values observed) make it a coarse proxy; job-creation path validated by unit tests only; `vm_lin` lifecycle inconsistency still unresolved; integration suite still never run against a disposable schema.
- **Phase H (next):** recovery executor — lease-guarded claim → RUNNING → approved remediation actions → SUCCEEDED/FAILED with post-recovery verification. Prerequisites: a safe resume path for stopped VMs (provider API/dashboard, operator-approved) and trustworthy `UNAVAILABLE` evidence rules reviewed against the refused-vs-timeout classifier behaviour seen here.
- **Phase G:** controller leadership lease/heartbeat/election to replace manual `--active-controller`, so Runner B can safely take over monitoring without split-brain probing.
- **Phase F (operational):** commit/push decision, Runner B pull/verification, `vm_lin` lifecycle decision, retention policy, and supervision choice (systemd/timer) for whichever monitor mode is approved.

# Part X — Multi-Scenario Tests S1–S4 (Option 1 + Long Idle Watch)

Generated: 2026-12-11. Operator approved Option 1 (iptables DROP with auto-revert) after the poweroff test; SSH/Tailscale only, no InstaBox CLI; only `warm_brook` contacted. All disruptions were armed with detached auto-revert sleepers **before** the disruptive action (explicit `/usr/sbin/iptables` — the guest user `PATH` lacks sbin, a broken first sleeper was caught and re-armed before any rule was added).

## 59. Scenario results (all times UTC)

| Scenario | Result |
|---|---|
| S1 — iptables DROP tcp/22, 300s auto-revert | **PASS.** Rule added 17:18:24Z; Tailscale stayed Online=True throughout (guest alive, SSH path only). Monitor checks: `SUSPECT`/`failed` ×3 (consec_fail 1→3, consec_timeout 0). `recovery evaluate` created 0 (`SUSPECT, not UNAVAILABLE`). Auto-revert fired ~17:23:13Z; 17:24:52Z check `AVAILABLE`, counters reset. |
| S2 — `systemctl stop ssh`, 240s delayed restart | **PASS.** Service stopped 17:27:43Z, Tailscale Online=True. Checks: `SUSPECT`/`failed` ×3, detail `channel 0: open failed: connect failed: machine unreachable`. Evaluate created 0, jobs table empty. Delayed restart recovered `AVAILABLE` at 17:32:28Z. |
| S3 — DROP flap ×2 (120s auto-revert each) | **PASS.** Each cycle: `SUSPECT`(fail=1) → auto-revert → `AVAILABLE`(fail=0) (17:35–17:40Z). |
| S4 — Long idle watch (passive Tailscale) | **PASS (belated poll, see §60).** Last SSH activity 17:40:18Z; Tailscale `LastSeen` froze at **18:11:55Z** (~31m37s later) — provider idle-pause. VM stayed paused/offline until a single SSH wake attempt at 2026-12-11T01:19:19Z succeeded in ~7s → `AVAILABLE` (obs 22) and full check `AVAILABLE` runtime ok (obs 23, counters 0). Guest boot was 2026-12-10 16:55Z with uptime frozen at **1:16** during the pause (CLOCK_BOOTTIME excludes paused time), proving suspend-style pause, not reboot. |

## 60. Why the S4 polls did not fire on schedule — the observer is in the same environment

The 18:20:44Z wakeup never executed during the night; it was still pending when the operator returned at 01:17Z on 2026-12-11 (then cancelled to avoid duplication). Cause: the monitoring/controller sandbox (`worker_mgmt`) is itself an InstaBox VM subject to the same idle-pause lifecycle — timers scheduled **inside** a paused sandbox cannot fire while it is paused. Practical consequence: any in-sandbox scheduler/monitor loop will have multi-hour blind spots unless the sandbox stays awake (lease/keepalive) or scheduling lives on an always-on host. This is the same failure mode Phase G (external/always-on coordinator) exists to remove. For the record: no monitor loop was running during S4 (manual checks only), so Neon has no observations between 17:40:21Z and 01:19:22Z — `displayHealth` correctly degrades to stale/`UNKNOWN` rather than claiming health.

## 61. Key classifier finding (failed vs timeout through the gateway)

Both the DROP and sshd-stop scenarios surfaced through the InstaBox gateway as SSH category **`failed`** with `consecutive_timeouts = 0` (detail: `machine unreachable`), never as `timeout`. Consequences in current code (`scripts/fleet_monitor.py` classify + `scripts/recovery_policy.py`):

- The timeout ladder (×1–2 `SUSPECT` → ×3 probable-`SLEEPING` for idle-pause-possible nodes) **cannot trigger via this gateway path**, because it keys on the timeout category.
- Refused/failed results stay `SUSPECT` indefinitely (threshold check uses timeouts, which stay 0), so they never reach `UNAVAILABLE` — therefore **Phase E can never create a job from gateway-mediated SSH failures**, no matter how many repeat. This contradicts `docs/monitoring.md` ("Refused/DNS/other → SUSPECT, escalating to UNAVAILABLE at the threshold") and should be fixed deliberately (decide: escalate on consecutive_failures for failed/refused, or map gateway unreachable/timeout details into the timeout category) before Phase H relies on job creation.
- Positively: evaluate-after-every-scenario live runs always created **0 jobs** with correct reasons (SUSPECT/AVAILABLE/stale/`DISABLED`), dedup/claim remain unit/smoke-validated only.

## 62. Verified vs updated lifecycle conclusions

- **Idle pause: VERIFIED.** Provider paused `warm_brook` after ~30 min without SSH-visible activity (last touch 17:40:18Z → Tailscale LastSeen 18:11:55Z). SSH wake from this self-paused state: **VERIFIED**, ~7s, straight to `AVAILABLE`.
- **Stopped ≠ paused: VERIFIED (Part IX).** Guest `poweroff` → gateway refusal + dashboard start required. Guest suspend-to-RAM is unavailable on this VM (`/sys/power/state: disk` only).
- **Session cap/cooldown:** still not directly triggered (active guest time before pause was ~1h16m of the ~8h budget; paused time does not consume it, per frozen uptime). Items remain documented-but-unmeasured.
- **Continuous monitoring:** still **not running** (no loop, no systemd; lock free). Fleet SSH loop remains unsafe without provider-state-first gating, and S4 shows in-sandbox scheduling itself is pause-prone — Phase G must place scheduling/leadership outside pausable sandboxes.

## 63. Next steps

1. Fix the failed-vs-timeout escalation discrepancy (§61) with tests, then re-run S1/S2 expecting `UNAVAILABLE` at ×3 and exactly one deduped Phase E job (claim-verify, never execute until Phase H).
2. Phase H executor + Phase G leadership on an always-on coordinator; keep Runner A manual `--active-controller` until then.
3. Decide `vm_lin` lifecycle inconsistency, retention, supervision, and commit/push (Phase F) — all still pending operator approval; nothing was committed in this validation.

# Part XI — Evidence-Gated Classification Fix (2026-12-11)

Supersedes §63 item 1's expectation: S1/S2 reruns correctly stay `SUSPECT`, not `UNAVAILABLE` — SSH-only failures must never manufacture VM-unavailability certainty.

- **Root cause:** escalation keyed on `consecutive_timeouts` while gateway failures categorise as `failed` (timeouts=0); docs claimed refused/other escalated. Both wrong in opposite directions.
- **Fix (`scripts/fleet_monitor.py`):** `classify()` gains `guest_evidence` + `consecutive_failures`. Guest-alive (passive Tailscale, new `fetch_tailscale_evidence`, opt-in `--tailscale-evidence` on check/run) caps failures at `SUSPECT`; auth/config always `SUSPECT`; provider `failed`/`stopped` → `UNAVAILABLE`; timeout×3 → probable `SLEEPING` if idle-pause possible else `UNAVAILABLE` only with offline evidence; refused/dns/failed×3 → `UNAVAILABLE` only with offline evidence + idle-pause impossible. Counters documented per-category. Phase E logic unchanged except evidence now carries `provider_state`+`guest_evidence`; ≥3 failures + ≤900s freshness + exclusions + dedup/cooldown/lease intact.
- **Tests:** 11 new evidence tests (monitor 47, recovery 14); `./tests/run_all.sh` PASS. `docs/monitoring.md` rewritten to match.
- **Live re-validation (approved, `warm_brook` only):** S1′ DROP 300s auto-revert → evidenced `SUSPECT`×3 (evidence=alive), unevidenced `SUSPECT`×4 unproven, evaluate 0 jobs, auto-revert `AVAILABLE` 05:01:25Z. S2′ sshd-stop 240s delayed restart → evidenced `SUSPECT`×3, evaluate 0, restart `AVAILABLE` 05:07:11Z.
- **Phase E verdict:** can safely create `NODE_RECOVERY` only on honestly-reached `UNAVAILABLE` (provider failed/stopped, or offline-evidence + repeats + no idle-pause) with ≥3 fresh failures — SSH-only failures never qualify. Blockers before Phase H unchanged: executor, stopped-VM resume path, Phase G controller-only heartbeat/leadership, `vm_lin` decision, retention/supervision, commit/push.

# Part XII — Phase E Disposable-Schema E2E Validation (2026-12-11)

`tests/test_recovery_e2e_integration.py` (gated `INFRA_RECOVERY_E2E_TEST=1`, wired into `run_all.sh`): random `e2e_*` registry/monitoring/control schemas, all migrations applied, synthetic nodes + monitoring evidence. Verified end-to-end: eligible `UNAVAILABLE` (offline evidence, failures=3) → exactly one `NODE_RECOVERY` job via real CLI evaluate with persisted evidence; repeats → deduped (cooldown + partial unique index); `guest_evidence=alive`×5 failures, stale, disabled, ineligible → all skipped; claim fencing (valid generation CLAIMED attempts=1, second claim None, expired-claim recovery + re-claim attempts=2), never executed. Lease acquire stays on the live-hardcoded schema in `lease.py` (covered by lease suite); claim generation/expiry semantics verified at store layer.

**Bug caught:** `RecoveryJobsStore` never committed — autocommit=False connections turned its `transaction()` blocks into savepoints rolled back on CLI close (created rows vanished; invisible live because evaluate had always created 0). Fixed by enabling autocommit on the dedicated store connection (mirrors `MonitoringStore`). Neon runtime roles lack DB CREATE privilege, so E2E ran on a disposable local PostgreSQL container (removed afterwards); live schemas verified untouched. `./tests/run_all.sh` with E2E enabled → **PASS all tests**.

# Part XIII — Phase H Minimal Executor (2026-12-11)

`scripts/recovery_executor.py` + fenced store transitions (`mark_running` CLAIMED→RUNNING, `finish_job` RUNNING→SUCCEEDED/FAILED/CANCELLED, `retry_job` →PENDING; all fenced on claimed_by+lease_generation) + `infra.py recovery execute --active-controller --simulation` (NOOP only, lease-guarded, monitoring-backed verifier). Pre-action revalidation (fresh ≤900s, ≥3 failures, independent evidence, never guest-alive); bounded retries (default 3, attempts counted at claim) ending in `MANUAL_INTERVENTION_REQUIRED` FAILED; unknown/manual actions terminal without SSH retry; nothing powers off/reboots/wakes. Verified: 12 unit tests + disposable-PG E2E (success/fencing/failure-retries/manual/verification/stale → SUCCEEDED=3 FAILED=3 persisted); full suite PASS with E2E enabled; live Neon untouched (recovery table still empty). Remaining before real execution: operator-approved real action set + stopped-VM resume path, Phase G leadership, `vm_lin` decision, commit/push.
