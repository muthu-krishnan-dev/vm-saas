"use strict";
/* Fleet Management Dashboard -- Enhanced JS with Themes, Expandable Details, Modern UX */

// ── Utilities ──────────────────────────────────────────────────────────
const $ = (id) => document.getElementById(id);
const $$ = (sel, root = document) => root.querySelectorAll(sel);
const esc = (s) => String(s ?? "--").replace(/[&<>"']/g, c => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtTime = (iso) => iso ? iso.replace("T", " ").replace(/Z$/, "") + "Z" : "--";
const relTime = (iso) => {
  if (!iso) return "--";
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return esc(iso);
  const secs = Math.max(0, Math.floor((Date.now() - t) / 1000));
  if (secs < 60) return `${secs}s ago`;
  if (secs < 3600) return `${Math.floor(secs / 60)}m ago`;
  if (secs < 86400) return `${Math.floor(secs / 3600)}h ${Math.floor((secs % 3600) / 60)}m ago`;
  return `${Math.floor(secs / 86400)}d ago`;
};
const chip = (text, cls) => `<span class="chip ${esc(cls || text)}">${esc(text)}</span>`;
const meter = (pct, cls = "") => pct == null ? '<span class="muted">--</span>'
  : `<div class="meter ${esc(cls)}"><i style="width:${Math.min(100, Math.max(0, pct))}%"></i></div>${pct}%`;
 
// ── Theme System ───────────────────────────────────────────────────────
const Theme = {
  init() {
    this.select = $("#theme-select");
    this.toggle = $("#theme-toggle");
    this.apply(this.get());
    this.select?.addEventListener("change", () => this.set(this.select.value));
    this.toggle?.addEventListener("click", () => this.cycle());
    this.toggle?.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); this.cycle(); } });
    window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
      if (this.get() === "system") this.apply("system");
    });
  },
  get() { return localStorage.getItem("theme") || "system"; },
  set(v) { localStorage.setItem("theme", v); this.apply(v); if (this.select) this.select.value = v; },
  cycle() { const order = ["system", "dark", "light"]; const i = order.indexOf(this.get()); this.set(order[(i + 1) % 3]); },
  apply(v) {
    const root = document.documentElement;
    const isDark = v === "dark" || (v === "system" && window.matchMedia("(prefers-color-scheme: dark)").matches);
    root.setAttribute("data-theme", v);
    root.style.colorScheme = isDark ? "dark" : "light";
  }
};

// ── Toast System ───────────────────────────────────────────────────────
const Toast = {
  container: null,
  init() { this.container = $("#toast-container"); },
  show(message, type = "info", duration = 4000) {
    if (!this.container) this.init();
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.innerHTML = `<span>${esc(message)}</span>`;
    this.container.appendChild(el);
    setTimeout(() => { el.style.animation = "toastIn 200ms ease-out reverse"; setTimeout(() => el.remove(), 200); }, duration);
  }
};

