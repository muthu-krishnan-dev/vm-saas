'use client';

import { useEffect, useMemo, useState } from 'react';
import { useDashboard, useDashboardData } from '@/components/DashboardShell';
import { apiFetch } from '@/lib/api';
import { formatTime, relativeTime, healthClass } from '@/lib/format';

interface Deployment {
  operationId: string;
  appId: string;
  replicaIndex: number;
  nodeId: string;
  operationType: string;
  status: string;
  priority: number;
  configHash: string;
  attempts: number;
  lastError?: string;
  createdAt?: string;
  updatedAt?: string;
  finishedAt?: string;
}

interface DeploymentsData {
  generated_at: string;
  deployments: Deployment[];
  count: number;
}

export default function Deployments() {
  const { refresh, showToast } = useDashboard();
  const { data, error, loading, reload } = useDashboardData<DeploymentsData>('/api/v1/deployments');
  const [query, setQuery] = useState('');
  const [statusFilter, setStatusFilter] = useState('');

  const deployments = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return (data?.deployments || []).filter(d => {
      const match = !needle ||
        d.operationId.toLowerCase().includes(needle) ||
        d.appId.toLowerCase().includes(needle) ||
        d.nodeId.toLowerCase().includes(needle) ||
        d.operationType.toLowerCase().includes(needle);
      const statusMatch = !statusFilter || d.status === statusFilter;
      return match && statusMatch;
    });
  }, [data?.deployments, query, statusFilter]);

  const statuses = useMemo(() => [...new Set((data?.deployments || []).map(d => d.status))], [data?.deployments]);

  if (loading) return <div className="loading"><div className="spinner" />Loading deployments…</div>;
  if (error) return <div className="error-panel">{error}</div>;

  return (
    <section className="content-section">
      <div className="section-header">
        <h2>Deployments</h2>
        <div className="section-actions">
          <span className="badge">{deployments.length}</span>
          <input className="search-input" type="search" value={query} placeholder="Search operations" onChange={e => setQuery(e.target.value)} />
          <select className="select" value={statusFilter} onChange={e => setStatusFilter(e.target.value)}>
            <option value="">All statuses</option>
            {statuses.map(s => <option key={s} value={s}>{s}</option>)}
          </select>
          <button className="btn btn-ghost btn-sm" onClick={reload}>Refresh</button>
        </div>
      </div>

      {deployments.length === 0 ? (
        <div className="card empty-state">No deployment operations</div>
      ) : (
        <div className="card table-wrap">
          <table>
            <thead>
              <tr>
                <th>Operation</th>
                <th>App</th>
                <th>Replica</th>
                <th>Type</th>
                <th>Status</th>
                <th>Node</th>
                <th>Attempts</th>
                <th>Created</th>
                <th>Finished</th>
                <th>Error</th>
              </tr>
            </thead>
            <tbody>
              {deployments.map(d => (
                <tr key={d.operationId}>
                  <td><span className="mono">{d.operationId}</span></td>
                  <td><span className="mono">{d.appId}</span></td>
                  <td>{d.replicaIndex}</td>
                  <td>{d.operationType}</td>
                  <td>{healthClass(d.status) ? <span className={`chip ${healthClass(d.status)}`}>{d.status}</span> : <span>{d.status}</span>}</td>
                  <td><span className="mono">{d.nodeId || '—'}</span></td>
                  <td>{d.attempts}</td>
                  <td className="muted">{formatTime(d.createdAt)}</td>
                  <td className="muted">{d.finishedAt ? formatTime(d.finishedAt) : '—'}</td>
                  <td className="muted mono">{d.lastError || '—'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
