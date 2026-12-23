'use client';

import { useEffect, useMemo, useState, useCallback } from 'react';
import { useDashboard, useDashboardData } from '@/components/DashboardShell';
import { apiFetch } from '@/lib/api';
import { formatTime, relativeTime, healthClass } from '@/lib/format';

interface Placement {
  placementId: string;
  appId: string;
  replicaIndex: number;
  nodeId: string;
  placementMode: string;
  actualState: string;
  createdAt?: string;
  updatedAt?: string;
}

interface Observation {
  observationId?: number;
  appId: string;
  replicaIndex: number;
  nodeId: string;
  actualState: string;
  healthState: string;
  configHash?: string;
  imageDigest?: string;
  resourceUsage: any;
  detail: any;
  observedAt?: string;
  source: string;
}

interface Operation {
  operationId: string;
  operationType: string;
  status: string;
  priority: number;
  configHash: string;
  nodeId?: string;
  createdAt?: string;
  updatedAt?: string;
  finishedAt?: string;
}

interface Event {
  eventId?: number;
  appId: string;
  replicaIndex?: number;
  event: string;
  detail: any;
  actor?: string;
  createdAt?: string;
}

interface AppDetail {
  appId: string;
  environment: string;
  name: string;
  description: string;
  appType: string;
  image: string;
  spec: any;
  desiredState: string;
  configVersion: number;
  placements?: Placement[];
  createdAt?: string;
  updatedAt?: string;
}

function getAppIdFromPath(): string {
  const parts = window.location.pathname.split('/').filter(Boolean);
  const idx = parts.indexOf('applications');
  return idx >= 0 && idx + 1 < parts.length ? parts[idx + 1] : '';
}

