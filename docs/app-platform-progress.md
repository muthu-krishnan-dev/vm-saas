# App platform progress (current dev session)

## Implemented
- Durable platform schema (registry/control) and store helpers.
- Deployment requests, webhook deliveries, ingress desired routes, git sources, secret refs, audit.
- Rust API endpoints for app environments, domains, git sources, secret refs, deployment requests, webhook deliveries, platform audit, ingress routes.
- GitHub webhook endpoint with HMAC SHA-256 verification + dedupe delivery record + deployment request creation.
- Leader-fenced platform service (`scripts/app_platform_service.py`) that bridges deployment requests -> controller operations and reconciles desired ingress routes into local Caddy config.
- Optional Cloudflare DNS reconciler (`APP_DNS_CLOUDFLARE_ENABLED` + apply flag required) that never touches tunnel credentials/routes.
- Next.js Platform screen for requests/domains/routes/git sources/secret refs/webhooks/audit.

## Safety/constraints preserved
- Existing Python controller remains authoritative for deployment execution/claiming/fencing.
- Single leader-owned Cloudflare Tunnel model preserved; no DNS/tunnel mutation by default.
- No Neon migrations applied from this session; no production routing changes.

## Remaining
- Full git clone/build pipeline and image publishing workflow.
- Compose/project execution beyond single-container app spec.
- Full RBAC, environment-scoped secret CRUD UX, backups/log streams/metrics, notifications, OpenAPI parity, and disposable E2E failover tests.
