'use client';

import { useDashboard, useDashboardData } from '@/components/DashboardShell';
import { formatDuration, formatTime, untilTime } from '@/lib/format';

interface OverviewData {
  generated_at: string;
  counts: {
    total: number;
    available: number;
    unavailable: number;
    sleeping_unknown: number;
    disabled: number;
    stale: number;
    awake_verified: number;
    awake_inferred: number;
    awake_total_fresh: number;
  };
  leader: {
    holder: string;
    node_id: string;
    active: boolean;
    generation: number;
    expires_at: string;
    lease_renewed_at: string;
  };
  rotation: {
    state: string;
    current_controller: string;
    next_candidate: string | null;
    next_handover_at: string;
    leadership_generation: number;
    last_candidate: string;
    last_candidate_failed_at?: string;
    min_interval_seconds: number;
    max_interval_seconds: number;
    wake_policy: string;
    updated_at: string;
  };
  last_successful_cycle_at: string | null;
  fresh_nodes: number;
}

export default function Overview() {
  const { data, error, loading } = useDashboardData<OverviewData>('/api/overview');
  const { refresh } = useDashboard();

  if (loading) return <div className="loading"><div className="spinner" />Loading overview…</div>;
  if (error || !data) return <div className="error-panel"><span>{error || 'Failed to load overview'}</span><button className="btn btn-sm" onClick={refresh}>Retry</button></div>;

  const { counts, leader, rotation } = data;
  const cards = [
    { label: 'Total VMs', value: counts.total, tone: '' },
    { label: 'Available', value: counts.available, tone: 'ok' },
    { label: 'Unavailable', value: counts.unavailable, tone: 'danger' },
    { label: 'Sleeping / Unknown', value: counts.sleeping_unknown, tone: '' },
    { label: 'Disabled', value: counts.disabled, tone: '' },
    { label: 'Stale evidence', value: counts.stale, tone: 'warn' },
    { label: 'Awake · verified', value: counts.awake_verified, tone: 'ok' },
    { label: 'Awake · inferred', value: counts.awake_inferred, tone: 'warn' },
  ];

  return (
    <section className="content-section">
      <div className="section-header">
        <h2>Overview</h2>
        <div className="section-actions">
          <span className="muted">Updated {formatTime(data.generated_at)}</span>
          <button className="btn btn-ghost btn-sm" onClick={refresh}>Refresh</button>
        </div>
      </div>

      <div className="stat-grid">
        {cards.map(card => (
          <div key={card.label} className={`stat-card ${card.tone}`}>
            <div className="value">{card.value}</div>
            <div className="label">{card.label}</div>
          </div>
        ))}
      </div>

      <div className="panel-grid">
        <div className="card">
          <div className="card-header">Active Leader</div>
          <div className="card-body">
            <div className="hero-value">{leader.active ? leader.node_id : 'No active leader'}</div>
            <div className="kv"><span className="kicker">Host</span><span className="v">{leader.holder || '--'}</span></div>
            <div className="kv"><span className="kicker">Generation</span><span className="v">g{leader.generation ?? '--'}</span></div>
            <div className="kv"><span className="kicker">Lease renewed</span><span className="v">{formatTime(leader.lease_renewed_at)} · {untilTime(leader.lease_renewed_at)}</span></div>
            <div className="kv"><span className="kicker">Lease expires</span><span className="v">{formatTime(leader.expires_at)} · {untilTime(leader.expires_at)}</span></div>
          </div>
        </div>

        <div className="card">
          <div className="card-header">Rotation</div>
          <div className="card-body">
            <div className="kv"><span className="kicker">State</span><span className="v">{rotation.state || '--'}</span></div>
            <div className="kv"><span className="kicker">Current controller</span><span className="v">{rotation.current_controller || '--'}</span></div>
            <div className="kv"><span className="kicker">Next candidate</span><span className="v">{rotation.next_candidate || '--'}</span></div>
            <div className="kv"><span className="kicker">Next handover</span><span className="v">{rotation.next_handover_at ? `${formatTime(rotation.next_handover_at)} · ${untilTime(rotation.next_handover_at)}` : '--'}</span></div>
            <div className="kv"><span className="kicker">Interval</span><span className="v">{formatDuration(rotation.min_interval_seconds)} – {formatDuration(rotation.max_interval_seconds)}</span></div>
            <div className="kv"><span className="kicker">Wake policy</span><span className="v">{rotation.wake_policy || '--'}</span></div>
            <div className="kv"><span className="kicker">Updated</span><span className="v">{formatTime(rotation.updated_at)}</span></div>
          </div>
        </div>

        <div className="card">
          <div className="card-header">Monitoring Cycle</div>
          <div className="card-body">
            <div className="kv"><span className="kicker">Last successful cycle</span><span className="v">{data.last_successful_cycle_at ? `${formatTime(data.last_successful_cycle_at)} · ${untilTime(data.last_successful_cycle_at)}` : 'No observations stored yet'}</span></div>
            <div className="kv"><span className="kicker">Fresh nodes</span><span className="v">{data.fresh_nodes}</span></div>
            <div className="kv"><span className="kicker">Fleet awake (fresh)</span><span className="v">{counts.awake_total_fresh}</span></div>
            <div className="kv"><span className="kicker">Last candidate</span><span className="v">{rotation.last_candidate || '--'}</span></div>
            {rotation.last_candidate_failed_at && <div className="kv"><span className="kicker">Candidate failure</span><span className="v">{formatTime(rotation.last_candidate_failed_at)}</span></div>}
          </div>
        </div>
      </div>
    </section>
  );
}
