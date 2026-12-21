'use client';

import { useEffect, useMemo, useState } from 'react';
import Sparkline from '@/components/Sparkline';
import { useDashboard, useDashboardData } from '@/components/DashboardShell';
import { apiFetch } from '@/lib/api';
import { evidenceClass, evidenceLabel, formatDuration, formatTime, healthClass, relativeTime } from '@/lib/format';

interface Node {
  node_id: string;
  display_name?: string;
  instabox_name?: string;
  role?: string;
  tailscale_ip?: string;
  tailscale_online?: boolean;
  lifecycle_state?: string;
  health_state?: string;
  provider_state?: string;
  ssh_state?: string;
  runtime_state?: string;
  failure_category?: string;
  failure_detail?: string;
  consecutive_failures?: number;
  evidence?: string;
  stale?: boolean;
  evidence_age_seconds?: number;
  observed_at?: string;
  last_success_at?: string;
  memory_used_pct?: number;
  load1?: number;
  root_use_pct?: string | number;
  docker_server_version?: string;
  container_count?: number;
}

interface NodesData {
  generated_at: string;
  stale_after_seconds: number;
  leader_node_id: string;
  nodes: Node[];
}

interface Observation {
  observed_at: string;
  health_state?: string;
  ssh_state?: string;
  runtime_state?: string;
  failure_category?: string;
}

interface NodeDetailData {
  node_id: string;
  observations: Observation[];
  metrics_series: Record<string, Array<{ t: string; v: number }>>;
  monitoring_gaps: Array<{ start: string; end: string; gap_seconds: number }>;
}

