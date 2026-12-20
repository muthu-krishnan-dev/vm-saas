# Phase 0 — Architecture & Gap Assessment (application deployment platform)

## Source of truth (inspected)
- Control plane: Python `scripts/leadership.py` (DB lease `infra_control.execution_leases`, scope `controller`, monotonic fencing generation, fail-closed), `lease.py`, `rotation.py`, `recovery_*`, `fleet_monitor.py`, `infra_registry.py`. Single authoritative controller; Runner B standby only; `vm_lin` untouched.
- Registry DB (`db/migrations/`, schema `infra_registry`): nodes/connections/labels/capabilities/inventory outbox (`001`-`003`) + `004_orchestration_registry.sql` (applications, application_placements; desired_state RUNNING/STOPPED/REMOVED; config_version; soft delete).
- Control DB (`db/control_migrations/`, schema `infra_control`): recovery jobs, rotation state, `003_orchestration.sql` (deployment_operations with idempotency_key + active unique + fenced claim/finish, application_observations, scheduling_decisions, reconciliation_decisions, application_events).
- Execution: `scripts/orchestration_executor.py` + `playbooks/orchestration_apply.yml` (Ansible+Docker single-container DEPLOY/STOP/RESTART/REMOVE, env-ref secret injection, output redaction). Validation `orchestration_validation.py`; scheduler `orchestration_scheduler.py`; store/registry `orchestration_store.py`/`orchestration_registry.py`.
- API/UI: `dashboard-rs` (axum) read-only fleet + app read/write request endpoints (create/update/delete + deploy/stop/restart/update control ops) with auth; `dashboard-next` static UI. Leader-only dashboard/tunnel services via `cloudflare_tunnel.py`/`deploy/deploy_dashboard.sh`.
- Ingress today: exactly one Cloudflare Tunnel connector on elected leader (`cloudflare_tunnel.py` polls leadership; token/creds from secrets). Dashboard hostname preserved; no app routing layer.

## Reused (no duplication)
Leadership/fencing, lease, rotation, wake mutex, monitoring, recovery queue, registry/monitoring/control DB split, Ansible+SSH+Docker tooling, existing app/placement/op schemas, idempotent/dedupe+fenced operations, scheduler/reconciler, dashboard auth, tunnel leader-following, secret env-file pattern.

## Gaps (to implement, dev/test only)
- Git/GitHub sources, webhook durable inbox (signature/dedupe/idempotent), commit-tracked builds, registry auth.
- Deployment requests/history tied to commits/builds/images; full lifecycle state machine + rollback/cancel/recovery after leader change.
- Docker Compose/project support (validate, preview, up/down, per-service), networks, build config (Dockerfile/context/args), image pull/build metadata.
- Domains/DNS (Cloudflare API, encrypted token ref), routing model, leader-hosted reverse proxy config (Caddy/Traefik) reconstructed from Neon; domain diagnostics; TLS/WebSocket awareness.
- Environments per app, env vars/secrets CRUD (encrypted refs, redacted), audit events, notifications.
- Volumes/storage/backups/db services (as workloads) metadata + policies.
- Logs/metrics API (bounded), health checks, schedules.
- Full dashboard (apps/envs/deployments/domains/storage/db/backups/templates/activity/settings) + OpenAPI-shaped endpoints.
- Reconciliation for routing/app state; safe wake-on-demand policy; ingress readiness reporting.

## Mandatory ingress architecture (preserved/extended)
Single Cloudflare Tunnel connector owned by current elected leader only. No second tunnel/controller/always-on ingress VM. Leader owns tunnel lifecycle + reverse proxy config + hostname routing + reconciliation. Desired routing persisted in Neon. Acquire: validate generation -> load config -> verify destinations -> reconstruct proxy -> validate -> start/verify tunnel -> verify connectivity -> report readiness. Demote: stop accepting ingress changes -> fence stale updates -> relinquish tunnel ownership. App domains share leader-owned ingress; proxy routes to workers via Tailscale IPs. No DNS changes on leader rotation. Dashboard hostname/routing preserved. Tunnel creds/production routing untouched without approval.

## Safety
No live VM/Neon/Cloudflare prod mutation; no vm_lin; no commits/pushes of prod config; tests local/disposable; migrations additive and reviewed.
