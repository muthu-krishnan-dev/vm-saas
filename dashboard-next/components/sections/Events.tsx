'use client';

import { useMemo, useState } from 'react';
import { useDashboard, useDashboardData } from '@/components/DashboardShell';
import { formatTime, relativeTime } from '@/lib/format';

interface Event {
  eventId?: number;
  appId: string;
  replicaIndex?: number;
  event: string;
  detail: any;
  actor?: string;
  createdAt?: string;
}

interface EventsData {
  generated_at: string;
  events: Event[];
  count: number;
}

export default function Events() {
  const { refresh } = useDashboard();
  const { data, error, loading } = useDashboardData<EventsData>('/api/v1/events');
  const [query, setQuery] = useState('');

  const events = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return (data?.events || []).filter(e => {
      const match = !needle ||
        e.event.toLowerCase().includes(needle) ||
        e.appId.toLowerCase().includes(needle) ||
        (e.actor || '').toLowerCase().includes(needle);
      return match;
    });
  }, [data?.events, query]);

  if (loading) return <div className="loading"><div className="spinner" />Loading events…</div>;
  if (error) return <div className="error-panel">{error}</div>;

  return (
    <section className="content-section">
      <div className="section-header">
        <h2>Events</h2>
        <div className="section-actions">
          <span className="badge">{events.length}</span>
          <input className="search-input" type="search" value={query} placeholder="Search events" onChange={e => setQuery(e.target.value)} />
          <button className="btn btn-ghost btn-sm" onClick={refresh}>Refresh</button>
        </div>
      </div>

      {events.length === 0 ? (
        <div className="card empty-state">No events</div>
      ) : (
        <div className="card table-wrap">
          <table>
            <thead>
              <tr>
                <th>Event</th>
                <th>App</th>
                <th>Replica</th>
                <th>Actor</th>
                <th>Detail</th>
                <th>Time</th>
              </tr>
            </thead>
            <tbody>
              {events.map(e => (
                <tr key={`${e.eventId}-${e.createdAt}`}>
                  <td>{e.event}</td>
                  <td><span className="mono">{e.appId}</span></td>
                  <td>{e.replicaIndex !== undefined ? e.replicaIndex : '—'}</td>
                  <td><span className="mono muted">{e.actor || '—'}</span></td>
                  <td className="mono muted">{JSON.stringify(e.detail || {})}</td>
                  <td className="muted">{formatTime(e.createdAt)} · {relativeTime(e.createdAt)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
