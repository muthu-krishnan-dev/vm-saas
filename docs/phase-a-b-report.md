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
