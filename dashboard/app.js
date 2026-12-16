"use strict";
/* Fleet dashboard frontend: read-only fetches against /api/*. No writes. */
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "—").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function relTime(iso) {
  if (!iso) return "—";
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return esc(iso);
  const secs = Math.max(0, Math.floor((Date.now() - t) / 1000));
  if (secs < 60) return `${secs}s ago`;
  if (secs < 3600) return `${Math.floor(secs / 60)}m ago`;
  if (secs < 86400) return `${Math.floor(secs / 3600)}h ${Math.floor((secs % 3600) / 60)}m ago`;
  return `${Math.floor(secs / 86400)}d ago`;
}
function fmtTime(iso) { return iso ? iso.replace("T", " ").replace(/Z$/, "") + "Z" : "—"; }

async function api(path) {
  const headers = {};
  const urlToken = new URLSearchParams(window.location.search).get("token");
  if (urlToken) sessionStorage.setItem("dashToken", urlToken);
  const token = sessionStorage.getItem("dashToken");
  if (token) headers["X-Dashboard-Token"] = token;
  const resp = await fetch(path, { headers, cache: "no-store", credentials: "include" });
  if (resp.status === 401) {
    window.location.href = "/login.html";
    throw new Error("unauthorized — sign in required");
  }
  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    try { detail += `: ${(await resp.json()).error || ""}`; } catch (e) { /* ignore */ }
    throw new Error(detail);
  }
  return resp.json();
}

function chip(text, cls) { return `<span class="chip ${esc(cls || text)}">${esc(text)}</span>`; }

function evidenceCell(v) {
  const label = { "verified-ssh": "verified · SSH", "local": "verified · local",
    "inferred-tailscale": "inferred · Tailscale", "none": "no evidence" }[v.evidence]
    || `probe · ${v.ssh_state || "?"}`;
  const cls = v.evidence === "verified-ssh" || v.evidence === "local" ? "verified"
    : v.evidence === "inferred-tailscale" ? "inferred" : "sleeping_unknown";
  const age = v.evidence_age_seconds == null ? "" : ` · ${relTime(Date.now() - v.evidence_age_seconds * 1000)}`;
  return `${chip(label, cls)}${v.stale ? " " + chip("STALE", "stale") : ""}<div class="muted">${age ? age.trim() : ""}</div>`;
}

function memCell(v) {
  if (v.memory_used_pct == null) return '<span class="muted">not collected</span>';
  return `<div class="meter"><i style="width:${Math.min(100, v.memory_used_pct)}%"></i></div>${v.memory_used_pct}%`;
}

function dockerCell(v) {
  const parts = [];
  if (v.load1 != null) parts.push(`load ${v.load1}`);
  if (v.runtime_state) parts.push(`runtime ${v.runtime_state}`);
  if (v.docker_server_version) parts.push(`docker ${esc(v.docker_server_version)}`);
  if (v.container_count != null) parts.push(`${v.container_count} containers`);
  else if (v.runtime_state === "ok") parts.push("containers n/c");
  return parts.length ? esc(parts.join(" · ")) : '<span class="muted">not collected</span>';
}

