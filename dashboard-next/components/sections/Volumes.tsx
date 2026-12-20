'use client';

import { useMemo, useState } from 'react';
import { useDashboard, useDashboardData } from '@/components/DashboardShell';
import { formatTime } from '@/lib/format';

interface Volume {
  volumeName: string;
  appId: string;
  appName: string;
  mountPath: string;
  readOnly: boolean;
  updatedAt?: string;
}

interface AppsData {
  generated_at: string;
  applications: any[];
  count: number;
}

export default function Volumes() {
  const { refresh } = useDashboard();
  const { data, error, loading } = useDashboardData<AppsData>('/api/v1/applications');
  const [query, setQuery] = useState('');

  const volumes = useMemo(() => {
    const needle = query.trim().toLowerCase();
    const arr: Volume[] = [];
    for (const app of data?.applications || []) {
      const vols = app.spec?.volumes || [];
      for (const v of vols) {
        arr.push({
          volumeName: v.name || `vol-${app.appId}`,
          appId: app.appId || app.id || '',
          appName: app.name || 'unknown',
          mountPath: v.mountPath || '/',
          readOnly: !!v.readOnly,
          updatedAt: app.updatedAt,
        });
      }
    }
    if (!needle) return arr;
    return arr.filter(v => v.volumeName.toLowerCase().includes(needle) || v.appName.toLowerCase().includes(needle) || v.mountPath.toLowerCase().includes(needle));
  }, [data?.applications, query]);

  if (loading) return <div className="loading"><div className="spinner" />Loading volumes…</div>;
  if (error) return <div className="error-panel">{error}</div>;

  return (
    <section className="content-section">
      <div className="section-header">
        <h2>Volumes</h2>
        <div className="section-actions">
          <span className="badge">{volumes.length}</span>
          <input className="search-input" type="search" value={query} placeholder="Search volumes" onChange={e => setQuery(e.target.value)} />
          <button className="btn btn-ghost btn-sm" onClick={refresh}>Refresh</button>
        </div>
      </div>

      {volumes.length === 0 ? (
        <div className="card empty-state">No volumes found</div>
      ) : (
        <div className="card table-wrap">
          <table>
            <thead>
              <tr>
                <th>Volume</th>
                <th>App</th>
                <th>Mount path</th>
                <th>Mode</th>
                <th>Updated</th>
              </tr>
            </thead>
            <tbody>
              {volumes.map(v => (
                <tr key={`${v.appId}-${v.volumeName}`}>
                  <td><span className="mono">{v.volumeName}</span></td>
                  <td>{v.appName}</td>
                  <td><span className="mono">{v.mountPath}</span></td>
                  <td>{v.readOnly ? 'ro' : 'rw'}</td>
                  <td className="muted">{formatTime(v.updatedAt)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
