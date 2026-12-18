# Fleet Management Dashboard (Phase F)

Lightweight **read-only** web dashboard over the existing Neon sources of
truth (registry / monitoring / control). It is a visualization layer only:
it cannot acquire or release leadership, trigger rotation, wake or probe
VMs, execute recovery jobs, or modify any record. The autonomous rotation
service runs independently and is unaffected by this process.

## Architecture

- `scripts/dashboard_server.py` — stdlib-only Python server
  (`ThreadingHTTPServer`, no new dependencies; `psycopg` is the existing
  driver). It reuses the platform's own read paths:
  `infra_registry.list_nodes`, `fleet_monitor.MonitoringStore`
  (`fetch_latest`, `list_observations`, `list_events`),
  `rotation.RotationStore` (`load_state`, `list_history`),
  `recovery_jobs.RecoveryJobsStore` (`counts_by_status`, `list_jobs`), and
  `leadership.leadership_status`. Every connection is opened with
  `default_transaction_read_only=on` on top of the existing
  `secrets/neon-*.env` credentials (server-side only).
- `dashboard-next/out/` — exported Next.js frontend (built from
  `dashboard-next/`): dark, responsive app-router UI with Overview,
  Fleet, Leadership, Monitoring (SVG load/memory sparklines from
  *stored* metric samples only, gaps, failures, state events),
  Recovery, Settings, and sign-in pages. The Python server publishes
  this static export and owns the API/auth routes on the same origin.
  `dashboard/dist/` remains only as a rollback copy of the legacy UI.

Secret hygiene: registry `connection` blocks (SSH users, hosts, key
references) are stripped by a curated projection
(`public_node`); database errors surface as generic
`database unavailable` (503). Data endpoints are read-only GET
(POST/PUT/DELETE → 405); the only POSTs accepted are `/api/login` and
`/api/logout`. Requests require either a username/password session
(HttpOnly cookie) or the legacy `DASHBOARD_TOKEN`.

## Run locally

```bash
cd /data/home/infra-management
(cd dashboard-next && npm ci --no-audit --no-fund && npm run build)
export DASHBOARD_USER='admin'
export DASHBOARD_PASS_HASH="$(printf '%s' 'choose-a-password' | sha256sum | cut -d' ' -f1)"
python3 scripts/dashboard_server.py --static-dir dashboard-next/out
# http://127.0.0.1:8099/ redirects to /overview/, then to /login/ if unauthenticated
```

Credentials can also be placed in `secrets/dashboard.env` as
`DASHBOARD_USER=...` and `DASHBOARD_PASS_HASH=...`. A bcrypt hash
(`$2...`) is accepted when `bcrypt` is installed; otherwise a sha256
hex digest is used with a constant-time comparison. Sessions are
in-memory, expire after 8 hours, and are invalidated on sign-out or
restart. The cookie is `Secure` when the proxy sends
`X-Forwarded-Proto: https` (Cloudflare Tunnel does) and remains
usable on plain loopback for local testing.

The legacy token path is still available for old tunnel links:
`DASHBOARD_TOKEN=...` accepts Bearer, `X-Dashboard-Token`, or
`?token=...`. The frontend stores a URL token in `sessionStorage`
and removes it from the address bar; prefer the login page for new
links because URL tokens leak through browser history and sharing.

Options: `--host`, `--port`, `--static-dir` (or `DASHBOARD_STATIC_DIR`;
defaults to `dashboard/dist` for compatibility), `--allow-no-auth`
(loopback preview only; refuses to start unless a token or password
login is configured). `deploy/deploy_dashboard.sh` builds the Next.js
export and sets `DASHBOARD_STATIC_DIR` to `dashboard/next-dist` in the
systemd unit, so the published dashboard is the new frontend.

### API (all GET, session cookie or Bearer / `X-Dashboard-Token` auth)

| Endpoint | Content |
|---|---|
| `/api/healthz` | liveness (no auth, no data) |
| `/api/auth/status` | auth check for the login page (auth required) |
| `POST /api/login` | username/password → HttpOnly session cookie |
| `POST /api/logout` | clears the session cookie and server-side session |
| `/api/overview` | counts (available/unavailable/sleeping-unknown/disabled/stale), leader + generation, rotation summary, awake verified vs inferred, last cycle |
| `/api/nodes` | all registered VMs merged with latest health, evidence kind (verified-SSH / local / inferred-Tailscale), staleness, Tailscale IP/online, memory/load/docker fields when collected, controller/standby role |
| `/api/leadership` | lease holder/generation/expiry/heartbeat, rotation state, history, timeline segments |
| `/api/rotation?limit=&offset=` | rotation state + paginated handover history (limit clamped 1–200) |
| `/api/monitoring?limit=&node_id=` | recent observations, failures, state events, per-node metric series, monitoring gaps (>2h) |
| `/api/nodes/{id}/observations?limit=` | per-node observations + metric series + gaps |
| `/api/recovery?limit=` | counts by status + recent jobs (read-only) |

Evidence semantics: `verified` = latest row produced by SSH probe (`ok`)
or the local host; `inferred` = passive Tailscale classification
(`ssh_state=skipped`, the current no-probe model); rows older than
900 s (`MonitorConfig.stale_after`) are labelled **STALE** and excluded
from verified-awake counts.

## Tests

`tests/test_dashboard.py` (wired into `tests/run_all.sh`): pure helpers
(freshness boundary, evidence kinds, count buckets, metric extraction
from stored keys only, gap detection, timeline actual-holder,
prefix-insensitive holder mapping), service merges over a fake
read-only provider (empty fleet, stale marking, read-methods-only
assertion), HTTP behavior (401 without/with wrong token, login/logout session
flow, 405 on data writes, generic 503 on DB failure with no secret
leakage, static serving + traversal rejection), and frontend state
wiring checks.
No database or VM contact is needed.

## Limitations

- CPU/load/memory/docker fields only exist where probed-mode
  observations stored them; current no-probe cycles store
  `guest_evidence` only, so charts honestly show "not collected"
  rather than invented values. Container count is shown only if a
  `container_count` metric is ever stored.
- Tailscale IPs/online state come from the dashboard host's local
  `tailscale status --json` (15 s cache); if unavailable, cells are blank.
- Per-request connections to Neon (fine at this fleet scale); no
  caching of DB payloads beyond the Tailscale peer view.
- Single shared account (no per-user identities/RBAC) — appropriate
  for this lab; /login is a simple gate, not a multi-user system.
- Sessions live in process memory; restarting the dashboard signs
  everyone out. Multiple worker processes would need shared storage.
- Legacy `?token=` URLs are retained only for compatibility; avoid
  sharing them because URLs are commonly logged and cached.
- Binds loopback by default; expose only through the authenticated
  tunnel/proxy, never directly to a network.
