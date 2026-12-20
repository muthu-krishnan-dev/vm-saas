# Phase G7 — Live Rollout Plan (Orchestration)

## Safety constraints (live environment)

Per the Phase G safety policy, the following are **prohibited** during live rollout:
- No commits/pushes unless explicitly requested by the user
- No live Neon migrations (use disposable localhost Postgres/schema only)
- No VM wake, no SSH into deployment VMs
- No application deployment to real VMs
- No modification of running containers
- Dashboard stays read-only
- Tests use mocks/local/disposable environments only

## Rollout phases

### Phase 1: Local validation (no live infrastructure)

Run all orchestration tests with fakes (no DB, no network):

```bash
cd /data/home/infra-management/dashboard-rs && cargo test
```

Verify the full suite passes:

```bash
cd /data/home/infra-management && bash tests/run_all.sh
```

### Phase 2: Disposable localhost schema validation

Spin up a disposable localhost Postgres instance (e.g., Docker Compose or local pg), apply the orchestration migrations:

```sql
-- db/migrations/004_orchestration_registry.sql  (schema: infra_registry)
-- db/control_migrations/003_orchestration.sql   (schema: infra_control)
```

Run integration tests against the disposable schema (no Neon, no VMs):

```bash
INFRA_REGISTRY_INTEGRATION_TEST=1 \
INFRA_LEADERSHIP_INTEGRATION_TEST=1 \
bash tests/run_all.sh
```

### Phase 3: Dashboard API validation (read-only)

Build and run the Rust dashboard locally against the disposable control/registry schemas. Verify the new endpoints:

```
GET /api/v1/applications          -> list applications (redacted spec)
GET /api/v1/applications/:id      -> single application + placements
GET /api/v1/applications/:id/operations -> deployment operations
GET /api/v1/applications/:id/observations -> latest observations (paginated: ?limit=&offset=)
GET /api/v1/applications/:id/reconciliations -> reconciliation decisions
GET /api/v1/applications/:id/events -> application events
```

All endpoints require auth (session cookie or DASHBOARD_TOKEN) and are GET-only (read-only).

### Phase 4: Coordinator/reconciler dry-run (mocked executor)

Run `Coordinator` and `Reconciler` against the disposable schema with a mocked executor (no Ansible, no VMs). Verify:
- Claim-execute-recovery cycle works end-to-end
- Fencing: a second coordinator with a different generation cannot finish an operation
- Expired claim recovery returns PENDING operations to the queue
- Reconciliation dedup: same dedupe_key does not create duplicate operations

### Phase 5: Live production rollout (when authorized)

When explicitly requested:
1. Apply `003_orchestration.sql` and `004_orchestration_registry.sql` to Neon (`infra_control` and `infra_registry` schemas)
2. Deploy the Rust dashboard binary to fleet VMs (already done for DB fixes)
3. Run the coordinator as a systemd service on the leader VM (scope=`controller` lease)
4. Monitor via `/api/v1/applications` endpoints (read-only)

## Files created/modified

### New Rust files (dashboard-rs/src/orchestration/)
| File | Purpose |
|------|---------|
| `src/orchestration/mod.rs` | Module declaration |
| `src/orchestration/models.rs` | Shared data models (Operation, Application, Placement, ReconciliationDecision, configs) |
| `src/orchestration/coordinator.rs` | G4: leader-fenced claim-execute-recovery loop (traits + PgStore/PgRegistry/AnsibleExecutor + 6 unit tests) |
| `src/orchestration/reconciler.rs` | G5: desired-vs-actual reconciliation with dedup (traits + 9 unit tests) |

### Modified Rust files
| File | Change |
|------|--------|
| `dashboard-rs/src/db.rs` | Added read methods (`applications`, `application_by_id`, `application_placements`, `deployment_operations`, `application_observations`, `latest_observations`) and write methods (`recover_expired_claims`, `claim_next`, `mark_running`, `finish_operation`, `record_reconciliation`, `create_operation_if_absent`, `link_reconciliation_operation`, `mark_reconciliation_resolved`, `insert_observation`, `record_event`, `list_reconciliations`, `list_events`, `get_application`, `list_placements`) |
| `dashboard-rs/src/api.rs` | Added `applications`, `application_by_id`, `application_operations`, `application_observations_api` (paginated), `application_reconciliations`, `application_events` handlers + `redact_application_spec` |
| `dashboard-rs/src/main.rs` | Added `mod orchestration;` + `/api/v1/applications*` routes including `/reconciliations` and `/events` (GET-only, auth middleware) |
| `dashboard-rs/Cargo.toml` | Added `async-trait`, `tempfile` deps |
| `tests/run_all.sh` | Orchestration tests now run via `cargo test` (Rust), not Python |

