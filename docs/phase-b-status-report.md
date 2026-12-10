> **Historical snapshot.** Current cutover status is in `docs/phase-a-b-report.md` Part III. This file is retained for the Phase B implementation record.

# Phase B Status Report

Generated: 2026-12-09T06:39:48Z
Repo: `/data/home/infra-management`
Branch: `development`

## Executive status

Phase B core implementation is complete and live-validated. Neon `infra_registry`
is migrated, the least-privilege runtime role exists, all 6 enabled nodes are
imported, and generated Ansible inventory is in sync with the database.

The remaining Phase B decision is inventory cutover: `ansible.cfg` still defaults
to static + runtime inventory. The generated registry inventory is validated and
ready, but not yet the default.

## Live database state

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

## What was implemented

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

## Validation evidence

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

## Current limitations

1. `ansible.cfg` still defaults to:
   `./inventory/hosts.yml,./inventory/runtime_hosts.yml`.
   Registry-generated inventory is explicit:
   `-i inventory/generated/hosts.yml`.
2. Generated inventory is ignored by git. A fresh clone must bootstrap the
   registry and run `make inventory-sync` before using generated inventory.
3. `scripts/add_ssh_host.py` still writes local runtime inventory by default.
   Use `--registry` or `infra.py node register` for Neon persistence.
4. Database integration tests are currently manual live smoke tests, not part of
   the default automated suite.
5. Cutover to generated inventory has not been performed.

## Recommended next step

Decide inventory default:

- **Option A (recommended):** cut `ansible.cfg` over to
  `./inventory/generated/hosts.yml`, after documenting the bootstrap requirement
  for fresh clones.
- **Option B:** keep static + runtime as default and continue using generated
  inventory explicitly.

After cutover, add an optional live DB integration test and proceed to the next
phase (monitoring, jobs/recovery, controller failover/runtime abstractions).

## Key files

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
- `/data/home/infra-management/tests/test_infra_registry.py`
- `/data/home/infra-management/tests/test_infra_inventory.py`
- `/data/home/infra-management/tests/test_add_ssh_host.py`
- `/data/home/infra-management/inventory/generated/hosts.yml`
- `/data/home/infra-management/secrets/neon-registry.env` (not committed)