// ── API Layer ──────────────────────────────────────────────────────────
const API = {
  base: "",
  token: null,
  initToken() {
    const fromUrl = new URLSearchParams(window.location.search).get("token");
    if (fromUrl) {
      sessionStorage.setItem("dashToken", fromUrl);
      const url = new URL(window.location.href);
      url.searchParams.delete("token");
      window.history.replaceState(null, "", url);
    }
    // Only use token from sessionStorage if we don't have a session cookie
    // (cookie auth is handled via credentials: "include")
    this.token = sessionStorage.getItem("dashToken") || null;
  },
  async request(path, options = {}) {
    const headers = { "Cache-Control": "no-store", ...(options.headers || {}) };
    if (options.body && !(options.body instanceof FormData)) {
      headers["Content-Type"] = "application/json";
    }
    // Only add X-Dashboard-Token if we have a token AND no session cookie
    // Cookie auth is handled via credentials: "include"
    const hasSessionCookie = document.cookie.includes("fleet_dashboard_session=");
    if (this.token && !hasSessionCookie) headers["X-Dashboard-Token"] = this.token;
    const resp = await fetch(path, { ...options, headers, credentials: "include" });
    if (resp.status === 401 && path !== "/api/login"
        && !window.location.pathname.includes("login")) {
      const next = encodeURIComponent(window.location.pathname + window.location.search);
      window.location.href = `/login.html?next=${next}`;
      throw new Error("unauthorized");
    }
    if (!resp.ok) {
      let detail = `HTTP ${resp.status}`;
      try { detail += `: ${(await resp.json()).error || ""}`; } catch {}
      throw new Error(detail);
    }
    return resp.json();
  },
  get: (path) => this.request(path),
  post: (path, body) => this.request(path, { method: "POST", body: JSON.stringify(body) }),
  login: (username, password) => this.post("/api/login", { username, password }),
  logout: () => this.post("/api/logout", {}),
  checkAuth: () => this.get("/api/healthz"),
  overview: () => this.request("/api/overview"),
  nodes: () => this.request("/api/nodes"),
  leadership: (limit = 50) => this.request(`/api/leadership?limit=${limit}`),
  rotation: (limit = 50, offset = 0) => this.request(`/api/rotation?limit=${limit}&offset=${offset}`),
  monitoring: (limit = 50, nodeId = null) => this.request(`/api/monitoring?limit=${limit}${nodeId ? `&node_id=${encodeURIComponent(nodeId)}` : ""}`),
  nodeObs: (nodeId, limit = 50) => this.request(`/api/nodes/${encodeURIComponent(nodeId)}/observations?limit=${limit}`),
  recovery: (limit = 50) => this.request(`/api/recovery?limit=${limit}`),
  applications: (limit = 50, offset = 0) => this.request(`/api/v1/applications?limit=${limit}&offset=${offset}`),
  application: (id) => this.request(`/api/v1/applications/${encodeURIComponent(id)}`),
  applicationOperations: (id, limit = 50) => this.request(`/api/v1/applications/${encodeURIComponent(id)}/operations?limit=${limit}`),
  applicationObservations: (id, limit = 50) => this.request(`/api/v1/applications/${encodeURIComponent(id)}/observations?limit=${limit}`),
  healthz: () => this.request("/api/healthz")
};

// ── State ──────────────────────────────────────────────────────────────
const State = {
  data: {},
  activeSection: "overview",
  viewMode: "table",
  autoRefresh: true,
  refreshInterval: null,
  expandedRows: new Set(),
  username: "dashboard",
  init() {
    API.initToken();
    this.token = API.token;
    this.username = sessionStorage.getItem("dashUser") || "dashboard";
    const label = $("user-name");
    if (label) label.textContent = this.username;
    this.autoRefresh = localStorage.getItem("autoRefresh") !== "false";
    const autoRefreshEl = $("#auto-refresh");
    if (autoRefreshEl) autoRefreshEl.checked = this.autoRefresh;
  },
  setToken(t) {
    this.token = t; API.token = t;
    if (t) sessionStorage.setItem("dashToken", t);
    else sessionStorage.removeItem("dashToken");
  },
  clearToken() { this.setToken(null); },
  async logout() {
    try { await API.logout(); } catch {}
    this.setToken(null);
    sessionStorage.removeItem("dashUser");
    window.location.href = "/login.html";
  }
};

