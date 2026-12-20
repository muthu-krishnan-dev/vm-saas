'use client';

import { useMemo, useState } from 'react';
import { useDashboard, useDashboardData } from '@/components/DashboardShell';
import { formatTime } from '@/lib/format';

interface AppImage {
  appId: string;
  name: string;
  image: string;
  environment: string;
  replicas: number;
  updatedAt?: string;
}

interface AppsData {
  generated_at: string;
  applications: any[];
  count: number;
}

export default function Images() {
  const { refresh } = useDashboard();
  const { data, error, loading } = useDashboardData<AppsData>('/api/v1/applications');
  const [query, setQuery] = useState('');

  const images = useMemo(() => {
    const needle = query.trim().toLowerCase();
    const seen = new Map<string, AppImage>();
    for (const app of data?.applications || []) {
      const img = app.image || 'unknown';
      const existing = seen.get(img);
      if (existing) {
        existing.replicas++;
      } else {
        seen.set(img, {
          appId: app.appId || app.id || '',
          name: app.name || 'unknown',
          image: img,
          environment: app.environment || 'default',
          replicas: 1,
          updatedAt: app.updatedAt,
        });
      }
    }
    const arr = Array.from(seen.values());
    if (!needle) return arr;
    return arr.filter(i => i.image.toLowerCase().includes(needle) || i.name.toLowerCase().includes(needle));
  }, [data?.applications, query]);

  if (loading) return <div className="loading"><div className="spinner" />Loading images…</div>;
  if (error) return <div className="error-panel">{error}</div>;

  return (
    <section className="content-section">
      <div className="section-header">
        <h2>Container Images</h2>
        <div className="section-actions">
          <span className="badge">{images.length}</span>
          <input className="search-input" type="search" value={query} placeholder="Search images" onChange={e => setQuery(e.target.value)} />
          <button className="btn btn-ghost btn-sm" onClick={refresh}>Refresh</button>
        </div>
      </div>

      {images.length === 0 ? (
        <div className="card empty-state">No images found</div>
      ) : (
        <div className="card table-wrap">
          <table>
            <thead>
              <tr>
                <th>Image</th>
                <th>App</th>
                <th>Environment</th>
                <th>Replicas</th>
                <th>Updated</th>
              </tr>
            </thead>
            <tbody>
              {images.map(img => (
                <tr key={img.image}>
                  <td><span className="mono">{img.image}</span></td>
                  <td>{img.name}</td>
                  <td>{img.environment}</td>
                  <td>{img.replicas}</td>
                  <td className="muted">{formatTime(img.updatedAt)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
