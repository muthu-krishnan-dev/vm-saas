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
- `dashboard/index.html` + `app.css` + `app.js` — dark, responsive
  single-page UI (fleet table/cards, leadership timeline, SVG
  load/memory sparklines from *stored* metric samples only, monitoring
  gaps, failures, read-only recovery queue). Loading, empty, and error
  states are handled in the frontend.

Secret hygiene: registry `connection` blocks (SSH users, hosts, key
references) are stripped by a curated projection
(`public_node`); database errors surface as generic
`database unavailable` (503). The API is GET-only (POST/PUT/DELETE → 405)
and requires a token.

## Run locally

```bash
cd /data/home/infra-management
export DASHBOARD_TOKEN='choose-a-local-token'
python3 scripts/dashboard_server.py            # http://127.0.0.1:8099/
# then open the URL and paste the same token when prompted
# (stored only in sessionStorage for the tab).
```

Options: `--host`, `--port`, `--allow-no-auth` (loopback preview only;
refuses to start without a token otherwise).

### API (all GET, Bearer or `X-Dashboard-Token` auth)

| Endpoint | Content |
|---|---|
| `/api/healthz` | liveness (no auth, no data) |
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
assertion), HTTP behavior (401 without/with wrong token, 405 on
writes, generic 503 on DB failure with no secret leakage, static
serving + traversal rejection), and frontend state wiring checks.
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
- Single shared token (no users/RBAC) — appropriate for this lab;
  put it behind a proper authenticated proxy before any shared hosting.
- Binds loopback by default; do not expose directly to a network.
