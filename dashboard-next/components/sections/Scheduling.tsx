'use client';

import { useMemo, useState } from 'react';
import { useDashboard, useDashboardData } from '@/components/DashboardShell';
import { formatTime, healthClass } from '@/lib/format';

interface Node {
  node_id: string;
  display_name?: string;
  health_state?: string;
  role?: string;
  container_count?: number;
}

interface Placement {
  appId: string;
  appName: string;
  replicaIndex: number;
  nodeId: string;
  placementMode: string;
  actualState: string;
}

interface NodesData {
  nodes: Node[];
}
interface AppsData {
  applications: any[];
}

export default function Scheduling() {
  const { data: nodesData, loading: nodesLoading, reload: reloadNodes } = useDashboardData<NodesData>('/api/nodes');
  const { data: appsData, loading: appsLoading, reload: reloadApps } = useDashboardData<AppsData>('/api/v1/applications');
  const [query, setQuery] = useState('');

  const loading = nodesLoading || appsLoading;
  const nodes = nodesData?.nodes || [];
  const placements: Placement[] = useMemo(() => {
    const arr: Placement[] = [];
    for (const app of appsData?.applications || []) {
      const pls = app.placements || [];
      for (const p of pls) {
        arr.push({
          appId: app.appId || app.id || '',
          appName: app.name || 'unknown',
          replicaIndex: p.replicaIndex ?? 0,
          nodeId: p.nodeId || 'unassigned',
          placementMode: p.placementMode || 'automatic',
          actualState: p.actualState || 'pending',
        });
      }
    }
    return arr;
  }, [appsData?.applications]);

  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return placements.filter(p =>
      !needle ||
      p.appName.toLowerCase().includes(needle) ||
      p.nodeId.toLowerCase().includes(needle) ||
      p.placementMode.toLowerCase().includes(needle)
    );
  }, [placements, query]);

  const nodeMap = new Map(nodes.map(n => [n.node_id, n]));

  if (loading) return <div className="loading"><div className="spinner" />Loading scheduling data…</div>;

  return (
    <section className="content-section">
      <div className="section-header">
        <h2>Scheduling</h2>
        <div className="section-actions">
          <span className="badge">{filtered.length}</span>
          <span className="muted">{nodes.length} nodes</span>
          <input className="search-input" type="search" value={query} placeholder="Search placements" onChange={e => setQuery(e.target.value)} />
          <button className="btn btn-ghost btn-sm" onClick={() => { reloadNodes(); reloadApps(); }}>Refresh</button>
        </div>
      </div>

      {filtered.length === 0 ? (
        <div className="card empty-state">No placements</div>
      ) : (
        <div className="card table-wrap">
          <table>
            <thead>
              <tr>
                <th>App</th>
                <th>Replica</th>
                <th>Node</th>
                <th>Node health</th>
                <th>Mode</th>
                <th>State</th>
              </tr>
            </thead>
            <tbody>
              {filtered.map(p => {
                const node = nodeMap.get(p.nodeId);
                return (
                  <tr key={`${p.appId}-${p.replicaIndex}`}>
                    <td>{p.appName}</td>
                    <td>{p.replicaIndex}</td>
                    <td><span className="mono">{p.nodeId}</span></td>
                    <td>{node ? <span className={`chip ${healthClass(node.health_state || '')}`}>{node.health_state || '—'}</span> : <span className="muted">—</span>}</td>
                    <td>{p.placementMode}</td>
                    <td>{healthClass(p.actualState) ? <span className={`chip ${healthClass(p.actualState)}`}>{p.actualState}</span> : <span>{p.actualState}</span>}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      <div className="card" style={{ marginTop: 16 }}>
        <div className="card-header">Node capacity</div>
        <div className="card-body">
          <table>
            <thead><tr><th>Node</th><th>Role</th><th>Containers</th><th>Health</th></tr></thead>
            <tbody>
              {nodes.map(n => (
                <tr key={n.node_id}>
                  <td><span className="mono">{n.display_name || n.node_id}</span></td>
                  <td>{n.role || '—'}</td>
                  <td>{n.container_count != null ? n.container_count : '—'}</td>
                  <td>{n.health_state ? <span className={`chip ${healthClass(n.health_state)}`}>{n.health_state}</span> : <span className="muted">—</span>}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </section>
  );
}