export default function Fleet() {
  const { data, error, loading, reload } = useDashboardData<NodesData>('/api/nodes');
  const { settings } = useDashboard();
  const [view, setView] = useState<'table' | 'cards'>('table');
  const [query, setQuery] = useState('');
  const [selected, setSelected] = useState<string | null>(null);

  const nodes = useMemo(() => {
    const needle = query.trim().toLowerCase();
    if (!needle) return data?.nodes || [];
    return (data?.nodes || []).filter(node =>
      [node.node_id, node.display_name, node.instabox_name, node.tailscale_ip, node.health_state, node.role]
        .some(value => value?.toLowerCase().includes(needle))
    );
  }, [data?.nodes, query]);

  if (loading) return <div className="loading"><div className="spinner" />Loading fleet…</div>;
  if (error || !data) return <div className="error-panel"><span>{error || 'Failed to load fleet'}</span>          <button className="btn btn-sm" onClick={reload}>Retry</button></div>;

  return (
    <section className="content-section">
      <div className="section-header">
        <h2>Fleet</h2>
        <div className="section-actions">
          <span className="badge">{nodes.length}</span>
          <input
            className="search-input"
            type="search"
            value={query}
            placeholder="Search nodes"
            onChange={event => setQuery(event.target.value)}
          />
          <div className="segmented">
            <button className={view === 'table' ? 'active' : ''} onClick={() => setView('table')}>Table</button>
            <button className={view === 'cards' ? 'active' : ''} onClick={() => setView('cards')}>Cards</button>
          </div>
          <button className="btn btn-ghost btn-sm" onClick={reload}>Refresh</button>
        </div>
      </div>

      {nodes.length === 0 ? (
        <div className="card empty-state">{query ? 'No nodes match this search' : 'No nodes registered'}</div>
      ) : view === 'table' ? (
        <div className="card table-wrap">
          <table>
            <thead>
              <tr>
                <th>VM</th>
                <th>Tailscale</th>
                <th>Lifecycle</th>
                <th>Health</th>
                <th>Evidence</th>
                <th>Memory</th>
                <th>Runtime / Docker</th>
                <th>Last observation</th>
                <th>Role</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {nodes.map(node => (
                <tr key={node.node_id} className={selected === node.node_id ? 'expanded' : ''}>
                  <td>
                    <div className="vm-name">{node.display_name || node.node_id}</div>
                    <div className="vm-id">{node.node_id}</div>
                    {node.instabox_name && <div className="vm-id">{node.instabox_name}</div>}
                  </td>
                  <td>
                    <span className="ts-ip">{node.tailscale_ip || '—'}</span>
                    <span className={`ts-status ${node.tailscale_online ? 'online' : 'offline'}`} />
                  </td>
                  <td>{node.lifecycle_state || '—'}</td>
                  <td>
                    <span className={`chip ${healthClass(node.health_state)}`}>{node.health_state || 'UNKNOWN'}</span>
                    {node.failure_category && <div className="muted">{node.failure_category}</div>}
                    {!!node.consecutive_failures && <div className="muted">{node.consecutive_failures} consecutive</div>}
                  </td>
                  <td>
                    <span className={`chip ${evidenceClass(node.evidence)}`}>{evidenceLabel(node.evidence, node.ssh_state)}</span>
                    {node.stale && <span className="chip danger">STALE</span>}
                    {node.evidence_age_seconds != null && <div className="muted">age {formatDuration(node.evidence_age_seconds)}</div>}
                  </td>
                  <td>{memoryCell(node.memory_used_pct)}</td>
                  <td className="muted">{runtimeSummary(node)}</td>
                  <td>
                    {node.observed_at ? (
                      <>
                        <div>{formatTime(node.observed_at)}</div>
                        <div className="muted">{relativeTime(node.observed_at)}</div>
                      </>
                    ) : <span className="muted">never</span>}
                  </td>
                  <td><span className={`chip ${node.role === 'controller' ? 'ok' : 'muted'}`}>{node.role || '—'}</span></td>
                  <td><button className="btn btn-ghost btn-sm" onClick={() => setSelected(selected === node.node_id ? null : node.node_id)}>Details</button></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <div className="fleet-grid">
          {nodes.map(node => (
            <div key={node.node_id} className="vm-card">
              <div className="vm-card-header">
                <div>
                  <h4>{node.display_name || node.node_id}</h4>
                  <div className="vm-id">{node.node_id}</div>
                </div>
                <span className={`chip ${healthClass(node.health_state)}`}>{node.health_state || 'UNKNOWN'}</span>
              </div>
              <div className="vm-meta">
                <div className="meta-row"><span className="meta-label">Tailscale</span><span className="meta-value">{node.tailscale_ip || '—'} <span className={`ts-status ${node.tailscale_online ? 'online' : 'offline'}`} /></span></div>
                <div className="meta-row"><span className="meta-label">Lifecycle</span><span className="meta-value">{node.lifecycle_state || '—'}</span></div>
                <div className="meta-row"><span className="meta-label">Evidence</span><span className={`chip ${evidenceClass(node.evidence)}`}>{evidenceLabel(node.evidence, node.ssh_state)}</span></div>
                <div className="meta-row"><span className="meta-label">Memory</span><span className="meta-value">{node.memory_used_pct != null ? `${node.memory_used_pct}%` : 'not collected'}</span></div>
                <div className="meta-row"><span className="meta-label">Last observation</span><span className="meta-value muted">{node.observed_at ? relativeTime(node.observed_at) : 'never'}</span></div>
                <button className="btn btn-ghost btn-sm" onClick={() => setSelected(selected === node.node_id ? null : node.node_id)}>Details</button>
              </div>
            </div>
          ))}
        </div>
      )}

      {selected && (
        <NodeDetails
          nodeId={selected}
          limit={settings.defaultLimit}
          chartPoints={settings.chartPoints}
          onClose={() => setSelected(null)}
        />
      )}
    </section>
  );
}

function NodeDetails({ nodeId, limit, chartPoints, onClose }: { nodeId: string; limit: number; chartPoints: number; onClose: () => void }) {
  const [data, setData] = useState<NodeDetailData | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let active = true;
    setLoading(true);
    setError(null);
    apiFetch<NodeDetailData>(`/api/nodes/${encodeURIComponent(nodeId)}/observations?limit=${limit}`)
      .then(value => { if (active) setData(value); })
      .catch(err => { if (active) setError(err instanceof Error ? err.message : 'Failed to load node observations'); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [nodeId, limit]);

  return (
    <div className="card detail-panel">
      <div className="card-header detail-header">
        <span>Node details · <span className="mono">{nodeId}</span></span>
        <button className="btn btn-ghost btn-sm" onClick={onClose}>Close</button>
      </div>
      {loading ? (
        <div className="loading"><div className="spinner" />Loading observations…</div>
      ) : error || !data ? (
        <div className="empty-state">{error || 'Failed to load observations'}</div>
      ) : (
        <div className="detail-body">
          <div className="chart-grid">
            <Sparkline title="Memory used %" points={data.metrics_series?.memory_used_pct} maxPoints={chartPoints} suffix="%" fixedMax={100} />
            <Sparkline title="Load average 1m" points={data.metrics_series?.load1} maxPoints={chartPoints} color="warn" />
            <Sparkline title="Root use %" points={data.metrics_series?.root_use_pct} maxPoints={chartPoints} color="danger" suffix="%" fixedMax={100} />
          </div>

          <div className="detail-lists">
            <div>
              <h4>Monitoring gaps</h4>
              {data.monitoring_gaps?.length ? (
                <div className="list">
                  {data.monitoring_gaps.map((gap, index) => (
                    <div key={`${gap.start}-${index}`} className="list-row">
                      <span>{formatTime(gap.start)} → {formatTime(gap.end)}</span>
                      <span className="chip warn">{formatDuration(gap.gap_seconds)}</span>
                    </div>
                  ))}
                </div>
              ) : <div className="empty-state">No monitoring gaps</div>}
            </div>
            <div>
              <h4>Recent observations</h4>
              <div className="table-wrap">
                <table>
                  <thead><tr><th>Time</th><th>Health</th><th>SSH</th><th>Runtime</th><th>Failure</th></tr></thead>
                  <tbody>
                    {data.observations.slice(0, 20).map((observation, index) => (
                      <tr key={`${observation.observed_at}-${index}`}>
                        <td>{formatTime(observation.observed_at)}</td>
                        <td><span className={`chip ${healthClass(observation.health_state)}`}>{observation.health_state || '—'}</span></td>
                        <td>{observation.ssh_state || '—'}</td>
                        <td>{observation.runtime_state || '—'}</td>
                        <td>{observation.failure_category || '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

function memoryCell(value?: number) {
  if (value == null) return <span className="muted">—</span>;
  const clamped = Math.min(100, Math.max(0, value));
  const tone = clamped >= 90 ? 'danger' : clamped >= 75 ? 'warn' : '';
  return <div className={`meter ${tone}`}><i><i style={{ width: `${clamped}%` }} /></i>{value}%</div>;
}

function runtimeSummary(node: Node): string {
  const values = [
    node.load1 != null && `load ${node.load1}`,
    node.runtime_state && `runtime ${node.runtime_state}`,
    node.root_use_pct != null && `root ${node.root_use_pct}`,
    node.docker_server_version && `docker ${node.docker_server_version}`,
    node.container_count != null && `${node.container_count} containers`,
  ].filter(Boolean);
  return values.join(' · ') || 'not collected';
}
