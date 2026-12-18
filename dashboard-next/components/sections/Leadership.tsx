'use client';

import { useDashboard, useDashboardData } from '@/components/DashboardShell';
import { formatTime, untilTime } from '@/lib/format';

interface LeadershipData {
  generated_at: string;
  leader: {
    holder: string;
    node_id: string;
    active: boolean;
    generation: number;
    expires_at: string;
    acquired_at: string;
    renewed_at: string;
    effective_state?: string;
  };
  rotation: {
    state: string;
    current_controller: string;
    next_candidate: string | null;
    next_handover_at: string;
    leadership_generation: number;
    last_candidate: string;
    min_interval_seconds: number;
    max_interval_seconds: number;
    wake_policy: string;
    updated_at: string;
  };
  history: Array<{
    id: number | string;
    occurred_at: string;
    from_controller: string;
    to_candidate: string;
    actual_controller?: string;
    new_holder?: string;
    outcome: string;
    generation_before?: number;
    generation_after?: number;
    wake_attempted?: boolean;
  }>;
  timeline: Array<{
    node_id: string;
    start: string;
    end?: string | null;
    generation_after?: number | null;
    current?: boolean;
  }>;
}

export default function Leadership() {
  const { data, error, loading } = useDashboardData<LeadershipData>('/api/leadership');
  const { refresh } = useDashboard();

  if (loading) return <div className="loading"><div className="spinner" />Loading leadership…</div>;
  if (error || !data) return <div className="error-panel"><span>{error || 'Failed to load leadership'}</span><button className="btn btn-sm" onClick={refresh}>Retry</button></div>;

  const timeline = data.timeline || [];
  const history = data.history || [];

  return (
    <section className="content-section">
      <div className="section-header">
        <h2>Leadership</h2>
        <div className="section-actions">
          <span className="muted">Updated {formatTime(data.generated_at)}</span>
          <button className="btn btn-ghost btn-sm" onClick={refresh}>Refresh</button>
        </div>
      </div>

      <div className="panel-grid">
        <div className="card">
          <div className="card-header">Current Leader</div>
          <div className="card-body">
            <div className="hero-value">{data.leader.active ? data.leader.node_id : 'No active leader'}</div>
            <div className="kv"><span className="kicker">Host</span><span className="v">{data.leader.holder || '--'}</span></div>
            <div className="kv"><span className="kicker">Effective state</span><span className="v">{data.leader.effective_state || '--'}</span></div>
            <div className="kv"><span className="kicker">Generation</span><span className="v">g{data.leader.generation ?? '--'}</span></div>
            <div className="kv"><span className="kicker">Acquired</span><span className="v">{formatTime(data.leader.acquired_at)} · {untilTime(data.leader.acquired_at)}</span></div>
            <div className="kv"><span className="kicker">Renewed</span><span className="v">{formatTime(data.leader.renewed_at)} · {untilTime(data.leader.renewed_at)}</span></div>
            <div className="kv"><span className="kicker">Lease expires</span><span className="v">{formatTime(data.leader.expires_at)} · {untilTime(data.leader.expires_at)}</span></div>
          </div>
        </div>

        <div className="card">
          <div className="card-header">Rotation State</div>
          <div className="card-body">
            <div className="kv"><span className="kicker">State</span><span className="v">{data.rotation.state || '--'}</span></div>
            <div className="kv"><span className="kicker">Persisted current</span><span className="v">{data.rotation.current_controller || '--'}</span></div>
            <div className="kv"><span className="kicker">Next candidate</span><span className="v">{data.rotation.next_candidate || '--'}</span></div>
            <div className="kv"><span className="kicker">Last candidate</span><span className="v">{data.rotation.last_candidate || '--'}</span></div>
            <div className="kv"><span className="kicker">Generation</span><span className="v">g{data.rotation.leadership_generation ?? '--'}</span></div>
            <div className="kv"><span className="kicker">Next handover</span><span className="v">{data.rotation.next_handover_at ? `${formatTime(data.rotation.next_handover_at)} · ${untilTime(data.rotation.next_handover_at)}` : '--'}</span></div>
            <div className="kv"><span className="kicker">Wake policy</span><span className="v">{data.rotation.wake_policy || '--'}</span></div>
            <div className="kv"><span className="kicker">Updated</span><span className="v">{formatTime(data.rotation.updated_at)}</span></div>
          </div>
        </div>
      </div>

      <div className="card stacked-card">
        <div className="card-header">Leadership Timeline</div>
        <div className="card-body timeline">
          {timeline.length === 0 ? (
            <div className="empty-state">No leadership timeline data</div>
          ) : timeline.map((segment, index) => (
            <div key={`${segment.node_id}-${segment.start}-${index}`} className={`tl-segment ${segment.current ? 'current' : ''}`}>
              <span className="node">{segment.node_id}</span>
              {segment.generation_after != null && <span className="gen">g{segment.generation_after}</span>}
              <span className="time">{formatTime(segment.start)}{segment.end ? ` – ${formatTime(segment.end)}` : ' – now'}</span>
            </div>
          ))}
        </div>
      </div>

      <div className="card stacked-card">
        <div className="card-header">Handover History</div>
        {history.length === 0 ? (
          <div className="empty-state">No handovers recorded</div>
        ) : (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>Time</th>
                  <th>From</th>
                  <th>To</th>
                  <th>Actual holder</th>
                  <th>Outcome</th>
                  <th>Generation</th>
                  <th>Wake</th>
                </tr>
              </thead>
              <tbody>
                {history.map(entry => (
                  <tr key={entry.id}>
                    <td>{formatTime(entry.occurred_at)}</td>
                    <td>{entry.from_controller || '—'}</td>
                    <td>{entry.to_candidate || '—'}</td>
                    <td>{entry.actual_controller || entry.new_holder || '—'}</td>
                    <td><span className={`chip ${outcomeClass(entry.outcome)}`}>{entry.outcome}</span></td>
                    <td className="mono">{entry.generation_before ?? '--'} → {entry.generation_after ?? '--'}</td>
                    <td>{entry.wake_attempted ? <span className="chip warn">wake</span> : <span className="muted">no</span>}</td>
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

function outcomeClass(outcome: string): string {
  if (outcome === 'succeeded') return 'ok';
  if (outcome.includes('failed')) return 'danger';
  return 'warn';
}