### Removed Python files (replaced by Rust)
| File | Replacement |
|------|-------------|
| `scripts/orchestration_coordinator.py` | `dashboard-rs/src/orchestration/coordinator.rs` |
| `scripts/orchestration_reconciler.py` | `dashboard-rs/src/orchestration/reconciler.rs` |
| `tests/test_orchestration_coordinator.py` | Rust unit tests in `coordinator.rs::tests` |
| `tests/test_orchestration_reconciler.py` | Rust unit tests in `reconciler.rs::tests` |

## Verification

- `cargo build --release` — clean (dashboard-rs)
- `cargo test` — 15 tests OK (6 coordinator + 9 reconciler)
- `bash tests/run_all.sh` — PASS all tests (Python G1-G3 + full suite)
- `npx tsc --noEmit` — clean (dashboard-next)
- `npx next build` — clean (dashboard-next)

## Phase H — Write API + H9 frontend screens

### New API endpoints

| Endpoint | Method | Purpose |
|----------|--------|---------|
| `/api/v1/applications` | POST | Create application |
| `/api/v1/applications/update` | PATCH | Update application (ID in JSON body) |
| `/api/v1/applications/:id` | DELETE | Soft delete application |
| `/api/v1/applications/:id/deploy` | POST | Create deploy operation |
| `/api/v1/applications/:id/stop` | POST | Create stop operation |
| `/api/v1/applications/:id/restart` | POST | Create restart operation |
| `/api/v1/applications/:id/update` | POST | Update application deploy config |
| `/api/v1/deployments` | GET | Cluster-wide deployment operations |
| `/api/v1/events` | GET | Cluster-wide events |

All write endpoints require auth. Python leader remains authoritative for leadership/fencing/leases.

### New Rust files (Phase H)
| File | Purpose |
|------|---------|
| `dashboard-rs/src/api.rs` | Added `create_application`, `update_application`, `delete_application`, `deploy_application`, `stop_application`, `restart_application`, `update_application_deploy`, `create_deployment_control_operation` handlers + `validate_app_name`, `validate_app_image`, `redact_spec_for_response` helpers; added `deployments`, `events` cluster-wide handlers |
| `dashboard-rs/src/db.rs` | Added `create_application`, `update_application`, `soft_delete_application` write methods |
| `dashboard-rs/src/lib.rs` | Registered write routes + `/api/v1/deployments`, `/api/v1/events` routes |

### New frontend files (Phase H)
| File | Purpose |
|------|---------|
| `dashboard-next/app/applications/[id]/page.tsx` | Application details dynamic route |
| `dashboard-next/app/deployments/page.tsx` | Deployments page |
| `dashboard-next/app/events/page.tsx` | Events page |
| `dashboard-next/app/images/page.tsx` | Images page |
| `dashboard-next/app/volumes/page.tsx` | Volumes page |
| `dashboard-next/app/scheduling/page.tsx` | Scheduling page |
| `dashboard-next/components/sections/ApplicationWizard.tsx` | Multi-step create wizard |
| `dashboard-next/components/sections/ApplicationDetail.tsx` | Application details with tabs |
| `dashboard-next/components/sections/Deployments.tsx` | Cluster-wide deployments table |
| `dashboard-next/components/sections/Events.tsx` | Cluster-wide events table |
| `dashboard-next/components/sections/Images.tsx` | Container images derived from apps |
| `dashboard-next/components/sections/Volumes.tsx` | Volumes derived from app specs |
| `dashboard-next/components/sections/Scheduling.tsx` | Placements + node capacity |

### Modified frontend files (Phase H)
| File | Change |
|------|--------|
| `dashboard-next/components/DashboardShell.tsx` | Added deployments, events, images, volumes, scheduling nav items; applications section |
| `dashboard-next/components/sections/Applications.tsx` | Applications list with search/filter/sort/stats/table |
| `dashboard-next/app/applications/page.tsx` | Applications list route |
| `dashboard-next/app/applications/new/page.tsx` | Create route using ApplicationWizard |

### Safety constraints (unchanged)
- No commits/pushes unless explicitly requested.
- No live Neon migrations.
- No VM wake, no SSH into deployment VMs.
- No app deployment to real VMs.
- No modification of running containers.
- Dashboard stays read-only.
- Tests use mocks/local/disposable environments only.
