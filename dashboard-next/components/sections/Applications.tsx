'use client';

import { useEffect, useMemo, useState } from 'react';
import { useDashboard, useDashboardData } from '@/components/DashboardShell';
import { useRouter } from 'next/navigation';
import { apiFetch } from '@/lib/api';
import { formatTime, relativeTime, healthClass } from '@/lib/format';

interface Application {
  appId: string;
  environment: string;
  name: string;
  description: string;
  appType: string;
  image: string;
  spec: any;
  desiredState: string;
  configVersion: number;
  createdAt?: string;
  updatedAt?: string;
  deletedAt?: string;
}

interface ApplicationsData {
  generated_at: string;
  applications: Application[];
  count: number;
}

export default function Applications() {
  const { data, error, loading, reload } = useDashboardData<ApplicationsData>('/api/v1/applications');
  const { settings } = useDashboard();
  const router = useRouter();
  const [query, setQuery] = useState('');
  const [statusFilter, setStatusFilter] = useState('all');
  const [sortBy, setSortBy] = useState<'name' | 'status' | 'image' | 'updated'>('name');
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>('asc');

  const apps = useMemo(() => {
    let list = data?.applications || [];
    const needle = query.trim().toLowerCase();
    if (needle) {
      list = list.filter(a =>
        [a.name, a.description, a.image, a.environment, a.appType]
          .some(v => v?.toLowerCase().includes(needle))
      );
    }
    if (statusFilter !== 'all') {
      list = list.filter(a => a.desiredState === statusFilter);
    }
    list = [...list].sort((a, b) => {
      const va = sortBy === 'name' ? a.name : sortBy === 'status' ? a.desiredState : sortBy === 'image' ? a.image : (a.updatedAt || '');
      const vb = sortBy === 'name' ? b.name : sortBy === 'status' ? b.desiredState : sortBy === 'image' ? b.image : (b.updatedAt || '');
      const cmp = va.localeCompare(vb);
      return sortDir === 'asc' ? cmp : -cmp;
    });
    return list;
  }, [data?.applications, query, statusFilter, sortBy, sortDir]);

  const stats = useMemo(() => {
    const list = data?.applications || [];
    return {
      total: list.length,
      running: list.filter(a => a.desiredState === 'RUNNING').length,
      stopped: list.filter(a => a.desiredState === 'STOPPED').length,
      removed: list.filter(a => a.desiredState === 'REMOVED').length,
    };
  }, [data?.applications]);

  if (loading) return <div className="loading"><div className="spinner" />Loading applications…</div>;
  if (error || !data) return <div className="error-panel"><span>{error || 'Failed to load applications'}</span>          <button className="btn btn-sm" onClick={reload}>Retry</button></div>;

  return (
    <section className="content-section">
      <div className="section-header">
        <h2>Applications</h2>
        <div className="section-actions">
          <div className="stat-grid compact">
            <div className="stat-card ok"><div className="value">{stats.running}</div><div className="label">Running</div></div>
            <div className="stat-card"><div className="value">{stats.stopped}</div><div className="label">Stopped</div></div>
            <div className="stat-card danger"><div className="value">{stats.removed}</div><div className="label">Removed</div></div>
            <div className="stat-card"><div className="value">{stats.total}</div><div className="label">Total</div></div>
          </div>
          <input
            className="search-input"
            type="search"
            value={query}
            placeholder="Search applications"
            onChange={event => setQuery(event.target.value)}
          />
          <select
            value={statusFilter}
            onChange={event => setStatusFilter(event.target.value)}
            className="segmented"
          >
            <option value="all">All status</option>
            <option value="RUNNING">Running</option>
            <option value="STOPPED">Stopped</option>
            <option value="REMOVED">Removed</option>
          </select>
          <button className="btn btn-ghost btn-sm" onClick={reload}>Refresh</button>
        </div>
      </div>

      {apps.length === 0 ? (
        <div className="card empty-state">
          {query || statusFilter !== 'all' ? 'No applications match this filter' : 'No applications deployed yet'}
          <div style={{ marginTop: 16 }}>
            <button className="btn btn-primary btn-sm" onClick={() => { router.push('/applications/new/'); }}>
              Create your first application
            </button>
          </div>
        </div>
      ) : (
        <div className="card table-wrap">
          <table>
            <thead>
              <tr>
                <th onClick={() => { setSortBy('name'); setSortDir(sortBy === 'name' && sortDir === 'asc' ? 'desc' : 'asc'); }}>
                  Application {sortBy === 'name' ? (sortDir === 'asc' ? ' ▲' : ' ▼') : ''}
                </th>
                <th>Image</th>
                <th onClick={() => { setSortBy('status'); setSortDir(sortBy === 'status' && sortDir === 'asc' ? 'desc' : 'asc'); }}>
                  Status {sortBy === 'status' ? (sortDir === 'asc' ? ' ▲' : ' ▼') : ''}
                </th>
                <th>Environment</th>
                <th onClick={() => { setSortBy('updated'); setSortDir(sortBy === 'updated' && sortDir === 'asc' ? 'desc' : 'asc'); }}>
                  Updated {sortBy === 'updated' ? (sortDir === 'asc' ? ' ▲' : ' ▼') : ''}
                </th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody>
              {apps.map(app => (
                <tr key={app.appId}>
                  <td>
                    <div className="vm-name">{app.name}</div>
                    <div className="vm-id muted">{app.appId}</div>
                    {app.description && <div className="muted">{app.description}</div>}
                  </td>
                  <td className="mono">{app.image}</td>
                  <td>
                    <span className={`chip ${healthClass(app.desiredState)}`}>{app.desiredState}</span>
                  </td>
                  <td>{app.environment}</td>
                  <td>
                    {app.updatedAt ? (
                      <>
                        <div>{formatTime(app.updatedAt)}</div>
                        <div className="muted">{relativeTime(app.updatedAt)}</div>
                      </>
                    ) : <span className="muted">never</span>}
                  </td>
                  <td>
                    <div className="segmented" style={{ gap: 4 }}>
                      <button className="btn btn-ghost btn-sm" onClick={() => { router.push(`/applications/${app.appId}/`); }}>
                        Details
                      </button>
                      <button className="btn btn-ghost btn-sm" onClick={() => { router.push(`/applications/${app.appId}/`); }}>
                        Preview
                      </button>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
