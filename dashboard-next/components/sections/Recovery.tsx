'use client';

import { useDashboard, useDashboardData } from '@/components/DashboardShell';
import { formatTime, relativeTime } from '@/lib/format';

interface RecoveryJob {
  job_id: number | string;
  node_id: string;
  job_type: string;
  status: string;
  priority?: string;
  reason?: string;
  attempts?: number;
  claimed_by?: string;
  last_error?: string;
  created_at: string;
  updated_at?: string;
  started_at?: string;
  finished_at?: string;
}

interface RecoveryData {
  generated_at: string;
  counts: Record<string, number>;
  jobs: RecoveryJob[];
  read_only: boolean;
}

const statuses = ['PENDING', 'CLAIMED', 'RUNNING', 'SUCCEEDED', 'FAILED', 'CANCELLED'];

export default function Recovery() {
  const { data, error, loading } = useDashboardData<RecoveryData>('/api/recovery');
  const { refresh } = useDashboard();

  if (loading) return <div className="loading"><div className="spinner" />Loading recovery queue…</div>;
  if (error || !data) return <div className="error-panel"><span>{error || 'Failed to load recovery queue'}</span><button className="btn btn-sm" onClick={refresh}>Retry</button></div>;

  const active = statuses.slice(0, 3).reduce((total, status) => total + (data.counts?.[status] || 0), 0);

  return (
    <section className="content-section">
      <div className="section-header">
        <h2>Recovery</h2>
        <div className="section-actions">
          <span className="badge">{active} active</span>
          <span className="chip verified">read-only</span>
          <button className="btn btn-ghost btn-sm" onClick={refresh}>Refresh</button>
        </div>
      </div>

      <div className="muted section-note">
        Generated {formatTime(data.generated_at)} · This view never starts, cancels, or modifies recovery jobs.
      </div>

      <div className="stat-grid">
        {statuses.map(status => (
          <div key={status} className={`stat-card ${statusClass(status)}`}>
            <div className="value">{data.counts?.[status] ?? 0}</div>
            <div className="label">{status}</div>
          </div>
        ))}
      </div>

      <div className="card stacked-card">
        <div className="card-header">Jobs</div>
        {!data.jobs?.length ? (
          <div className="empty-state">No recovery jobs recorded</div>
        ) : (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>Job</th><th>Node</th><th>Status</th><th>Priority</th><th>Attempts</th>
                  <th>Reason</th><th>Claimed by</th><th>Last error</th><th>Created</th><th>Updated</th>
                </tr>
              </thead>
              <tbody>
                {data.jobs.map(job => (
                  <tr key={job.job_id}>
                    <td><div className="mono">#{job.job_id}</div><div className="muted">{job.job_type}</div></td>
                    <td className="mono">{job.node_id}</td>
                    <td><span className={`chip ${statusClass(job.status)}`}>{job.status}</span></td>
                    <td>{job.priority || '—'}</td>
                    <td>{job.attempts ?? '—'}</td>
                    <td>{job.reason || '—'}</td>
                    <td>{job.claimed_by || '—'}</td>
                    <td className="muted">{job.last_error || '—'}</td>
                    <td>{formatTime(job.created_at)}<div className="muted">{relativeTime(job.created_at)}</div></td>
                    <td>{formatTime(job.updated_at)}</td>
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

function statusClass(status: string): string {
  if (status === 'SUCCEEDED' || status === 'CANCELLED') return 'ok';
  if (status === 'FAILED') return 'danger';
  if (status === 'RUNNING' || status === 'CLAIMED') return 'warn';
  return '';
}
