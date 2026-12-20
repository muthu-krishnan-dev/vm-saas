# Phase G — Distributed Application Orchestration Platform (Rust)

> All orchestration logic (G4/G5) is implemented in **Rust** (`dashboard-rs/src/orchestration/`).
> Python `orchestration_coordinator.py` / `orchestration_reconciler.py` were removed and
> replaced by Rust modules `coordinator.rs` / `reconciler.rs` with trait-based fakes for tests.

## Existing G1-G3 modules (Python, reused as-is)

| Module | File | Responsibility |
|--------|------|----------------|
| Application registry | `scripts/orchestration_registry.py` | CRUD + placements on `infra_registry.applications` / `application_placements` |
| Scheduler | `scripts/orchestration_scheduler.py` | `schedule(app, replica_index, nodes, ...)` -> decision dict |
| Store | `scripts/orchestration_store.py` | `deployment_operations`, `scheduling_decisions`, `application_observations`, `reconciliation_decisions`, `application_events` in `infra_control` |
| Validation | `scripts/orchestration_validation.py` | `validate_application`, `validate_actual_state`, `config_hash`, `redact_application` |
| Executor (Python) | `scripts/orchestration_executor.py` | Ansible playbook deployment |
| Leadership (Python) | `scripts/leadership.py` | `ControllerLeadership` (fenced lease, scope=`controller`) |

## G4 — `dashboard-rs/src/orchestration/coordinator.rs` (Rust)

**`Coordinator`** — leader-fenced claim-execute-recovery loop.

Traits (constructor-injected, fake-able in tests):
- `Leadership` — `is_leader`, `fencing_generation`, `worker_id`, `heartbeat`
- `Store` — `recover_expired_claims`, `claim_next` (FOR UPDATE SKIP LOCKED), `mark_running`, `finish_operation`, `insert_observation`, `record_event`
- `Registry` — `get_application`, `list_placements`
- `Executor` — `execute(operation, application)` (Ansible via `tokio::process::Command`)

Loop (`run_once`): confirm leader -> heartbeat -> recover expired claims -> claim next op -> resolve node (scheduler or op payload) -> mark RUNNING (fenced) -> execute -> finish SUCCEEDED/FAILED -> record observation + event.

Production wiring: `PgStore`, `PgRegistry`, `AnsibleExecutor` in the same module.

## G5 — `dashboard-rs/src/orchestration/reconciler.rs` (Rust)

**`Reconciler`** — desired-vs-actual reconciliation with dedup.

Traits: `ReconStore` (`latest_observations`, `record_reconciliation`, `create_operation_if_absent`, `link_reconciliation_operation`), `ReconRegistry` (`list_applications`, `get_application`, `list_placements`).

Difference classes: `DESIRED_VS_ACTUAL_STATE_MISMATCH`, `MISSING_PLACEMENT`, `STALE_OBSERVATION`, `CONFIG_HASH_MISMATCH`. Dedup via `dedupe_key` (ON CONFLICT DO NOTHING). Creates operations only for newly-created decisions (`created == true`).

## G6 — Read-only API/dashboard app visibility

### Rust `db.rs`
- `applications(limit, offset)`, `application_by_id(app_id)`, `application_placements(app_id)`
- `deployment_operations(app_id, status, limit)`, `application_observations(app_id)`
- Store writes: `recover_expired_claims`, `claim_next`, `mark_running`, `finish_operation`, `record_reconciliation`, `create_operation_if_absent`, `link_reconciliation_operation`, `mark_reconciliation_resolved`, `insert_observation`, `record_event`, `list_reconciliations`, `list_events`, `latest_observations`, `get_application`, `list_placements`

### Rust `api.rs`
- `GET /api/v1/applications` — list (spec redacted: env values/secret refs stripped)
- `GET /api/v1/applications/:id` — single + placements
- `GET /api/v1/applications/:id/operations` — deployment operations
- `GET /api/v1/applications/:id/observations` — latest observations

### Rust `main.rs`
- Routes registered under `require_auth` + `reject_writes` (GET-only, read-only).

## G7 — Validation, tests, live rollout plan

- Rust unit tests with fakes: `coordinator.rs::tests` (6 tests), `reconciler.rs::tests` (9 tests) — `cargo test`
- `cargo build --release` clean
- `tests/run_all.sh` — full suite (Python G1-G3 + Rust orchestration)
- `docs/orchestration_rollout.md` — live rollout plan (disposable schema, no Neon/VM)

## Safety constraints (live environment)

- No commits/pushes unless explicitly requested.
- No live Neon migrations.
- No VM wake, no SSH into deployment VMs.
- No app deployment to real VMs.
- No modification of running containers.
- Dashboard stays read-only.
- Tests use mocks/local/disposable environments only.

## Phase H — Write API + H9 frontend screens

### Rust write API (`dashboard-rs/src/api.rs`, `dashboard-rs/src/db.rs`, `dashboard-rs/src/lib.rs`)

**db.rs:**
- `create_application(name, description, environment, app_type, image, spec, config_hash, secret_refs, desired_state)` — insert + return app row
- `update_application(app_id, fields...)` — full row merge (owned String/Value params)
- `soft_delete_application(app_id)` — soft delete (sets deleted_at)

**api.rs handlers:**
- `POST /api/v1/applications` — create application (validated name/image, redacted spec in response)
- `PATCH /api/v1/applications/update` — update application (ID in JSON body, field-by-field merge)
- `DELETE /api/v1/applications/:id` — soft delete application
- `POST /api/v1/applications/:id/deploy` — create deploy operation
- `POST /api/v1/applications/:id/stop` — create stop operation
- `POST /api/v1/applications/:id/restart` — create restart operation
- `POST /api/v1/applications/:id/update` — update application deploy config
- `POST /api/v1/deployment_control_operations` — create deployment control operation

**Cluster-wide read API (H9):**
- `GET /api/v1/deployments` — cluster-wide deployment operations (?status= filter)
- `GET /api/v1/events` — cluster-wide events

All write endpoints require auth (session cookie or DASHBOARD_TOKEN). Python leader remains authoritative for leadership/fencing/leases — Rust creates validated persistent requests consumed by the Python executor; Rust does not exec SSH/Docker directly.

### Next.js 14 frontend (`dashboard-next/`)

**Apps section:**
- `/applications/` — list (search, status filter, sorting, stats cards, table) — `components/sections/Applications.tsx`
- `/applications/new` — multi-step create wizard (7 steps: basic info, image, container config, resources, placement, replicas, review) — `components/sections/ApplicationWizard.tsx`
- `/applications/[id]` — details (overview, containers, logs, deployments, resources, configuration, events tabs) — `components/sections/ApplicationDetail.tsx`

**H9 screens:**
- `/deployments` — cluster-wide deployment operations table — `components/sections/Deployments.tsx`
- `/events` — cluster-wide events table — `components/sections/Events.tsx`
- `/images` — container images derived from applications — `components/sections/Images.tsx`
- `/volumes` — volumes derived from application specs — `components/sections/Volumes.tsx`
- `/scheduling` — placements + node capacity — `components/sections/Scheduling.tsx`
- `/fleet` — nodes/workers (existing) — `components/sections/Fleet.tsx`

**Nav:** `DashboardShell.tsx` sidebar includes deployments, events, images, volumes, scheduling.

### Validation & idempotency
- `validate_app_name` — 2-128 chars, alphanumeric/hyphen/underscore
- `validate_app_image` — 1-512 chars
- `redact_spec_for_response` — strips environment values and secret refs from list responses
- Idempotency via `idempotency_key` on deployment control operations (ON CONFLICT DO NOTHING)
