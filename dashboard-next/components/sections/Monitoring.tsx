'use client';

import { useMemo, useState } from 'react';
import Sparkline from '@/components/Sparkline';
import { useDashboard, useDashboardData } from '@/components/DashboardShell';
import { formatDuration, formatTime, healthClass, relativeTime } from '@/lib/format';

interface MetricPoint {
  t: string;
  v: number;
}

interface MonitoringData {
  generated_at: string;
  observations: Array<{
    node_id: string;
    health_state?: string;
    ssh_state?: string;
    runtime_state?: string;
    failure_category?: string;
    observed_at: string;
    metrics?: Record<string, unknown>;
  }>;
  failures: Array<{
    node_id: string;
    health_state?: string;
    failure_category?: string;
    failure_detail?: string;
    ssh_state?: string;
    consecutive_failures?: number;
    observed_at: string;
    stale?: boolean;
  }>;
  events: Array<{
    node_id: string;
    previous_health?: string;
    new_health?: string;
    failure_category?: string;
    occurred_at: string;
  }>;
  metrics_series: Record<string, {
    memory_used_pct?: MetricPoint[];
    load1?: MetricPoint[];
    root_use_pct?: MetricPoint[];
  }>;
  monitoring_gaps: Record<string, Array<{ start: string; end: string; gap_seconds: number }>>;
  notes?: string;
}