export default function ApplicationDetail() {
  const { showToast, refreshKey } = useDashboard();
  const appId = getAppIdFromPath();

  const { data: appData, error: appError, loading: appLoading, reload: reloadApp } = useDashboardData<AppDetail>(appId ? `/api/v1/applications/${encodeURIComponent(appId)}` : '', refreshKey);
  const { data: opsData, loading: opsLoading, reload: reloadOps } = useDashboardData<{ operations: Operation[]; count: number }>(appId ? `/api/v1/applications/${encodeURIComponent(appId)}/operations` : '', refreshKey);
  const { data: obsData, loading: obsLoading, reload: reloadObs } = useDashboardData<{ observations: Observation[]; count: number }>(appId ? `/api/v1/applications/${encodeURIComponent(appId)}/observations` : '', refreshKey);
  const { data: eventsData, loading: eventsLoading, reload: reloadEvents } = useDashboardData<{ events: Event[]; count: number }>(appId ? `/api/v1/applications/${encodeURIComponent(appId)}/events` : '', refreshKey);
  const { data: domainsData, reload: reloadDomains } = useDashboardData<{ domains: any[] }>(appId ? `/api/v1/domains?appId=${encodeURIComponent(appId)}` : '', refreshKey);
  const { data: routesData } = useDashboardData<{ routes: any[] }>(appId ? `/api/v1/ingress/routes?appId=${encodeURIComponent(appId)}` : '', refreshKey);
  const appDomains = domainsData?.domains || [];
  const appRoutes = routesData?.routes || [];

  const [tab, setTab] = useState<'overview' | 'containers' | 'logs' | 'deployments' | 'resources' | 'configuration' | 'events'>('overview');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [logs, setLogs] = useState<string>('');
  const [logsLoading, setLogsLoading] = useState(false);
  const [logsError, setLogsError] = useState<string | null>(null);
  const [selectedReplica, setSelectedReplica] = useState<number>(0);

  const app = appData;
  const [placementsData, setPlacementsData] = useState<Placement[]>([]);

  useEffect(() => {
    if (!appId) return;
    apiFetch<{ placements: Placement[] }>(`/api/v1/applications/${encodeURIComponent(appId)}`)
      .then((res: any) => {
        setPlacementsData(res?.placements || []);
      })
      .catch(() => setPlacementsData([]));
  }, [appId]);

  useEffect(() => {
    if (tab !== 'logs' || !appId) return;
    setLogsLoading(true);
    setLogsError(null);
    apiFetch<{ logs: string; error?: string | null }>(
      `/api/v1/applications/${encodeURIComponent(appId)}/logs?replica=${selectedReplica}&tail=200`
    )
      .then((res: any) => {
        setLogs(res?.logs || '');
        setLogsError(res?.error || null);
      })
      .catch((err: any) => {
        setLogsError(err instanceof Error ? err.message : 'Failed to fetch logs');
      })
      .finally(() => setLogsLoading(false));
  }, [appId, tab, selectedReplica]);

  const handleAction = async (action: 'deploy' | 'stop' | 'restart' | 'remove') => {
    setSubmitting(true);
    setError(null);
    try {
      if (action === 'remove') {
        if (!window.confirm(`Remove application "${app?.name}"?`)) {
          setSubmitting(false);
          return;
        }
        await apiFetch(`/api/v1/applications/${encodeURIComponent(appId)}`, { method: 'DELETE' });
      } else {
        await apiFetch(`/api/v1/applications/${encodeURIComponent(appId)}/${action}`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({}),
        });
      }
      showToast(`Application ${action}ed`, 'success');
      reloadApp();
      reloadOps();
      reloadObs();
      reloadEvents();
    } catch (err: any) {
      setError(err instanceof Error ? err.message : `Failed to ${action} application`);
    } finally {
      setSubmitting(false);
    }
  };

  if (!appId) return <div className="error-panel">No application specified</div>;
  if (appLoading) return <div className="loading"><div className="spinner" />Loading application…</div>;
  if (appError || !app) return <div className="error-panel">{appError || 'Application not found'}</div>;

  const ops = opsData?.operations || [];
  const obs = obsData?.observations || [];
  const events = eventsData?.events || [];

  const statusChip = (state: string) => <span className={`chip ${healthClass(state)}`}>{state}</span>;

  const tabs = [
    { id: 'overview', label: 'Overview' },
    { id: 'containers', label: 'Containers' },
    { id: 'logs', label: 'Logs' },
    { id: 'deployments', label: 'Deployments' },
    { id: 'resources', label: 'Resources' },
    { id: 'configuration', label: 'Configuration' },
    { id: 'events', label: 'Events' },
  ];

  return (
    <section className="content-section">
      <div className="section-header">
        <div>
          <h2>{app.name}</h2>
          <div className="muted">{app.image}</div>
        </div>
        <div className="section-actions">
          <span className={`chip ${healthClass(app.desiredState)}`}>{app.desiredState}</span>
          <button className="btn btn-ghost btn-sm" onClick={() => handleAction('deploy')} disabled={submitting}>Deploy</button>
          <button className="btn btn-ghost btn-sm" onClick={() => handleAction('stop')} disabled={submitting}>Stop</button>
          <button className="btn btn-ghost btn-sm" onClick={() => handleAction('restart')} disabled={submitting}>Restart</button>
          <button className="btn btn-ghost btn-sm" onClick={() => handleAction('remove')} disabled={submitting}>Remove</button>
          <button className="btn btn-ghost btn-sm" onClick={() => { reloadApp(); reloadOps(); reloadObs(); reloadEvents(); }}>Refresh</button>
        </div>
      </div>

      {error && <div className="error-panel">{error}</div>}

      <div className="segmented" style={{ marginBottom: 20 }}>
        {tabs.map(t => (
          <button
            key={t.id}
            className={tab === t.id ? 'active' : ''}
            onClick={() => setTab(t.id as typeof tab)}
          >
            {t.label}
          </button>
        ))}
      </div>

      {tab === 'overview' && (
        <div className="panel-grid">
          <div className="card">
            <div className="card-header">Application</div>
            <div className="card-body">
              <div className="kv"><span className="kicker">ID</span><span className="v mono">{app.appId}</span></div>
              <div className="kv"><span className="kicker">Name</span><span className="v">{app.name}</span></div>
              <div className="kv"><span className="kicker">Description</span><span className="v">{app.description || '—'}</span></div>
              <div className="kv"><span className="kicker">Environment</span><span className="v">{app.environment}</span></div>
              <div className="kv"><span className="kicker">Type</span><span className="v">{app.appType}</span></div>
              <div className="kv"><span className="kicker">Desired state</span>{statusChip(app.desiredState)}</div>
              <div className="kv"><span className="kicker">Config version</span><span className="v">{app.configVersion}</span></div>
              <div className="kv"><span className="kicker">Created</span><span className="v">{formatTime(app.createdAt)}</span></div>
              <div className="kv"><span className="kicker">Updated</span><span className="v">{formatTime(app.updatedAt)}</span></div>
            </div>
          </div>
          <div className="card">
            <div className="card-header">Placements</div>
            <div className="card-body">
              {placementsData.length ? (
                <table>
                  <thead><tr><th>Replica</th><th>Node</th><th>Mode</th><th>State</th><th>Updated</th></tr></thead>
                  <tbody>
                    {placementsData.map((p: any) => (
                      <tr key={`${p.appId}-${p.replicaIndex}`}>
                        <td>{p.replicaIndex}</td>
                        <td><span className="mono">{p.nodeId}</span></td>
                        <td>{p.placementMode}</td>
                        <td>{statusChip(p.actualState)}</td>
                        <td className="muted">{formatTime(p.updatedAt)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              ) : (
                <div className="empty-state">No placement data available</div>
              )}
            </div>
          </div>
          <div className="card">
            <div className="card-header">Domain &amp; Public Access</div>
            <div className="card-body">
              {appDomains.length ? (
                <table>
                  <thead><tr><th>Domain</th><th>Public URL</th><th>HTTPS</th><th>Worker</th><th>DNS</th><th>Config</th><th>Actions</th></tr></thead>
                  <tbody>
                    {appDomains.map((d: any) => {
                      const route = appRoutes.find((r: any) => r.hostname === d.hostname);
                      const url = `https://${d.hostname}${d.pathPrefix && d.pathPrefix !== '/' ? d.pathPrefix : ''}`;
                      return (
                        <tr key={d.domainId}>
                          <td className="mono">{d.hostname}</td>
                          <td className="mono">{url}</td>
                          <td>{d.certificateStatus || (d.tlsEnabled ? 'managed' : 'none')}</td>
                          <td className="mono">{route?.targetNodeId || route?.targetHost || '—'}</td>
                          <td>{d.dnsStatus || 'pending'}</td>
                          <td>{d.status}{d.lastError ? ` — ${d.lastError}` : ''}</td>
                          <td><button onClick={() => { navigator.clipboard?.writeText(url); showToast('URL copied', 'success'); }}>Copy URL</button></td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              ) : (
                <div className="empty-state">No domain assigned yet. Configure one in Domains.</div>
              )}
            </div>
          </div>
        </div>
      )}

      {tab === 'containers' && (
        <div className="card table-wrap">
          <table>
            <thead><tr><th>Replica</th><th>Node</th><th>State</th><th>Health</th><th>Observed</th></tr></thead>
            <tbody>
              {obs.length ? (
                obs.map(o => (
                  <tr key={`${o.appId}-${o.replicaIndex}-${o.observedAt}`}>
                    <td>{o.replicaIndex}</td>
                    <td><span className="mono">{o.nodeId}</span></td>
                    <td>{statusChip(o.actualState)}</td>
                    <td>{statusChip(o.healthState)}</td>
                    <td className="muted">{formatTime(o.observedAt)} · {relativeTime(o.observedAt)}</td>
                  </tr>
                ))
              ) : (
                <tr><td colSpan={5} className="empty-state">No container observations</td></tr>
              )}
            </tbody>
          </table>
        </div>
      )}

      {tab === 'logs' && (
        <div className="card">
          <div className="card-header">
            <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
              <span>Container Logs</span>
              <select
                value={selectedReplica}
                onChange={e => setSelectedReplica(Number(e.target.value))}
                style={{ fontSize: 12, padding: '4px 8px' }}
              >
                {[0, 1, 2, 3].map(i => (
                  <option key={i} value={i}>Replica {i}</option>
                ))}
              </select>
              <button
                className="btn btn-ghost btn-sm"
                onClick={() => {
                  setLogsLoading(true);
                  setLogsError(null);
                  apiFetch<{ logs: string; error?: string | null }>(
                    `/api/v1/applications/${encodeURIComponent(appId)}/logs?replica=${selectedReplica}&tail=200`
                  )
                    .then((res: any) => {
                      setLogs(res?.logs || '');
                      setLogsError(res?.error || null);
                    })
                    .catch((err: any) => {
                      setLogsError(err instanceof Error ? err.message : 'Failed to fetch logs');
                    })
                    .finally(() => setLogsLoading(false));
                }}
              >
                Refresh
              </button>
            </div>
          </div>
          <div className="card-body">
            {logsLoading && <div className="loading"><div className="spinner" />Loading logs…</div>}
            {logsError && <div className="error-panel">{logsError}</div>}
            {!logsLoading && !logsError && (
              <pre className="log-pre">{logs || '(no logs available)'}</pre>
            )}
          </div>
        </div>
      )}

      {tab === 'deployments' && (
        <div className="card table-wrap">
          <table>
            <thead><tr><th>Operation</th><th>Type</th><th>Status</th><th>Node</th><th>Created</th><th>Finished</th></tr></thead>
            <tbody>
              {ops.length ? (
                ops.map(o => (
                  <tr key={o.operationId}>
                    <td><span className="mono">{o.operationId}</span></td>
                    <td>{o.operationType}</td>
                    <td>{statusChip(o.status)}</td>
                    <td><span className="mono">{o.nodeId || '—'}</span></td>
                    <td className="muted">{formatTime(o.createdAt)}</td>
                    <td className="muted">{o.finishedAt ? formatTime(o.finishedAt) : '—'}</td>
                  </tr>
                ))
              ) : (
                <tr><td colSpan={6} className="empty-state">No deployment operations</td></tr>
              )}
            </tbody>
          </table>
        </div>
      )}

      {tab === 'resources' && (
        <div className="card">
          <div className="card-header">Resources</div>
          <div className="card-body">
            <div className="kv"><span className="kicker">CPU request</span><span className="v">{app.spec?.resources?.cpuRequest || '—'}</span></div>
            <div className="kv"><span className="kicker">CPU limit</span><span className="v">{app.spec?.resources?.cpuLimit || '—'}</span></div>
            <div className="kv"><span className="kicker">Memory request</span><span className="v">{app.spec?.resources?.memoryRequest || '—'} MB</span></div>
            <div className="kv"><span className="kicker">Memory limit</span><span className="v">{app.spec?.resources?.memoryLimit || '—'} MB</span></div>
            {app.spec?.resources && (
              <div style={{ marginTop: 16 }}>
                <div className="meter"><i><i style={{ width: '50%', background: 'var(--accent)' }} /></i></div>
              </div>
            )}
          </div>
        </div>
      )}

      {tab === 'configuration' && (
        <div className="card">
          <div className="card-header">Configuration</div>
          <div className="card-body">
            <div className="kv"><span className="kicker">Image</span><span className="v mono">{app.image}</span></div>
            <div className="kv"><span className="kicker">Restart policy</span><span className="v">{app.spec?.restartPolicy || 'Always'}</span></div>
            <div className="kv"><span className="kicker">Health check</span><span className="v">{app.spec?.healthCheck?.type || 'none'}</span></div>
            {app.spec?.environment && (
              <div>
                <h4>Environment variables</h4>
                {Object.entries(app.spec.environment).map(([k, v]) => (
                  <div key={k} className="kv"><span className="kicker">{k}</span><span className="v">{typeof v === 'string' ? v : JSON.stringify(v)}</span></div>
                ))}
              </div>
            )}
            {app.spec?.volumes && app.spec.volumes.length > 0 && (
              <div>
                <h4>Volumes</h4>
                {app.spec.volumes.map((v: any, i: number) => (
                  <div key={i} className="kv"><span className="kicker">{v.name || `vol-${i}`}</span><span className="v">{v.mountPath} ({v.readOnly ? 'ro' : 'rw'})</span></div>
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      {tab === 'events' && (
        <div className="card table-wrap">
          <table>
            <thead><tr><th>Event</th><th>Actor</th><th>Detail</th><th>Time</th></tr></thead>
            <tbody>
              {events.length ? (
                events.map(e => (
                  <tr key={`${e.eventId}-${e.createdAt}`}>
                    <td>{e.event}</td>
                    <td><span className="mono muted">{e.actor || '—'}</span></td>
                    <td className="mono muted">{JSON.stringify(e.detail || {})}</td>
                    <td className="muted">{formatTime(e.createdAt)}</td>
                  </tr>
                ))
              ) : (
                <tr><td colSpan={4} className="empty-state">No events</td></tr>
              )}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