function renderFleet(data) {
  const body = $("fleet-body"); const cards = $("fleet-cards");
  $("fleet-empty").hidden = (data.nodes || []).length > 0;
  body.innerHTML = ""; cards.innerHTML = "";
  for (const v of data.nodes || []) {
    const role = v.role === "controller" ? chip("controller", "controller") : chip("standby", "sleeping_unknown");
    const ts = v.tailscale_ip
      ? `${esc(v.tailscale_ip)}<div class="muted">${v.tailscale_online ? "online" : "offline"}</div>`
      : '<span class="muted">—</span>';
    body.insertAdjacentHTML("beforeend", `<tr>
      <td><strong>${esc(v.display_name || v.node_id)}</strong><div class="vm-id">${esc(v.node_id)}</div>
      <div class="vm-id">${esc(v.instabox_name || "")}</div></td>
      <td>${ts}</td><td>${esc(v.lifecycle_state || "—")}</td>
      <td>${v.health_state ? chip(v.health_state) : '<span class="muted">no data</span>'}
      ${v.failure_category ? `<div class="muted">${esc(v.failure_category)}</div>` : ""}</td>
      <td>${evidenceCell(v)}</td><td>${memCell(v)}</td><td>${dockerCell(v)}</td>
      <td>${v.observed_at ? `${fmtTime(v.observed_at)}<div class="muted">${relTime(v.observed_at)}</div>` : '<span class="muted">never</span>'}</td>
      <td>${role}</td></tr>`);
    cards.insertAdjacentHTML("beforeend", `<div class="vm-card">
      <h4>${esc(v.display_name || v.node_id)} ${role}</h4>
      <div class="vm-id">${esc(v.node_id)} · ${esc(v.lifecycle_state || "")}</div>
      <div>Health: ${v.health_state ? chip(v.health_state) : "no data"}</div>
      <div>Evidence: ${evidenceCell(v)}</div>
      <div>Tailscale: ${esc(v.tailscale_ip || "—")} ${v.tailscale_ip ? (v.tailscale_online ? "(online)" : "(offline)") : ""}</div>
      <div>Memory: ${memCell(v)}</div><div>${dockerCell(v)}</div>
      <div class="muted">Last observed ${v.observed_at ? fmtTime(v.observed_at) : "never"} (${relTime(v.observed_at)})</div>
    </div>`);
  }
}

function sparkline(points, fixedMax) {
  if (!points || !points.length) return "";
  const w = 280, h = 52, pad = 3;
  const maxV = fixedMax ?? Math.max(...points.map((p) => p.v), 0.001);
  const minV = 0;
  const x = (i) => pad + i * ((w - 2 * pad) / Math.max(1, points.length - 1));
  const y = (v) => h - pad - ((v - minV) / (maxV - minV)) * (h - 2 * pad);
  const pts = points.map((p, i) => `${x(i).toFixed(1)},${y(p.v).toFixed(1)}`).join(" ");
  return `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" role="img">
    <polyline points="${pts}" fill="none" stroke="#4f9cf9" stroke-width="1.6"/></svg>`;
}