export default function Monitoring() {
  const { settings } = useDashboard();
  const [node, setNode] = useState('');
  const [limit, setLimit] = useState(settings.defaultLimit);
  const url = `/api/monitoring?limit=${limit}${node ? `&node_id=${encodeURIComponent(node)}` : ''}`;
  const { data, error, loading, reload } = useDashboardData<MonitoringData>(url);

  const nodeIds = useMemo(() => {
    const ids = new Set<string>();
    if (data) {
      Object.keys(data.metrics_series || {}).forEach(id => ids.add(id));
      Object.keys(data.monitoring_gaps || {}).forEach(id => ids.add(id));
      (data.failures || []).forEach(item => ids.add(item.node_id));
      (data.observations || []).forEach(item => ids.add(item.node_id));
    }
    return [...ids].sort();
  }, [data]);

  if (loading) return <div className="loading"><div className="spinner" />Loading monitoring…</div>;
  if (error || !data) return <div className="error-panel"><span>{error || 'Failed to load monitoring'}</span>          <button className="btn btn-sm" onClick={reload}>Retry</button></div>;

  const gaps = Object.entries(data.monitoring_gaps || {}).flatMap(([id, values]) =>
    values.map(value => ({ node_id: id, ...value }))
  ).sort((a, b) => Date.parse(b.end) - Date.parse(a.end));
  const seriesEntries = Object.entries(data.metrics_series || {});

  return (
    <section className="content-section">
      <div className="section-header">
        <h2>Monitoring</h2>
        <div className="section-actions">
          <select aria-label="Filter node" value={node} onChange={event => setNode(event.target.value)}>
            <option value="">All nodes</option>
            {nodeIds.map(id => <option key={id} value={id}>{id}</option>)}
          </select>
          <select aria-label="Result limit" value={limit} onChange={event => setLimit(Number(event.target.value))}>
            {[25, 50, 100, 200].map(value => <option key={value} value={value}>{value} rows</option>)}
          </select>
          <button className="btn btn-ghost btn-sm" onClick={reload}>Refresh</button>
        </div>
      </div>

      <div className="muted section-note">
        Generated {formatTime(data.generated_at)} · {data.notes || 'Trends are plotted only from metric samples stored in observations.'}
      </div>

      <div className="card stacked-card">
        <div className="card-header">Failures</div>
        {!data.failures?.length ? (
          <div className="empty-state">No failures</div>
        ) : (
          <div className="table-wrap">
            <table>
              <thead>
                <tr><th>Node</th><th>Health</th><th>Category</th><th>Detail</th><th>SSH</th><th>Consecutive</th><th>Observed</th></tr>
              </thead>
              <tbody>
                {data.failures.map(failure => (
                  <tr key={`${failure.node_id}-${failure.observed_at}`}>
                    <td className="mono">{failure.node_id}</td>
                    <td><span className={`chip ${healthClass(failure.health_state)}`}>{failure.health_state || '—'}</span>{failure.stale && <span className="chip danger">STALE</span>}</td>
                    <td>{failure.failure_category || '—'}</td>
                    <td className="muted">{failure.failure_detail || '—'}</td>
                    <td>{failure.ssh_state || '—'}</td>
                    <td>{failure.consecutive_failures ?? '—'}</td>
                    <td>{formatTime(failure.observed_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <div className="card stacked-card">
        <div className="card-header">Monitoring Gaps</div>
        {gaps.length === 0 ? (
          <div className="empty-state">No monitoring gaps detected</div>
        ) : (
          <div className="table-wrap">
            <table>
              <thead><tr><th>Node</th><th>Start</th><th>End</th><th>Duration</th></tr></thead>
              <tbody>
                {gaps.map((gap, index) => (
                  <tr key={`${gap.node_id}-${gap.start}-${index}`}>
                    <td className="mono">{gap.node_id}</td>
                    <td>{formatTime(gap.start)}</td>
                    <td>{formatTime(gap.end)}</td>
                    <td><span className="chip warn">{formatDuration(gap.gap_seconds)}</span></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <div className="stacked-card">
        <h3 className="block-title">Metric Trends</h3>
        {seriesEntries.length === 0 || seriesEntries.every(([, series]) =>
          !series.memory_used_pct?.length && !series.load1?.length && !series.root_use_pct?.length
        ) ? (
          <div className="card empty-state">No stored metric samples</div>
        ) : (
          <div className="chart-grid">
            {seriesEntries.map(([id, series]) => (
              <div key={id} className="chart-card">
                <h4 className="mono">{id}</h4>
                <Sparkline title="Memory used %" points={series.memory_used_pct} maxPoints={settings.chartPoints} suffix="%" fixedMax={100} />
                <Sparkline title="Load average 1m" points={series.load1} maxPoints={settings.chartPoints} color="warn" />
                <Sparkline title="Root use %" points={series.root_use_pct} maxPoints={settings.chartPoints} color="danger" suffix="%" fixedMax={100} />
              </div>
            ))}
          </div>
        )}
      </div>

      <div className="card stacked-card">
        <div className="card-header">Recent Observations</div>
        {!data.observations?.length ? (
          <div className="empty-state">No observations stored yet</div>
        ) : (
          <div className="table-wrap">
            <table>
              <thead><tr><th>Time</th><th>Node</th><th>Health</th><th>SSH</th><th>Runtime</th><th>Failure</th></tr></thead>
              <tbody>
                {data.observations.map((observation, index) => (
                  <tr key={`${observation.node_id}-${observation.observed_at}-${index}`}>
                    <td>{formatTime(observation.observed_at)}<div className="muted">{relativeTime(observation.observed_at)}</div></td>
                    <td className="mono">{observation.node_id}</td>
                    <td><span className={`chip ${healthClass(observation.health_state)}`}>{observation.health_state || '—'}</span></td>
                    <td>{observation.ssh_state || '—'}</td>
                    <td>{observation.runtime_state || '—'}</td>
                    <td>{observation.failure_category || '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <div className="card stacked-card">
        <div className="card-header">Recent State Events</div>
        {!data.events?.length ? (
          <div className="empty-state">No state events recorded</div>
        ) : (
          <div className="table-wrap">
            <table>
              <thead><tr><th>Time</th><th>Node</th><th>Previous</th><th>New</th><th>Failure</th></tr></thead>
              <tbody>
                {data.events.map((event, index) => (
                  <tr key={`${event.node_id}-${event.occurred_at}-${index}`}>
                    <td>{formatTime(event.occurred_at)}</td>
                    <td className="mono">{event.node_id}</td>
                    <td><span className={`chip ${healthClass(event.previous_health)}`}>{event.previous_health || '—'}</span></td>
                    <td><span className={`chip ${healthClass(event.new_health)}`}>{event.new_health || '—'}</span></td>
                    <td>{event.failure_category || '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </section>
  );
}