// ── Rendering ──────────────────────────────────────────────────────────
const Render = {
  evidenceCell(v) {
    const map = { "verified-ssh": "verified · SSH", "local": "verified · local",
      "inferred-tailscale": "inferred · Tailscale", "none": "no evidence" };
    const label = map[v.evidence] || `probe · ${v.ssh_state || "?"}`;
    const cls = v.evidence === "verified-ssh" || v.evidence === "local" ? "verified"
      : v.evidence === "inferred-tailscale" ? "inferred" : "sleeping";
    const age = v.evidence_age_seconds == null ? "" : ` <span class="muted">(${relTime(Date.now() - v.evidence_age_seconds * 1000)})</span>`;
    const stale = v.stale ? ' <span class="chip stale">STALE</span>' : "";
    return `<span class="chip ${cls}">${esc(label)}</span>${age}${stale}`;
  },
  memCell(v) { return meter(v.memory_used_pct, v.memory_used_pct != null && v.memory_used_pct > 80 ? "warn" : v.memory_used_pct > 90 ? "danger" : ""); },
  dockerCell(v) {
    const parts = [];
    if (v.load1 != null) parts.push(`load ${v.load1}`);
    if (v.runtime_state) parts.push(`runtime ${v.runtime_state}`);
    if (v.docker_server_version) parts.push(`docker ${esc(v.docker_server_version)}`);
    if (v.container_count != null) parts.push(`${v.container_count} containers`);
    else if (v.runtime_state === "ok") parts.push("containers n/c");
    return parts.length ? esc(parts.join(" · ")) : '<span class="muted">not collected</span>';
  },
  tsCell(v) {
    if (!v.tailscale_ip) return '<span class="muted">--</span>';
    return `<div class="vm-tailscale"><span class="ts-ip">${esc(v.tailscale_ip)}</span><span class="ts-status ${v.tailscale_online ? "online" : "offline"}">${v.tailscale_online ? "online" : "offline"}</span></div>`;
  },
  fleetRow(v) {
    const role = v.role === "controller" ? chip("controller", "controller") : chip("standby", "sleeping");
    const isExpanded = State.expandedRows.has(v.node_id);
    return `<tr data-node="${esc(v.node_id)}" class="${isExpanded ? "expanded" : ""}">
      <td>
        <strong class="vm-name">${esc(v.display_name || v.node_id)}</strong>
        <div class="vm-id">${esc(v.node_id)}</div>
        <div class="vm-id">${esc(v.instabox_name || "")}</div>
      </td>
      <td>${this.tsCell(v)}</td>
      <td>${esc(v.lifecycle_state || "--")}</td>
      <td>${v.health_state ? chip(v.health_state) : '<span class="muted">no data</span>'}${v.failure_category ? `<div class="muted">${esc(v.failure_category)}</div>` : ""}</td>
      <td>${this.evidenceCell(v)}</td>
      <td>${this.memCell(v)}</td>
      <td>${this.dockerCell(v)}</td>
      <td>${v.observed_at ? `${fmtTime(v.observed_at)}<div class="muted">${relTime(v.observed_at)}</div>` : '<span class="muted">never</span>'}</td>
      <td>${role}</td>
    </tr>`;
  },
  fleetCard(v) {
    const role = v.role === "controller" ? chip("controller", "controller") : chip("standby", "sleeping");
    return `<div class="vm-card" data-node="${esc(v.node_id)}">
      <div class="vm-card-header"><h4>${esc(v.display_name || v.node_id)} ${role}</h4></div>
      <div class="vm-meta">
        <div class="meta-row"><span class="meta-label">Node ID</span><span class="meta-value">${esc(v.node_id)}</span></div>
        <div class="meta-row"><span class="meta-label">Instabox</span><span class="meta-value">${esc(v.instabox_name || "--")}</span></div>
        <div class="meta-row"><span class="meta-label">Lifecycle</span><span class="meta-value">${esc(v.lifecycle_state || "--")}</span></div>
        <div class="meta-row"><span class="meta-label">Health</span><span class="meta-value">${v.health_state ? chip(v.health_state) : "no data"}</span></div>
        <div class="meta-row"><span class="meta-label">Evidence</span><span class="meta-value">${this.evidenceCell(v)}</span></div>
        <div class="meta-row"><span class="meta-label">Tailscale</span><span class="meta-value">${this.tsCell(v)}</span></div>
        <div class="meta-row"><span class="meta-label">Memory</span><span class="meta-value">${this.memCell(v)}</span></div>
        <div class="meta-row"><span class="meta-label">Docker</span><span class="meta-value">${this.dockerCell(v)}</span></div>
        <div class="meta-row"><span class="meta-label">Last Obs</span><span class="meta-value muted">${v.observed_at ? `${fmtTime(v.observed_at)} (${relTime(v.observed_at)})` : "never"}</span></div>
      </div>
    </div>`;
  },
  overview(data) {
    const c = data.counts || {};
    const leader = data.leader || {};
    const rot = data.rotation || {};

    const cards = [
      ["Total VMs", c.total, ""],
      ["Available", c.available, "ok"],
      ["Unavailable", c.unavailable, c.unavailable ? "danger" : ""],
      ["Sleeping / Unknown", c.sleeping_unknown, ""],
      ["Disabled", c.disabled, ""],
      ["Stale Evidence", c.stale, c.stale ? "warn" : ""]
    ];

    $("#stat-cards").innerHTML = cards.map(([label, value, cls]) =>
      `<div class="stat-card ${cls}"><div class="value">${esc(value ?? 0)}</div><div class="label">${esc(label)}</div></div>`).join("");

    $("#awake-note").innerHTML = `Awake now: <strong>${c.awake_total_fresh ?? 0}</strong> fresh-available -- ${c.awake_verified ?? 0} verified (SSH/local), ${c.awake_inferred ?? 0} inferred (passive Tailscale). Stale rows excluded from verified.`;
    $("#last-cycle").textContent = data.last_successful_cycle_at ? `Last successful monitoring cycle: ${fmtTime(data.last_successful_cycle_at)} (${relTime(data.last_successful_cycle_at)})` : "Last successful monitoring cycle: no observations stored yet.";
    $("#next-rotation").textContent = rot.next_handover_at ? `${fmtTime(rot.next_handover_at)} (${relTime(rot.next_handover_at).replace("ago", "from now")})` : "--";

    // Leader banner
    const active = leader.active;
    $("#leader-display").textContent = active ? (leader.node_id || leader.holder || "unknown") : "No active leader";
    $("#leader-detail").textContent = active ? `host ${leader.holder || "--"}` : "lease expired or absent -- failover pending";
    $("#leader-gen-main").textContent = leader.generation ?? "--";
    $("#lease-expires").textContent = leader.expires_at ? `${fmtTime(leader.expires_at)} (${relTime(leader.expires_at).replace("ago", "from now")})` : "--";
    $("#lease-renewed").textContent = leader.lease_renewed_at ? `${fmtTime(leader.lease_renewed_at)} (${relTime(leader.lease_renewed_at)})` : "--";
    $("#next-handover-main").textContent = rot.next_handover_at ? `${fmtTime(rot.next_handover_at)} (${relTime(rot.next_handover_at).replace("ago", "from now")})` : "--";

    // Rotation state
    const kv = [
      ["State", rot.state], ["Persisted Current", rot.current_controller],
      ["Next Candidate", rot.next_candidate], ["Last Candidate", rot.last_candidate],
      ["Interval", (rot.min_interval_seconds && rot.max_interval_seconds) ? `${Math.round(rot.min_interval_seconds/60)}–${Math.round(rot.max_interval_seconds/60)} min` : null],
      ["Wake Policy", rot.wake_policy], ["Updated", rot.updated_at ? fmtTime(rot.updated_at) : null]
    ];
    $("#rotation-state").innerHTML = kv.map(([k, v]) =>
      `<div class="kv"><div class="kicker">${esc(k)}</div><div class="v">${esc(v ?? "--")}</div></div>`).join("");

  },
  fleet(data) {
    const nodes = data.nodes || [];
    $("#fleet-body").innerHTML = nodes.map(v => this.fleetRow(v)).join("");
    $("#fleet-cards").innerHTML = nodes.map(v => this.fleetCard(v)).join("");
    $("#fleet-empty").hidden = nodes.length > 0;
    $("#fleet-badge").textContent = nodes.length;
    $("#fleet-badge").hidden = nodes.length === 0;

    // Row click handlers for expand
    $$("#fleet-body tr[data-node]").forEach(tr => {
      tr.addEventListener("click", (e) => {
        if (e.target.closest("a, button, select, input")) return;
        const node = tr.dataset.node;
        if (State.expandedRows.has(node)) State.expandedRows.delete(node);
        else State.expandedRows.add(node);
        tr.classList.toggle("expanded", State.expandedRows.has(node));
      });
    });
  },
  leadership(data) {
    // Timeline
    const timeline = data.timeline || [];
    $("#timeline-empty").hidden = timeline.length > 0;
    const times = timeline.flatMap(s => [Date.parse(s.start || ""), Date.parse(s.end || "")]).filter(t => !Number.isNaN(t));
    const span = times.length ? Math.max(3600000, Math.max(...times) - Math.min(...times)) : 3600000;
    const now = Date.now();
    $("#timeline").innerHTML = timeline.map(s => {
      const start = Date.parse(s.start || "") || (Math.min(...times) || now - span);
      const end = s.end ? Date.parse(s.end) : now;
      const pct = Math.max(6, Math.min(100, ((end - start) / span) * 100));
      return `<div class="tl-segment ${s.current ? "current" : ""}" style="flex:0 0 ${pct.toFixed(1)}%"
        title="${esc(s.node_id || "?")} · ${esc(fmtTime(s.start))} → ${s.end ? esc(fmtTime(s.end)) : "now"}">
        <span class="node">${esc(s.node_id || "?")}</span>
        ${s.generation_after != null ? `<span class="gen">gen ${esc(s.generation_after)}</span>` : ""}
        <span class="time">${esc(fmtTime(s.start))}${s.end ? ` – ${esc(fmtTime(s.end))}` : ""}</span>
      </div>`;
    }).join("");

    // History
    const history = data.history || [];
    $("#history-empty").hidden = history.length > 0;
    $("#history-body").innerHTML = history.map(h => `<tr>
      <td>${fmtTime(h.occurred_at)}</td>
      <td>${esc(h.from_controller)}</td>
      <td>${esc(h.to_candidate)}${h.actual_controller && h.actual_controller !== h.to_candidate ? ` → <strong>${esc(h.actual_controller)}</strong>` : ""}</td>
      <td>${chip(h.outcome)}</td>
      <td>g${esc(h.generation_before)} → g${esc(h.generation_after)}</td>
      <td>${h.wake_attempted ? chip("wake", "warn") : '<span class="muted">no</span>'}</td>
    </tr>`).join("");
  },
  monitoring(data) {
    const failures = data.failures || [];
    $("#failures-empty").hidden = failures.length > 0;
    $("#failures").innerHTML = failures.map(f => `<div class="fail-item">
      <strong>${esc(f.node_id)}</strong> ${chip(f.health_state || "UNKNOWN")}
      <div class="muted">${esc(f.failure_category || "")} ${esc(f.failure_detail || "")} · obs ${f.observed_at ? fmtTime(f.observed_at) : "--"}${f.stale ? " · STALE" : ""}</div>
    </div>`).join("");

    const gapsAll = Object.entries(data.monitoring_gaps || {}).flatMap(([node, gs]) => gs.map(g => ({ node, ...g })));
    $("#gaps-empty").hidden = gapsAll.length > 0;
    $("#gaps").innerHTML = gapsAll.slice(0, 12).map(g => `<div class="gap-item">
      <strong>${esc(g.node)}</strong> gap of ${Math.round(g.gap_seconds/3600)}h ${Math.round((g.gap_seconds%3600)/60)}m
      <div class="muted">${fmtTime(g.start)} → ${fmtTime(g.end)}</div>
    </div>`).join("");

    const seriesByNode = data.metrics_series || {};
    const chartNodes = Object.entries(seriesByNode).filter(([, s]) => (s.memory_used_pct || []).length || (s.load1 || []).length);
    $("#charts-empty").hidden = chartNodes.length > 0;
    $("#charts").innerHTML = chartNodes.map(([node, s]) => `<div class="chart-card">
      <h4>${esc(node)}</h4>
      ${s.memory_used_pct?.length ? `<div class="muted">memory used % (stored samples)</div>${this.sparkline(s.memory_used_pct, 100)}` : ""}
      ${s.load1?.length ? `<div class="muted">load average 1m (stored samples)</div>${this.sparkline(s.load1, null)}` : ""}
      ${s.root_use_pct?.length ? `<div class="muted">root fs used % (stored samples)</div>${this.sparkline(s.root_use_pct, 100)}` : ""}
    </div>`).join("");

    const obs = data.observations || [];
    $("#obs-empty").hidden = obs.length > 0;
    $("#obs-body").innerHTML = obs.slice(0, 30).map(o => `<tr>
      <td>${fmtTime(o.observed_at)}</td><td>${esc(o.node_id)}</td>
      <td>${o.health_state ? chip(o.health_state) : "--"}</td><td>${esc(o.ssh_state || "--")}</td>
      <td>${esc(o.runtime_state || "--")}</td><td>${esc(o.failure_category || "")}</td></tr>`).join("");

    const events = data.events || [];
    $("#events-empty").hidden = events.length > 0;
    $("#events").innerHTML = events.slice(0, 12).map(e => `<div class="event-item">
      <strong>${esc(e.node_id)}</strong> ${esc(e.previous_health || "--")} → ${esc(e.new_health)}
      <span class="muted">· ${fmtTime(e.occurred_at)} ${esc(e.failure_category || "")}</span></div>`).join("");
  },
  recovery(data) {
    const counts = data.counts || {};
    const order = ["PENDING", "CLAIMED", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"];
    $("#recovery-counts").innerHTML = order.map(status =>
      `<div class="stat-card"><div class="value">${esc(counts[status] ?? 0)}</div><div class="label">${esc(status)}</div></div>`).join("");

    const jobs = data.jobs || [];
    $("#recovery-empty").hidden = jobs.length > 0;
    $("#recovery-badge").textContent = jobs.filter(j => j.status !== "SUCCEEDED" && j.status !== "CANCELLED").length;
    $("#recovery-badge").hidden = !jobs.some(j => j.status !== "SUCCEEDED" && j.status !== "CANCELLED");
    $("#recovery-body").innerHTML = jobs.map(j => `<tr>
      <td>#${esc(j.job_id)}<div class="muted">${esc(j.job_type)}</div></td>
      <td>${esc(j.node_id)}</td><td>${chip(j.status)}</td><td>${esc(j.attempts)}</td>
      <td>${esc(j.reason)}</td><td>${esc(j.last_error || "")}</td><td>${fmtTime(j.created_at)}</td></tr>`).join("");
  },
  applications(data) {
    const apps = data.applications || [];
    const desired = { RUNNING: 0, STOPPED: 0, REMOVED: 0 };
    apps.forEach(a => { const d = (a.desiredState || "RUNNING").toUpperCase(); desired[d] = (desired[d] || 0) + 1; });
    const total = apps.length;
    $("#apps-counts").innerHTML = [
      ["Total", total, ""],
      ["Running", desired.RUNNING || 0, "ok"],
      ["Stopped", desired.STOPPED || 0, ""],
      ["Removed", desired.REMOVED || 0, ""]
    ].map(([label, value, cls]) =>
      `<div class="stat-card ${cls}"><div class="value">${esc(value)}</div><div class="label">${esc(label)}</div></div>`).join("");

    $("#apps-empty").hidden = total > 0;
    $("#apps-badge").textContent = total;
    $("#apps-badge").hidden = total === 0;
    $("#apps-body").innerHTML = apps.map(a => {
      const desiredState = (a.desiredState || "RUNNING").toUpperCase();
      const cls = desiredState === "RUNNING" ? "success" : desiredState === "STOPPED" ? "sleeping" : "disabled";
      return `<tr class="apps-row" data-app="${esc(a.appId)}">
        <td><strong>${esc(a.name)}</strong><div class="muted">${esc(a.appId)}</div></td>
        <td>${esc(a.environment || "default")}</td>
        <td><span class="mono truncate" title="${esc(a.image)}">${esc(a.image)}</span></td>
        <td>${chip(desiredState, cls)}</td>
        <td>${esc(a.configVersion ?? 0)}</td>
        <td>${a.updatedAt ? `${fmtTime(a.updatedAt)}<div class="muted">${relTime(a.updatedAt)}</div>` : '<span class="muted">never</span>'}</td>
      </tr>`;
    }).join("");

    $$("#apps-body tr.apps-row").forEach(tr => {
      tr.addEventListener("click", () => this.openApplication(tr.dataset.app));
    });
  },
  async applicationDetail(app, placements, operations, observations) {
    $("#app-detail").hidden = false;
    $("#apps-empty").hidden = true;
    $("#app-detail-title").textContent = app.name || app.appId;
    $("#app-detail-name").textContent = app.name || app.appId;
    const desired = (app.desiredState || "RUNNING").toUpperCase();
    const stateCls = desired === "RUNNING" ? "success" : desired === "STOPPED" ? "sleeping" : "disabled";
    $("#app-detail-meta").textContent = `${app.environment || "default"} · ${app.appType || "SERVICE"} · image ${app.image || "--"}`;
    $("#app-detail-state").innerHTML = chip(desired, stateCls) + ` <span class="muted">config v${esc(app.configVersion ?? 0)}</span>`;

    $("#app-detail-spec").textContent = JSON.stringify(app.spec || {}, null, 2);

    const pl = placements || [];
    $("#app-placements-empty").hidden = pl.length > 0;
    $("#app-placements-body").innerHTML = pl.map(p => `<tr>
      <td>${esc(p.replicaIndex)}</td><td>${esc(p.nodeId)}</td><td>${esc(p.placementMode || "--")}</td>
      <td>${chip(p.actualState || "UNKNOWN")}</td>
      <td>${p.updatedAt ? fmtTime(p.updatedAt) : '<span class="muted">--</span>'}</td>
    </tr>`).join("");

    const ops = operations || [];
    $("#app-ops-empty").hidden = ops.length > 0;
    $("#app-ops-body").innerHTML = ops.map(o => `<tr>
      <td><span class="mono">${esc(o.operationId || "")}</span></td>
      <td>${esc(o.replicaIndex ?? 0)}</td>
      <td>${esc(o.nodeId || "--")}</td>
      <td>${esc(o.operationType || "--")}</td>
      <td>${chip(o.status)}</td>
      <td>${esc(o.attempts ?? 0)}</td>
      <td>${o.lastError ? `<div class="muted">${esc(o.lastError)}</div>` : '<span class="muted">--</span>'}</td>
      <td>${o.createdAt ? fmtTime(o.createdAt) : '<span class="muted">--</span>'}</td>
    </tr>`).join("");

    const obs = observations || [];
    $("#app-obs-empty").hidden = obs.length > 0;
    $("#app-obs-body").innerHTML = obs.map(o => `<tr>
      <td>${o.observedAt ? fmtTime(o.observedAt) : '<span class="muted">--</span>'}</td>
      <td>${esc(o.replicaIndex ?? 0)}</td>
      <td>${esc(o.nodeId)}</td>
      <td>${chip(o.actualState || "UNKNOWN")}</td>
      <td>${esc(o.healthState || "UNKNOWN")}</td>
      <td><span class="mono truncate" title="${esc(o.configHash || "")}">${esc(o.configHash || "--")}</span></td>
      <td>${esc(o.source || "--")}</td>
    </tr>`).join("");

    $("#app-detail").scrollIntoView({ behavior: "smooth", block: "start" });
  },
  async openApplication(id) {
    try {
      const [app, ops, obs] = await Promise.all([
        API.application(id),
        API.applicationOperations(id, 100),
        API.applicationObservations(id, 100),
      ]);
      await Render.applicationDetail(
        app,
        (app.placements || []),
        (ops.operations || []),
        (obs.observations || []),
      );
    } catch (err) {
      Toast.show(err.message || "Failed to load application", "error");
    }
  },
  footer(data) {
    $("#footer-generated").textContent = `updated ${fmtTime(data.generated_at)}`;
  },
  sparkline(points, fixedMax) {
    if (!points || !points.length) return "";
    const w = 320, h = 70, pad = 4;
    const maxV = fixedMax ?? Math.max(...points.map(p => p.v), 0.001);
    const minV = 0;
    const x = i => pad + i * ((w - 2*pad) / Math.max(1, points.length - 1));
    const y = v => h - pad - ((v - minV) / (maxV - minV)) * (h - 2*pad);
    const pts = points.map((p, i) => `${x(i).toFixed(1)},${y(p.v).toFixed(1)}`).join(" ");
    return `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" role="img" aria-label="Sparkline">
      <defs><linearGradient id="grad" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="var(--accent)" stop-opacity="0.3"/><stop offset="100%" stop-color="var(--accent)" stop-opacity="0"/></linearGradient></defs>
      <path d="M${pts}L${x(points.length-1).toFixed(1)},${h-pad}L${x(0).toFixed(1)},${h-pad}Z" fill="url(#grad)"/>
      <polyline points="${pts}" fill="none" stroke="var(--accent)" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>
    </svg>`;
  }
};

// ── UI Controller ──────────────────────────────────────────────────────
const UI = {
  refreshing: false,
  async init() {
    this.bindNavigation();
    this.bindActions();
    this.bindSettings();
    this.bindUserMenu();
    this.bindSidebar();
    Theme.init();
    State.init();
    Toast.init();
    try {
      await API.checkAuth();
    } catch {
      return;
    }
    this.startAutoRefresh();
    this.refresh();
    $("#build-time").textContent = new Date().toISOString().split("T")[0];
  },
  bindNavigation() {
    $$(".nav-item").forEach(item => {
      item.addEventListener("click", (e) => {
        e.preventDefault();
        const section = item.dataset.section;
        this.showSection(section);
        $$(".nav-item").forEach(i => i.classList.toggle("active", i === item));
        if (window.innerWidth <= 1024) this.closeSidebar();
      });
    });
  },
  showSection(id) {
    $$(".content-section").forEach(s => s.hidden = true);
    const el = $(`section-${id}`);
    if (el) { el.hidden = false; State.activeSection = id; }
    // Reset detail panel when leaving the applications section.
    if (id !== "applications") this.closeApplication();
    // Fetch data for this section if not already loaded
    this.refresh(id);
  },
  closeApplication() {
    $("#app-detail").hidden = true;
  },
  bindActions() {
    $("#overview-refresh")?.addEventListener("click", () => this.refresh("overview"));
    $("#fleet-refresh")?.addEventListener("click", () => this.refresh("fleet"));
    $("#leadership-refresh")?.addEventListener("click", () => this.refresh("leadership"));
    $("#monitoring-refresh")?.addEventListener("click", () => this.refresh("monitoring"));
    $("#apps-refresh")?.addEventListener("click", () => this.refresh("applications"));
    $("#app-back")?.addEventListener("click", () => this.closeApplication());
    $("#retry-btn")?.addEventListener("click", () => this.refresh());
    $$(".view-btn").forEach(btn => btn.addEventListener("click", () => {
      $$(".view-btn").forEach(b => { b.classList.remove("active"); b.setAttribute("aria-pressed", "false"); });
      btn.classList.add("active"); btn.setAttribute("aria-pressed", "true");
      State.viewMode = btn.dataset.view;
      $("#fleet-table-wrap").hidden = State.viewMode === "cards";
      $("#fleet-cards").hidden = State.viewMode === "table";
    }));
  },
  bindSettings() {
    $("#theme-select")?.addEventListener("change", e => Theme.set(e.target.value));
    $("#compact-mode")?.addEventListener("change", e => document.body.classList.toggle("compact", e.target.checked));
    $("#auto-refresh")?.addEventListener("change", e => {
      State.autoRefresh = e.target.checked;
      localStorage.setItem("autoRefresh", State.autoRefresh);
      this.startAutoRefresh();
    });
    $("#animations")?.addEventListener("change", e => document.body.classList.toggle("no-anim", !e.target.checked));
    $$("#stale-threshold, #default-limit, #chart-points").forEach(el => el?.addEventListener("change", () => localStorage.setItem(el.id, el.value)));
  },
  bindUserMenu() {
    const btn = $("#user-btn"), dropdown = $("#user-dropdown");
    btn?.addEventListener("click", () => { dropdown.hidden = !dropdown.hidden; btn.setAttribute("aria-expanded", !dropdown.hidden); });
    dropdown?.addEventListener("click", e => {
      const action = e.target.closest("[data-action]")?.dataset.action;
      if (action === "refresh") this.refresh();
      else if (action === "toggle-auto") { const cb = $("#auto-refresh"); cb.checked = !cb.checked; cb.dispatchEvent(new Event("change")); }
      else if (action === "logout") { State.logout(); return; }
      dropdown.hidden = true; btn.setAttribute("aria-expanded", "false");
    });
    document.addEventListener("click", e => { if (!btn?.contains(e.target) && !dropdown?.contains(e.target)) { dropdown.hidden = true; btn.setAttribute("aria-expanded", "false"); } });
  },
  bindSidebar() {
    $("#sidebar-toggle")?.addEventListener("click", () => this.toggleSidebar());
    document.addEventListener("click", e => { if (window.innerWidth <= 1024 && !$("#sidebar")?.contains(e.target) && !$("#sidebar-toggle")?.contains(e.target)) this.closeSidebar(); });
  },
  toggleSidebar() { $("#sidebar")?.classList.toggle("open"); },
  closeSidebar() { $("#sidebar")?.classList.remove("open"); },
  startAutoRefresh() {
    if (this.refreshInterval) clearInterval(this.refreshInterval);
    if (State.autoRefresh) this.refreshInterval = setInterval(() => this.refresh(), 60000);
  },
  async refresh(scope = null) {
    if (this.refreshing) return;
    this.refreshing = true;
    $("#error-banner").hidden = true;
    try {
      if (!scope || scope === "overview") {
        const data = await API.overview();
        State.data.overview = data;
        Render.overview(data);
        Render.footer(data);
      }
      if (!scope || scope === "fleet") {
        const data = await API.nodes();
        State.data.fleet = data;
        Render.fleet(data);
      }
      if (!scope || scope === "leadership") {
        const data = await API.leadership();
        State.data.leadership = data;
        Render.leadership(data);
      }
      if (!scope || scope === "monitoring") {
        const data = await API.monitoring();
        State.data.monitoring = data;
        Render.monitoring(data);
      }
      if (!scope || scope === "recovery") {
        const data = await API.recovery();
        State.data.recovery = data;
        Render.recovery(data);
      }
      if (!scope || scope === "applications") {
        const data = await API.applications();
        State.data.applications = data;
        Render.applications(data);
        if ($("#app-detail").hidden) this.closeApplication();
      }
      this.updateConnectionStatus(true);
    } catch (err) {
      this.updateConnectionStatus(false);
      $("#error-banner").hidden = false;
      $("#error-detail").textContent = err.message || String(err);
      Toast.show(err.message || "Failed to load data", "error");
    } finally {
      this.refreshing = false;
    }
  },
  updateConnectionStatus(ok) {
    const el = $("#connection-status");
    if (ok) { el.classList.remove("disconnected"); el.querySelector("span:last-child").textContent = "Connected"; }
    else { el.classList.add("disconnected"); el.querySelector("span:last-child").textContent = "Disconnected"; }
  }
};

// ── Boot ───────────────────────────────────────────────────────────────
if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", () => UI.init().catch(err => console.error("dashboard init failed", err)));
} else {
  UI.init().catch(err => console.error("dashboard init failed", err));
}

// ── Keyboard shortcuts ─────────────────────────────────────────────────
document.addEventListener("keydown", (e) => {
  if (e.target.tagName === "INPUT" || e.target.tagName === "SELECT" || e.target.tagName === "TEXTAREA") return;
  if (e.key === "r" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); UI.refresh(); }
  if (e.key === "Escape") { UI.closeSidebar(); $$(".dropdown").forEach(d => d.hidden = true); }
  if (e.key === "t" && e.altKey) { e.preventDefault(); Theme.cycle(); }
});