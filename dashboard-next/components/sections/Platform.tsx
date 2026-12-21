'use client';

import { useCallback, useEffect, useMemo, useState, type FormEvent } from 'react';
import { useDashboard } from '@/components/DashboardShell';
import { apiFetch } from '@/lib/api';
import { formatTime } from '@/lib/format';
import {
  createDeploymentRequest,
  createDomain,
  fetchPlatformData,
  saveGitSource,
  type PlatformApp,
  saveSecretRef,
  deleteSecretRef,
  type PlatformData,
} from '@/lib/platform';

type PlatformTab = 'requests' | 'domains' | 'routes' | 'sources' | 'secrets' | 'webhooks' | 'audit';

const EMPTY_DATA: PlatformData = { domains: [], requests: [], routes: [], sources: [], deliveries: [], audit: [], secrets: [] };

function statusClass(status?: string | null): string {
  const value = String(status || '').toUpperCase();
  if (['SUCCESS', 'ACTIVE', 'ACCEPTED', 'PROCESSED', 'VERIFIED'].includes(value)) return 'ok';
  if (['FAILED', 'ERROR', 'REJECTED', 'ROLLED_BACK'].includes(value)) return 'danger';
  if (['BUILDING', 'DEPLOYING', 'STARTING', 'HEALTH_CHECKING', 'CLAIMED', 'RECEIVED'].includes(value)) return 'warn';
  return 'muted';
}

function Chip({ value }: { value?: string | null }) {
  return <span className={`chip ${statusClass(value)}`}>{value || '--'}</span>;
}

function JsonCell({ value }: { value?: unknown }) {
  if (value === undefined || value === null) return <span className="muted">—</span>;
  return <span className="mono">{typeof value === 'string' ? value : JSON.stringify(value)}</span>;
}