function renderAll(overview, nodes, leadership, monitoring, recovery) {
  $("generated-at").textContent = `updated ${fmtTime(overview.generated_at)}`;
  // Leader banner
  const leader = overview.leader || {};
  $("leader-name").textContent = leader.active ? (leader.node_id || leader.holder || "unknown") : "No active leader";
  $("leader-detail").textContent = leader.active
    ? `host ${leader.holder || "—"}`
    : "lease expired or absent — failover pending";
  $("leader-gen").textContent = leader.generation ?? "—";
  const rot = overview.rotation || {};
  $("next-handover").textContent = rot.next_handover_at ? fmtTime(rot.next_handover_at) : "—";
  $("next-handover-in").textContent = rot.next_handover_at ? `(${relTime(rot.next_handover_at).replace("ago", "from now")})` : "";
  $("lease-renewed").textContent = leader.lease_renewed_at ? `${fmtTime(leader.lease_renewed_at)} (${relTime(leader.lease_renewed_at)})` : "—";
  $("lease-expires").textContent = leader.expires_at ? `expires ${fmtTime(leader.expires_at)}` : "";
  document.querySelectorAll(".loading").forEach((el) => el.classList.remove("loading"));

  // Stat cards
  const c = overview.counts || {};
  const cards = [
    ["Total VMs", c.total, ""], ["Available", c.available, "ok"],
    ["Unavailable", c.unavailable, c.unavailable ? "bad" : ""],
    ["Sleeping / unknown", c.sleeping_unknown, ""],
    ["Disabled", c.disabled, ""],
    ["Stale evidence", c.stale, c.stale ? "warn" : ""],
  ];
  $("stat-cards").innerHTML = cards.map(([label, value, cls]) =>
    `<div class="stat-card ${cls}"><div class="value">${esc(value ?? 0)}</div><div class="label">${esc(label)}</div></div>`).join("");
  $("awake-note").textContent =
    `Awake now: ${c.awake_total_fresh ?? 0} fresh-available — ${c.awake_verified ?? 0} verified (SSH/local), ` +
    `${c.awake_inferred ?? 0} inferred (passive Tailscale only). Stale rows are excluded from "verified".`;
  $("last-cycle").textContent = overview.last_successful_cycle_at
    ? `Last successful monitoring cycle: ${fmtTime(overview.last_successful_cycle_at)} (${relTime(overview.last_successful_cycle_at)})`
    : "Last successful monitoring cycle: no observations stored yet.";

  renderFleet(nodes);

  // Rotation state + timeline + history
  const rs = leadership.rotation || {};
  const kv = [
    ["State", rs.state], ["Persisted current", rs.current_controller],
    ["Next candidate", rs.next_candidate], ["Last candidate", rs.last_candidate],
    ["Interval", (rs.min_interval_seconds && rs.max_interval_seconds)
      ? `${Math.round(rs.min_interval_seconds / 60)}–${Math.round(rs.max_interval_seconds / 60)} min` : null],
    ["Wake policy", rs.wake_policy],
  ];
  $("rotation-state").innerHTML = kv.map(([k, v]) =>
    `<div class="kv"><div class="kicker">${esc(k)}</div><div class="v">${esc(v ?? "—")}</div></div>`).join("");

  const timeline = leadership.timeline || [];
  $("timeline-empty").hidden = timeline.length > 0;
  const times = timeline.flatMap((s) => [Date.parse(s.start || ""), Date.parse(s.end || "")])
    .filter((t) => !Number.isNaN(t));
  const span = times.length ? Math.max(3600_000, Math.max(...times) - Math.min(...times)) : 3600_000;
  const now = Date.now();
  $("timeline").innerHTML = timeline.map((s) => {
    const start = Date.parse(s.start || "") || (Math.min(...times) || now - span);
    const end = s.end ? Date.parse(s.end) : now;
    const pct = Math.max(4, Math.min(100, ((end - start) / span) * 100));
    return `<div class="tl-segment ${s.current ? "current" : ""}" style="flex:0 0 ${pct.toFixed(1)}%"
      title="${esc(s.node_id || "?")} · ${esc(fmtTime(s.start))} → ${s.end ? esc(fmtTime(s.end)) : "now"}">
      ${esc(s.node_id || "?")}${s.generation_after != null ? ` <span class="gen">g${esc(s.generation_after)}</span>` : ""}</div>`;
  }).join("");

  const history = leadership.history || [];
  $("history-empty").hidden = history.length > 0;
  $("history-body").innerHTML = history.map((h) => `<tr>
    <td>${fmtTime(h.occurred_at)}</td><td>${esc(h.from_controller)}</td>
    <td>${esc(h.to_candidate)}${h.actual_controller && h.actual_controller !== h.to_candidate
      ? ` → <strong>${esc(h.actual_controller)}</strong>` : ""}</td>
    <td>${chip(h.outcome)}</td>
    <td>g${esc(h.generation_before)} → g${esc(h.generation_after)}</td>
    <td>${h.wake_attempted ? chip("wake", "warn") : '<span class="muted">no</span>'}</td></tr>`).join("");

  // Monitoring
  const failures = monitoring.failures || [];
  $("failures-empty").hidden = failures.length > 0;
  $("failures").innerHTML = failures.map((f) => `<div class="fail-item">
    <strong>${esc(f.node_id)}</strong> ${chip(f.health_state || "UNKNOWN")}
    <div class="muted">${esc(f.failure_category || "")} ${esc(f.failure_detail || "")} ·
    obs ${f.observed_at ? fmtTime(f.observed_at) : "—"}${f.stale ? " · STALE" : ""}</div></div>`).join("");

  const gapsAll = Object.entries(monitoring.monitoring_gaps || {})
    .flatMap(([node, gs]) => gs.map((g) => ({ node, ...g })));
  $("gaps-empty").hidden = gapsAll.length > 0;
  $("gaps").innerHTML = gapsAll.slice(0, 8).map((g) => `<div class="gap-item">
    <strong>${esc(g.node)}</strong> gap of ${Math.round(g.gap_seconds / 3600)}h
    <div class="muted">${fmtTime(g.start)} → ${fmtTime(g.end)}</div></div>`).join("");

  const seriesByNode = monitoring.metrics_series || {};
  const chartNodes = Object.entries(seriesByNode).filter(([, s]) =>
    (s.memory_used_pct || []).length || (s.load1 || []).length);
  $("charts-empty").hidden = chartNodes.length > 0;
  $("charts").innerHTML = chartNodes.map(([node, s]) => `<div class="chart-card">
    <h4>${esc(node)}</h4>
    ${s.memory_used_pct?.length ? `<div class="muted">memory used % (stored samples)</div>${sparkline(s.memory_used_pct, 100)}` : ""}
    ${s.load1?.length ? `<div class="muted">load average 1m (stored samples)</div>${sparkline(s.load1, null)}` : ""}
  </div>`).join("");

  const obs = monitoring.observations || [];
  $("obs-empty").hidden = obs.length > 0;
  $("obs-body").innerHTML = obs.slice(0, 25).map((o) => `<tr>
    <td>${fmtTime(o.observed_at)}</td><td>${esc(o.node_id)}</td>
    <td>${o.health_state ? chip(o.health_state) : "—"}</td><td>${esc(o.ssh_state || "—")}</td>
    <td>${esc(o.runtime_state || "—")}</td><td>${esc(o.failure_category || "")}</td></tr>`).join("");

  const events = monitoring.events || [];
  $("events-empty").hidden = events.length > 0;
  $("events").innerHTML = events.slice(0, 8).map((e) => `<div class="event-item">
    <strong>${esc(e.node_id)}</strong> ${esc(e.previous_health || "—")} → ${esc(e.new_health)}
    <span class="muted">· ${fmtTime(e.occurred_at)} ${esc(e.failure_category || "")}</span></div>`).join("");

  // Recovery
  const rc = recovery.counts || {};
  $("recovery-counts").innerHTML = Object.entries(rc).map(([status, n]) =>
    `<div class="stat-card"><div class="value">${esc(n)}</div><div class="label">${esc(status)}</div></div>`).join("");
  const jobs = recovery.jobs || [];
  $("recovery-empty").hidden = jobs.length > 0;
  $("recovery-body").innerHTML = jobs.map((j) => `<tr>
    <td>#${esc(j.job_id)}<div class="muted">${esc(j.job_type)}</div></td>
    <td>${esc(j.node_id)}</td><td>${chip(j.status)}</td><td>${esc(j.attempts)}</td>
    <td>${esc(j.reason)}</td><td>${esc(j.last_error || "")}</td><td>${fmtTime(j.created_at)}</td></tr>`).join("");
}

let refreshing = false;
async function refresh() {
  if (refreshing) return;
  refreshing = true;
  try {
    const [overview, nodes, leadership, monitoring, recovery] = await Promise.all([
      api("/api/overview"), api("/api/nodes"), api("/api/leadership?limit=50"),
      api("/api/monitoring?limit=50"), api("/api/recovery?limit=50"),
    ]);
    $("error-banner").hidden = true;
    renderAll(overview, nodes, leadership, monitoring, recovery);
  } catch (err) {
    $("error-banner").hidden = false;
    $("error-detail").textContent = err.message || String(err);
    document.querySelectorAll(".loading").forEach((el) => el.classList.remove("loading"));
  } finally { refreshing = false; }
}

$("refresh-btn").addEventListener("click", refresh);
$("retry-btn").addEventListener("click", refresh);
setInterval(() => { if ($("auto-refresh").checked) refresh(); }, 60000);
refresh();
