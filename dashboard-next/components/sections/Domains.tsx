'use client';
import { useCallback, useEffect, useState } from 'react';
import { useDashboard, useDashboardData } from '@/components/DashboardShell';
import { apiFetch } from '@/lib/api';

interface CloudflareStatus {
  configured: boolean;
  account?: Record<string, unknown> | null;
  defaultZoneId?: string | null;
  platformDomain?: string | null;
  dnsTarget?: string | null;
  secretKeyConfigured?: boolean;
}

interface Zone {
  id: string;
  name: string;
  status?: string;
}

export default function Domains() {
  const { showToast, refreshKey } = useDashboard();
  const { data, reload } = useDashboardData<any>('/api/v1/domains', refreshKey);
  const { data: appsData } = useDashboardData<any>('/api/v1/applications', refreshKey);
  const domains = data?.domains || (Array.isArray(data) ? data : []);
  const apps = appsData?.applications || (Array.isArray(appsData) ? appsData : []);
  const [cf, setCf] = useState<CloudflareStatus | null>(null);
  const [zones, setZones] = useState<Zone[]>([]);
  const [token, setToken] = useState('');
  const [platformDomain, setPlatformDomain] = useState('');
  const [zoneId, setZoneId] = useState('');
  const [dnsTarget, setDnsTarget] = useState('');
  const [hostname, setHostname] = useState('');
  const [appId, setAppId] = useState('');
  const [genAppId, setGenAppId] = useState('');
  const [port, setPort] = useState('80');
  const [submitting, setSubmitting] = useState(false);

  const loadStatus = useCallback(async () => {
    try {
      const s = await apiFetch<CloudflareStatus>('/api/v1/cloudflare/status');
      setCf(s);
      setPlatformDomain(s.platformDomain || '');
      setZoneId(s.defaultZoneId || '');
      setDnsTarget(s.dnsTarget || '');
    } catch (e: any) { showToast(e?.message || 'Failed to load Cloudflare status', 'error'); }
  }, [showToast]);

  const loadZones = useCallback(async () => {
    try {
      const r = await apiFetch<{ zones: Zone[] }>('/api/v1/cloudflare/zones');
      setZones(r.zones || []);
    } catch (e: any) { showToast(e?.message || 'Failed to load zones', 'error'); }
  }, [showToast]);

  useEffect(() => { loadStatus(); loadZones(); }, [loadStatus, loadZones]);

  const connect = async () => {
    setSubmitting(true);
    try {
      await apiFetch('/api/v1/cloudflare/connect', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ token, platformDomain, cloudflareZoneId: zoneId || undefined }),
      });
      showToast('Cloudflare connected', 'success');
      setToken('');
      await Promise.all([loadStatus(), loadZones()]);
    } catch (e: any) { showToast(e?.message || 'Failed', 'error'); }
    finally { setSubmitting(false); }
  };

  const disconnect = async () => {
    if (!window.confirm('Disconnect Cloudflare? Stored API token will be removed.')) return;
    try {
      await apiFetch('/api/v1/cloudflare/connect', { method: 'DELETE' });
      showToast('Cloudflare disconnected', 'success');
      setZones([]);
      await loadStatus();
    } catch (e: any) { showToast(e?.message || 'Failed', 'error'); }
  };

  const savePlatformDomain = async () => {
    try {
      await apiFetch('/api/v1/cloudflare/platform-domain', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ platformDomain }),
      });
      showToast('Platform domain saved', 'success');
      await loadStatus();
    } catch (e: any) { showToast(e?.message || 'Failed', 'error'); }
  };

  const saveDefaultZone = async () => {
    try {
      await apiFetch('/api/v1/cloudflare/default-zone', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ cloudflareZoneId: zoneId }),
      });
      showToast('Default zone saved', 'success');
      await loadStatus();
    } catch (e: any) { showToast(e?.message || 'Failed', 'error'); }
  };

  const saveDnsTarget = async () => {
    try {
      await apiFetch('/api/v1/cloudflare/dns-target', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ target: dnsTarget }),
      });
      showToast('DNS target saved', 'success');
      await loadStatus();
    } catch (e: any) { showToast(e?.message || 'Failed', 'error'); }
  };

  const addDomain = async (e: any) => {
    e.preventDefault();
    setSubmitting(true);
    try {
      await apiFetch('/api/v1/domains', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ appId, hostname, targetPort: Number(port), pathPrefix: '/',
          domainType: 'custom', cloudflareZoneId: zoneId || undefined, proxied: true }),
      });
      showToast('Domain added', 'success');
      setHostname('');
      reload();
    } catch (e: any) { showToast(e?.message || 'Failed', 'error'); }
    finally { setSubmitting(false); }
  };

  const genSubdomain = async () => {
    if (!genAppId) return;
    const app = apps.find((a: any) => a.appId === genAppId);
    setSubmitting(true);
    try {
      const created = await apiFetch<any>('/api/v1/domains/generate', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ appId: genAppId, appName: app?.name || genAppId, targetPort: Number(port) }),
      });
      showToast(`Generated ${created.hostname}`, 'success');
      reload();
    } catch (e: any) { showToast(e?.message || 'Failed', 'error'); }
    finally { setSubmitting(false); }
  };

  const removeDomain = async (d: any) => {
    const deleteDns = window.confirm(`Delete DNS record for ${d.hostname}? Click Cancel to remove from platform only.`);
    const ok = window.confirm(`Remove ${d.hostname} from this application?${deleteDns ? ' The Cloudflare DNS record will also be deleted.' : ' The DNS record will be kept.'}`);
    if (!ok) return;
    try {
      await apiFetch(`/api/v1/domains/${encodeURIComponent(d.domainId)}`, {
        method: 'DELETE', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ confirmDeleteDns: deleteDns }),
      });
      showToast('Domain removed', 'success');
      reload();
    } catch (e: any) { showToast(e?.message || 'Failed', 'error'); }
  };

  return (
    <section className="content-section">
      <h2>Domains</h2>

      <div className="card" style={{ marginBottom: 20 }}>
        <div className="card-header">Cloudflare</div>
        <div className="card-body">
          <div>Connection: <strong>{cf?.configured ? 'Connected' : 'Not connected'}</strong></div>
          <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginTop: 8 }}>
            <input type="password" placeholder="API token (never stored in browser)" value={token} onChange={e=>setToken(e.target.value)} />
            <button onClick={connect} disabled={submitting || !token}>Connect</button>
            {cf?.configured && <button onClick={disconnect}>Disconnect</button>}
            <button onClick={loadZones}>Refresh Zones</button>
          </div>
          <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginTop: 8 }}>
            <input placeholder="platform domain (apps.example.com)" value={platformDomain} onChange={e=>setPlatformDomain(e.target.value)} />
            <button onClick={savePlatformDomain}>Save Platform Domain</button>
            <select value={zoneId} onChange={e=>setZoneId(e.target.value)}>
              <option value="">Select default zone…</option>
              {zones.map(z => <option key={z.id} value={z.id}>{z.name} ({z.status})</option>)}
            </select>
            <button onClick={saveDefaultZone}>Save Zone</button>
          </div>
          <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginTop: 8 }}>
            <input placeholder="tunnel CNAME target (tunnel-id.cfargotunnel.com)" value={dnsTarget} onChange={e=>setDnsTarget(e.target.value)} />
            <button onClick={saveDnsTarget}>Save DNS Target</button>
          </div>
        </div>
      </div>

      <div className="card" style={{ marginBottom: 20 }}>
        <div className="card-header">Generate subdomain</div>
        <div className="card-body">
          <select value={genAppId} onChange={e=>setGenAppId(e.target.value)}>
            <option value="">Select application…</option>
            {apps.map((a: any) => <option key={a.appId} value={a.appId}>{a.name}</option>)}
          </select>
          <input placeholder="port" value={port} onChange={e=>setPort(e.target.value)} style={{ width: 80 }} />
          <button onClick={genSubdomain} disabled={submitting || !genAppId || !cf?.platformDomain}>Generate Subdomain</button>
          {!cf?.platformDomain && <span style={{ marginLeft: 8, color: '#c88' }}>Save a platform domain first.</span>}
        </div>
      </div>

      <form onSubmit={addDomain} style={{ marginBottom: 20 }}>
        <input placeholder="hostname (api.example.com)" value={hostname} onChange={e=>setHostname(e.target.value)} required />
        <select value={appId} onChange={e=>setAppId(e.target.value)} required>
          <option value="">Select application…</option>
          {apps.map((a: any) => <option key={a.appId} value={a.appId}>{a.name}</option>)}
        </select>
        <input placeholder="port" value={port} onChange={e=>setPort(e.target.value)} />
        <button type="submit" disabled={submitting}>Add Domain</button>
      </form>

      <table>
        <thead><tr><th>Hostname</th><th>Type</th><th>App</th><th>Port</th><th>DNS</th><th>HTTPS</th><th>Status</th><th>Actions</th></tr></thead>
        <tbody>
          {domains.map((d: any, i: number) => (
            <tr key={d.domainId || i}>
              <td>{d.hostname}</td>
              <td>{d.domainType || 'custom'}</td>
              <td>{apps.find((a: any) => a.appId === d.appId)?.name || d.appId}</td>
              <td>{d.targetPort}</td>
              <td>{d.dnsStatus || 'pending'}{d.cloudflareRecordId ? ` (${d.cloudflareRecordId.slice(0, 8)})` : ''}</td>
              <td>{d.certificateStatus || 'pending'}</td>
              <td>{d.status}{d.lastError ? ` — ${d.lastError}` : ''}</td>
              <td><button onClick={() => removeDomain(d)}>Remove</button></td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}