export default function Platform() {
  const { refreshKey, refresh, showToast } = useDashboard();
  const [apps, setApps] = useState<PlatformApp[]>([]);
  const [appId, setAppId] = useState('');
  const [data, setData] = useState<PlatformData>(EMPTY_DATA);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [tab, setTab] = useState<PlatformTab>('requests');
  const [busy, setBusy] = useState(false);

  const [domainForm, setDomainForm] = useState({ hostname: '', targetPort: '80', environmentName: 'default' });
  const [requestForm, setRequestForm] = useState({ imageRef: '', sourceType: 'manual', sourceRef: '' });
  const [gitForm, setGitForm] = useState({
    provider: 'github', repoUrl: '', branch: 'main', autoDeploy: false,
    deployKeyRef: '', webhookSecretRef: '',
  });
  const [secretForm, setSecretForm] = useState({ name: '', provider: 'env', ref: '' });

  useEffect(() => {
    let active = true;
    apiFetch<{ applications: PlatformApp[] }>('/api/v1/applications?limit=200')
      .then(value => {
        if (!active) return;
        const list: PlatformApp[] = value?.applications || [];
        setApps(list);
        setAppId(previous => previous || list[0]?.appId || '');
      })
      .catch(err => {
        if (active) setError(err instanceof Error ? err.message : 'Failed to load applications');
      });
    return () => { active = false; };
  }, [refreshKey]);

  const load = useCallback(async () => {
    if (!appId) {
      setData(EMPTY_DATA);
      return;
    }
    setLoading(true);
    setError(null);
    try {
      setData(await fetchPlatformData(appId));
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load platform data');
    } finally {
      setLoading(false);
    }
  }, [appId]);

  useEffect(() => { void load(); }, [load, refreshKey]);

  const runAction = useCallback(async (message: string, action: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await action();
      showToast(message, 'success');
      refresh();
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Action failed');
      showToast(err instanceof Error ? err.message : 'Action failed', 'error');
    } finally {
      setBusy(false);
    }
  }, [load, refresh, showToast]);

  const selectedApp = useMemo(() => apps.find(app => app.appId === appId), [apps, appId]);
  const tabs: Array<{ id: PlatformTab; label: string; count: number }> = [
    { id: 'requests', label: 'Requests', count: data.requests.length },
    { id: 'domains', label: 'Domains', count: data.domains.length },
    { id: 'routes', label: 'Ingress routes', count: data.routes.length },
    { id: 'sources', label: 'Git sources', count: data.sources.length },
    { id: 'secrets', label: 'Secrets', count: data.secrets.length },
    { id: 'webhooks', label: 'Webhooks', count: data.deliveries.length },
    { id: 'audit', label: 'Audit', count: data.audit.length },
  ];

  return (
    <section className="content-section">
      <div className="section-header">
        <div>
          <h2>Application Platform</h2>
          <div className="muted">Durable desired state for builds, domains, ingress, and deployment requests</div>
        </div>
        <div className="section-actions">
          <select aria-label="Application" value={appId} onChange={event => setAppId(event.target.value)}>
            <option value="">Select application…</option>
            {apps.map(app => <option key={app.appId} value={app.appId}>{app.name || app.appId}</option>)}
          </select>
          <button className="btn btn-ghost btn-sm" onClick={() => { void load(); }} disabled={!appId || loading}>Reload</button>
        </div>
      </div>

      {error && <div className="error-panel">{error}</div>}
      {!appId ? <div className="empty-state">Select an application to manage its platform configuration.</div> : null}
      {appId && loading && !data.requests.length && !data.domains.length ? <div className="loading"><div className="spinner" />Loading platform data…</div> : null}

      {appId && (
        <>
          <div className="panel-grid" style={{ marginBottom: 20 }}>
            <div className="card">
              <div className="card-header">Request deployment</div>
              <div className="card-body">
                {selectedApp?.image ? <div className="kv"><span className="kicker">Current image</span><span className="v mono">{selectedApp.image}</span></div> : null}
                <form onSubmit={event => {
                  event.preventDefault();
                  void runAction('Deployment requested', async () => {
                    await createDeploymentRequest(appId, {
                      imageRef: requestForm.imageRef.trim() || undefined,
                      sourceType: requestForm.sourceType,
                      sourceRef: requestForm.sourceRef.trim() || undefined,
                    });
                    setRequestForm(previous => ({ ...previous, imageRef: '', sourceRef: '' }));
                  });
                }}>
                  <div className="form-group"><label>Image reference</label><input value={requestForm.imageRef} onChange={event => setRequestForm({ ...requestForm, imageRef: event.target.value })} placeholder="registry/image:tag (optional)" /></div>
                  <div className="form-group"><label>Source type</label><select value={requestForm.sourceType} onChange={event => setRequestForm({ ...requestForm, sourceType: event.target.value })}><option value="manual">manual</option><option value="github_push">github_push</option><option value="image_update">image_update</option></select></div>
                  <div className="form-group"><label>Source ref</label><input value={requestForm.sourceRef} onChange={event => setRequestForm({ ...requestForm, sourceRef: event.target.value })} placeholder="refs/heads/main (optional)" /></div>
                  <button className="btn btn-primary btn-sm" disabled={busy}>Create request</button>
                </form>
              </div>
            </div>
            <div className="card">
              <div className="card-header">Add domain</div>
              <div className="card-body">
                <form onSubmit={event => {
                  event.preventDefault();
                  void runAction('Domain created', async () => {
                    await createDomain(appId, {
                      hostname: domainForm.hostname.trim(),
                      targetPort: Number(domainForm.targetPort) || 80,
                      environmentName: domainForm.environmentName.trim() || 'default',
                    });
                    setDomainForm(previous => ({ ...previous, hostname: '' }));
                  });
                }}>
                  <div className="form-group"><label>Hostname</label><input value={domainForm.hostname} onChange={event => setDomainForm({ ...domainForm, hostname: event.target.value })} placeholder="app.example.com" required /></div>
                  <div className="form-group"><label>Target port</label><input type="number" min={1} max={65535} value={domainForm.targetPort} onChange={event => setDomainForm({ ...domainForm, targetPort: event.target.value })} /></div>
                  <div className="form-group"><label>Environment</label><input value={domainForm.environmentName} onChange={event => setDomainForm({ ...domainForm, environmentName: event.target.value })} /></div>
                  <button className="btn btn-primary btn-sm" disabled={busy}>Create domain</button>
                </form>
              </div>
            </div>
            <div className="card">
              <div className="card-header">Git source</div>
              <div className="card-body">
                <form onSubmit={event => {
                  event.preventDefault();
                  void runAction('Git source saved', async () => {
                    await saveGitSource(appId, {
                      provider: gitForm.provider,
                      repoUrl: gitForm.repoUrl.trim(),
                      branch: gitForm.branch.trim() || 'main',
                      autoDeploy: gitForm.autoDeploy,
                      deployKeyRef: gitForm.deployKeyRef.trim() || undefined,
                      webhookSecretRef: gitForm.webhookSecretRef.trim() || undefined,
                    });
                    setGitForm(previous => ({ ...previous, repoUrl: '', deployKeyRef: '', webhookSecretRef: '' }));
                  });
                }}>
                  <div className="form-group"><label>Provider</label><select value={gitForm.provider} onChange={event => setGitForm({ ...gitForm, provider: event.target.value })}><option value="github">github</option><option value="git">git</option><option value="docker_image">docker_image</option><option value="compose">compose</option></select></div>
                  <div className="form-group"><label>Repository URL</label><input value={gitForm.repoUrl} onChange={event => setGitForm({ ...gitForm, repoUrl: event.target.value })} placeholder="https://github.com/org/repo.git" required /></div>
                  <div className="form-group"><label>Branch</label><input value={gitForm.branch} onChange={event => setGitForm({ ...gitForm, branch: event.target.value })} /></div>
                  <div className="form-group"><label>Deploy key ref</label><input value={gitForm.deployKeyRef} onChange={event => setGitForm({ ...gitForm, deployKeyRef: event.target.value })} placeholder="secret reference only" /></div>
                  <div className="form-group"><label>Webhook secret ref</label><input value={gitForm.webhookSecretRef} onChange={event => setGitForm({ ...gitForm, webhookSecretRef: event.target.value })} placeholder="secret reference only" /></div>
                  <div className="form-group"><label><input type="checkbox" checked={gitForm.autoDeploy} onChange={event => setGitForm({ ...gitForm, autoDeploy: event.target.checked })} /> Auto deploy</label></div>
                  <button className="btn btn-primary btn-sm" disabled={busy}>Save source</button>
                </form>
              </div>
            </div>
            <div className="card">
              <div className="card-header">Secret reference</div>
              <div className="card-body">
                <form onSubmit={event => {
                  event.preventDefault();
                  void runAction('Secret ref saved', async () => {
                    await saveSecretRef(appId, { name: secretForm.name.trim(), provider: secretForm.provider, ref: secretForm.ref.trim() });
                    setSecretForm({ name: '', provider: 'env', ref: '' });
                  });
                }}>
                  <div className="form-group"><label>Name</label><input value={secretForm.name} onChange={event => setSecretForm({ ...secretForm, name: event.target.value })} placeholder="API_TOKEN" required /></div>
                  <div className="form-group"><label>Provider</label><select value={secretForm.provider} onChange={event => setSecretForm({ ...secretForm, provider: event.target.value })}><option value="env">env</option><option value="vault">vault</option><option value="file">file</option><option value="neon">neon</option><option value="sealed">sealed</option></select></div>
                  <div className="form-group"><label>Reference</label><input value={secretForm.ref} onChange={event => setSecretForm({ ...secretForm, ref: event.target.value })} placeholder="env:MY_SECRET or vault:path#key" required /></div>
                  <button className="btn btn-primary btn-sm" disabled={busy}>Save secret ref</button>
                </form>
                <div className="muted" style={{ marginTop: 8 }}>Values are not stored here; only references.</div>
              </div>
            </div>
          </div>

          <div className="segmented" style={{ marginBottom: 20 }}>
            {tabs.map(item => (
              <button key={item.id} className={tab === item.id ? 'active' : ''} onClick={() => setTab(item.id)}>
                {item.label} <span className="muted">({item.count})</span>
              </button>
            ))}
          </div>

          {tab === 'requests' && (
            <div className="card">
              <div className="card-header">Deployment requests</div>
              <div className="card-body">
                <table>
                  <thead><tr><th>Request</th><th>Status</th><th>Source</th><th>Image</th><th>Claimed by</th><th>Created</th><th>Error</th></tr></thead>
                  <tbody>
                    {data.requests.map(item => (
                      <tr key={item.requestId}>
                        <td className="mono">{item.requestId}</td>
                        <td><Chip value={item.status} /></td>
                        <td>{item.sourceType}{item.sourceRef ? <div className="muted mono">{item.sourceRef}</div> : null}</td>
                        <td className="mono">{item.imageRef || '—'}</td>
                        <td>{item.claimedBy || '—'}</td>
                        <td className="muted">{formatTime(item.createdAt)}</td>
                        <td>{item.error || '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                {!data.requests.length ? <div className="empty-state">No deployment requests.</div> : null}
              </div>
            </div>
          )}

          {tab === 'domains' && (
            <div className="card">
              <div className="card-header">Domains</div>
              <div className="card-body">
                <table>
                  <thead><tr><th>Hostname</th><th>Status</th><th>Port</th><th>Environment</th><th>DNS record</th><th>Last error</th></tr></thead>
                  <tbody>
                    {data.domains.map(item => (
                      <tr key={item.domainId}>
                        <td className="mono">{item.hostname}</td>
                        <td><Chip value={item.status} /></td>
                        <td>{item.targetPort}</td>
                        <td>{item.environmentName || 'default'}</td>
                        <td className="mono">{item.dnsRecordId || '—'}</td>
                        <td>{item.lastError || '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                {!data.domains.length ? <div className="empty-state">No domains configured.</div> : null}
              </div>
            </div>
          )}

          {tab === 'routes' && (
            <div className="card">
              <div className="card-header">Ingress routes</div>
              <div className="card-body">
                <table>
                  <thead><tr><th>Hostname</th><th>Path</th><th>Target</th><th>Port</th><th>TLS</th><th>Enabled</th><th>Source</th></tr></thead>
                  <tbody>
                    {data.routes.map(item => (
                      <tr key={item.routeId}>
                        <td className="mono">{item.hostname}</td>
                        <td className="mono">{item.pathPrefix || '/'}</td>
                        <td className="mono">{item.targetHost || 'unresolved'}</td>
                        <td>{item.targetPort}</td>
                        <td>{item.tlsEnabled === false ? 'off' : 'on'}</td>
                        <td><Chip value={item.enabled === false ? 'DISABLED' : 'ACTIVE'} /></td>
                        <td>{item.source || '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                {!data.routes.length ? <div className="empty-state">No ingress routes.</div> : null}
              </div>
            </div>
          )}

          {tab === 'sources' && (
            <div className="card">
              <div className="card-header">Git sources</div>
              <div className="card-body">
                <table>
                  <thead><tr><th>Provider</th><th>Repository</th><th>Branch</th><th>Auto deploy</th><th>Key ref</th><th>Secret ref</th><th>Updated</th></tr></thead>
                  <tbody>
                    {data.sources.map(item => (
                      <tr key={item.sourceId}>
                        <td>{item.provider}</td>
                        <td className="mono">{item.repoUrl}</td>
                        <td className="mono">{item.branch}</td>
                        <td>{item.autoDeploy ? 'yes' : 'no'}</td>
                        <td className="mono">{item.deployKeyRef || '—'}</td>
                        <td className="mono">{item.webhookSecretRef || '—'}</td>
                        <td className="muted">{formatTime(item.updatedAt)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                {!data.sources.length ? <div className="empty-state">No git sources configured.</div> : null}
              </div>
            </div>
          )}

          {tab === 'secrets' && (
            <div className="card">
              <div className="card-header">Secret references</div>
              <div className="card-body">
                <table>
                  <thead><tr><th>Name</th><th>Provider</th><th>Reference</th><th>Updated</th><th></th></tr></thead>
                  <tbody>
                    {data.secrets.map(item => (
                      <tr key={item.secretId}>
                        <td className="mono">{item.name}</td>
                        <td>{item.provider}</td>
                        <td className="mono">{item.ref}</td>
                        <td className="muted">{formatTime(item.updatedAt || item.createdAt)}</td>
                        <td><button className="btn btn-ghost btn-sm" disabled={busy} onClick={() => { void runAction('Secret ref deleted', async () => { await deleteSecretRef(appId, item.name); }); }}>Delete</button></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                {!data.secrets.length ? <div className="empty-state">No secret references.</div> : null}
              </div>
            </div>
          )}

          {tab === 'webhooks' && (
            <div className="card">
              <div className="card-header">Webhook deliveries</div>
              <div className="card-body">
                <table>
                  <thead><tr><th>Delivery</th><th>Event</th><th>Ref</th><th>Commit</th><th>Signature</th><th>Status</th><th>Received</th><th>Error</th></tr></thead>
                  <tbody>
                    {data.deliveries.map(item => (
                      <tr key={item.deliveryId}>
                        <td className="mono">{item.providerDeliveryId}</td>
                        <td>{item.eventType || '—'}</td>
                        <td className="mono">{item.refName || '—'}</td>
                        <td className="mono">{item.commitSha || '—'}</td>
                        <td><Chip value={item.signatureValid ? 'ACTIVE' : 'FAILED'} /></td>
                        <td><Chip value={item.status} /></td>
                        <td className="muted">{formatTime(item.createdAt)}</td>
                        <td>{item.error || '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                {!data.deliveries.length ? <div className="empty-state">No webhook deliveries.</div> : null}
              </div>
            </div>
          )}

          {tab === 'audit' && (
            <div className="card">
              <div className="card-header">Platform audit</div>
              <div className="card-body">
                <table>
                  <thead><tr><th>Time</th><th>Actor</th><th>Action</th><th>Resource</th><th>Detail</th></tr></thead>
                  <tbody>
                    {data.audit.map(item => (
                      <tr key={item.auditId}>
                        <td className="muted">{formatTime(item.createdAt)}</td>
                        <td>{item.actor || 'system'}</td>
                        <td>{item.action}</td>
                        <td className="mono">{item.resourceType}{item.resourceId ? `:${item.resourceId}` : ''}</td>
                        <td><JsonCell value={item.detail} /></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                {!data.audit.length ? <div className="empty-state">No audit events.</div> : null}
              </div>
            </div>
          )}
        </>
      )}
    </section>
  );
}
