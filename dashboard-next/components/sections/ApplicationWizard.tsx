'use client';

import { useState } from 'react';
import { useDashboard } from '@/components/DashboardShell';
import { useRouter } from 'next/navigation';
import { apiFetch, redirectToLogin } from '@/lib/api';
import { formatTime } from '@/lib/format';

type Step = 1 | 2 | 3 | 4 | 5 | 6 | 7;

interface FormData {
  name: string;
  description: string;
  environment: string;
  appType: string;
  image: string;
  tag: string;
  digest: string;
  spec: any;
  secretRefs: any;
  ports: Array<{ hostPort: number; containerPort: number; protocol: string }>;
  env: Array<{ key: string; value: string; isSecret: boolean }>;
  volumes: Array<{ name: string; mountPath: string; readOnly: boolean }>;
  restartPolicy: string;
  healthCheck: { enabled: boolean; test: string; intervalSeconds: number; timeoutSeconds: number; retries: number; startPeriodSeconds: number };
  cpuRequest: number;
  cpuLimit: number;
  memoryRequest: number;
  memoryLimit: number;
  placement: 'automatic' | 'manual';
  preferredNode: string;
  replicas: number;
}

const defaultForm: FormData = {
  name: '',
  description: '',
  environment: 'default',
  appType: 'SERVICE',
  image: '',
  tag: 'latest',
  digest: '',
  spec: {},
  secretRefs: {},
  ports: [],
  env: [],
  volumes: [],
  restartPolicy: 'Always',
  healthCheck: { enabled: true, test: 'curl -fsS http://localhost:80/ || exit 1', intervalSeconds: 30, timeoutSeconds: 5, retries: 3, startPeriodSeconds: 10 },
  cpuRequest: 0.5,
  cpuLimit: 0,
  memoryRequest: 0,
  memoryLimit: 0,
  placement: 'automatic',
  preferredNode: '',
  replicas: 1,
};

export default function ApplicationWizard() {
  const { showToast } = useDashboard();
  const router = useRouter();
  const [step, setStep] = useState<Step>(1);
  const [form, setForm] = useState<FormData>(defaultForm);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const prev = () => setStep(s => (s > 1 ? s - 1 : s) as Step);

  const handleSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    setSubmitting(true);
    setError(null);

    const imageFull = form.tag ? `${form.image}:${form.tag}` : form.image;
    const spec: any = {
      image: imageFull,
      ports: form.ports,
      environment: form.env.filter(e => !e.isSecret).reduce((acc, e) => ({ ...acc, [e.key]: e.value }), {}),
      secretRefs: form.env.filter(e => e.isSecret).reduce((acc, e) => ({ ...acc, [e.key]: `env:${e.key}` }), {}),
      volumes: form.volumes,
      restartPolicy: form.restartPolicy,
      healthCheck: form.healthCheck,
      resources: {
        cpuCores: form.cpuRequest,
        memoryMb: form.memoryRequest,
        cpuLimit: form.cpuLimit,
        memoryLimit: form.memoryLimit,
      },
      placement: form.placement,
      preferredNode: form.preferredNode,
      replicas: form.replicas,
    };

    try {
      await apiFetch('/api/v1/applications', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: form.name,
          description: form.description,
          environment: form.environment,
          appType: form.appType,
          image: imageFull,
          spec,
          desiredState: 'RUNNING',
        }),
      });
      showToast(`Application "${form.name}" created`, 'success');
      router.push('/applications/');
    } catch (err: any) {
      setSubmitting(false);
      setError(err instanceof Error ? err.message : 'Failed to create application');
    }
  };

  const canProceed = () => {
    switch (step) {
      case 1: return !!form.name.trim();
      case 2: return !!form.image.trim();
      default: return true;
    }
  };

  const stepTitle = (s: Step) => {
    const titles: Record<Step, string> = {
      1: 'Basic Information',
      2: 'Docker Image',
      3: 'Container Configuration',
      4: 'Resource Requirements',
      5: 'Placement',
      6: 'Replicas',
      7: 'Deployment Review',
    };
    return titles[s];
  };

  const progress = (step / 7) * 100;

  return (
    <section className="content-section">
      <div className="section-header">
        <h2>Create Application</h2>
        <div className="section-actions">
          <span className="muted">Step {step} of 7</span>
        </div>
      </div>

      <div className="card">
        <div className="card-header">Wizard Progress</div>
        <div className="card-body">
          <div style={{ marginBottom: 12 }}>
            <div style={{ height: 8, background: 'var(--border)', borderRadius: '4px', overflow: 'hidden' }}>
              <div style={{ width: `${progress}%`, height: '100%', background: 'var(--accent)' }} />
            </div>
          </div>
          <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 11, color: 'var(--text-muted)' }}>
            {[1, 2, 3, 4, 5, 6, 7].map(s => (
              <span key={s} style={{ textAlign: 'center', flex: 1, fontWeight: s === step ? '600' : '400', color: s <= step ? 'var(--text)' : 'var(--text-muted)' }}>
                {s}
              </span>
            ))}
          </div>
        </div>
      </div>

      {error && <div className="error-panel">{error}</div>}

      <div className="card">
        <div className="card-body">
          <h3 style={{ marginBottom: 16, fontSize: 16, color: 'var(--text-secondary)' }}>{stepTitle(step)}</h3>

          {step === 1 && (
            <form onSubmit={handleSubmit}>
              <div className="form-group">
                <label>Application name</label>
                <input
                  type="text"
                  value={form.name}
                  onChange={e => setForm({ ...form, name: e.target.value })}
                  placeholder="e.g. nginx-frontend"
                  required
                />
                <small className="muted">2–128 characters, alphanumeric, hyphens, underscores</small>
              </div>
              <div className="form-group">
                <label>Description</label>
                <input
                  type="text"
                  value={form.description}
                  onChange={e => setForm({ ...form, description: e.target.value })}
                  placeholder="Optional description"
                />
              </div>
              <div className="form-group">
                <label>Environment</label>
                <input
                  type="text"
                  value={form.environment}
                  onChange={e => setForm({ ...form, environment: e.target.value })}
                  placeholder="default"
                />
              </div>
              <div className="form-group">
                <label>Application type</label>
                <select
                  value={form.appType}
                  onChange={e => setForm({ ...form, appType: e.target.value })}
                >
                  <option value="SERVICE">Service</option>
                  <option value="BATCH">Batch</option>
                  <option value="STATEFUL">Stateful</option>
                </select>
              </div>
              <div className="form-actions">
                <button type="button" className="btn btn-ghost btn-sm" disabled onClick={prev}>Back</button>
                <button type="button" className="btn btn-primary btn-sm" onClick={() => { if (canProceed()) setStep(2); }} disabled={!canProceed()}>
                  Next
                </button>
              </div>
            </form>
          )}

          {step === 2 && (
            <form onSubmit={handleSubmit}>
              <div className="form-group">
                <label>Image repository</label>
                <input
                  type="text"
                  value={form.image}
                  onChange={e => setForm({ ...form, image: e.target.value })}
                  placeholder="e.g. nginx"
                  required
                />
              </div>
              <div className="form-group">
                <label>Image tag</label>
                <input
                  type="text"
                  value={form.tag}
                  onChange={e => setForm({ ...form, tag: e.target.value })}
                  placeholder="e.g. alpine"
                />
                <small className="muted">Leave empty for latest (not recommended)</small>
              </div>
              <div className="form-group">
                <label>Immutable digest (optional)</label>
                <input
                  type="text"
                  value={form.digest}
                  onChange={e => setForm({ ...form, digest: e.target.value })}
                  placeholder="sha256:..."
                />
              </div>
              <div className="form-actions">
                <button type="button" className="btn btn-ghost btn-sm" onClick={prev}>Back</button>
                <button type="button" className="btn btn-primary btn-sm" onClick={() => { if (canProceed()) setStep(3); }} disabled={!canProceed()}>
                  Next
                </button>
              </div>
            </form>
          )}

          {step === 3 && (
            <form onSubmit={handleSubmit}>
              <div style={{ marginBottom: 16 }}><h4 style={{ fontSize: 14, color: 'var(--text-secondary)', marginBottom: 8 }}>Port mappings</h4></div>
              {form.ports.map((p, i) => (
                <div key={i} className="list-row" style={{ marginBottom: 8 }}>
                  <input type="number" value={p.hostPort} onChange={e => { const p2 = [...form.ports]; p2[i].hostPort = Number(e.target.value); setForm({ ...form, ports: p2 }); }} placeholder="Host port" style={{ width: 100 }} />
                  <span className="muted">:</span>
                  <input type="number" value={p.containerPort} onChange={e => { const p2 = [...form.ports]; p2[i].containerPort = Number(e.target.value); setForm({ ...form, ports: p2 }); }} placeholder="Container port" style={{ width: 100 }} />
                  <span className="muted">({p.protocol})</span>
                  <button type="button" className="btn btn-ghost btn-sm" onClick={() => { const p2 = [...form.ports]; p2.splice(i, 1); setForm({ ...form, ports: p2 }); }} style={{ marginLeft: 8 }}>×</button>
                </div>
              ))}
              <button type="button" className="btn btn-ghost btn-sm" onClick={() => setForm({ ...form, ports: [...form.ports, { hostPort: 0, containerPort: 80, protocol: 'TCP' }] })}>
                Add port
              </button>

              <div style={{ marginTop: 24 }}><h4 style={{ fontSize: 14, color: 'var(--text-secondary)', marginBottom: 8 }}>Environment variables</h4></div>
              {form.env.map((e, i) => (
                <div key={i} className="list-row" style={{ marginBottom: 8 }}>
                  <input type="text" value={e.key} onChange={ev => { const e2 = [...form.env]; e2[i].key = ev.target.value; setForm({ ...form, env: e2 }); }} placeholder="KEY" style={{ width: 150 }} />
                  <input type="text" value={e.value} onChange={ev => { const e2 = [...form.env]; e2[i].value = ev.target.value; setForm({ ...form, env: e2 }); }} placeholder="value" />
                  <label style={{ marginLeft: 8, fontSize: 11, cursor: 'pointer' }}>
                    <input type="checkbox" checked={e.isSecret} onChange={() => { const e2 = [...form.env]; e2[i].isSecret = !e2[i].isSecret; setForm({ ...form, env: e2 }); }} /> Secret
                  </label>
                  <button type="button" className="btn btn-ghost btn-sm" onClick={() => { const e2 = [...form.env]; e2.splice(i, 1); setForm({ ...form, env: e2 }); }} style={{ marginLeft: 8 }}>×</button>
                </div>
              ))}
              <button type="button" className="btn btn-ghost btn-sm" onClick={() => setForm({ ...form, env: [...form.env, { key: '', value: '', isSecret: false }] })}>
                Add variable
              </button>

              <div style={{ marginTop: 24 }}><h4 style={{ fontSize: 14, color: 'var(--text-secondary)', marginBottom: 8 }}>Restart policy</h4></div>
              <select value={form.restartPolicy} onChange={e => setForm({ ...form, restartPolicy: e.target.value })}>
                <option value="Always">Always</option>
                <option value="UnlessStopped">Unless stopped</option>
                <option value="OnFailure">On failure</option>
                <option value="No">No</option>
              </select>

              <div style={{ marginTop: 24 }}><h4 style={{ fontSize: 14, color: 'var(--text-secondary)', marginBottom: 8 }}>Health check (Docker)</h4></div>
              <label style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 12 }}>
                <input type="checkbox" checked={form.healthCheck.enabled} onChange={e => setForm({ ...form, healthCheck: { ...form.healthCheck, enabled: e.target.checked } })} />
                <span style={{ fontSize: 13 }}>Enable health check</span>
              </label>
              <div className="form-group">
                <label>Test command</label>
                <input type="text" value={form.healthCheck.test} onChange={e => setForm({ ...form, healthCheck: { ...form.healthCheck, test: e.target.value } })} placeholder="e.g. curl -fsS http://localhost:80/ || exit 1" disabled={!form.healthCheck.enabled} />
                <small className="muted">Command run inside the container to judge health</small>
              </div>
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(4, 1fr)', gap: 12 }}>
                <div className="form-group"><label>Interval (s)</label><input type="number" value={form.healthCheck.intervalSeconds} onChange={e => setForm({ ...form, healthCheck: { ...form.healthCheck, intervalSeconds: Number(e.target.value) || 0 } })} min="1" disabled={!form.healthCheck.enabled} /></div>
                <div className="form-group"><label>Timeout (s)</label><input type="number" value={form.healthCheck.timeoutSeconds} onChange={e => setForm({ ...form, healthCheck: { ...form.healthCheck, timeoutSeconds: Number(e.target.value) || 0 } })} min="1" disabled={!form.healthCheck.enabled} /></div>
                <div className="form-group"><label>Retries</label><input type="number" value={form.healthCheck.retries} onChange={e => setForm({ ...form, healthCheck: { ...form.healthCheck, retries: Number(e.target.value) || 0 } })} min="1" disabled={!form.healthCheck.enabled} /></div>
                <div className="form-group"><label>Start period (s)</label><input type="number" value={form.healthCheck.startPeriodSeconds} onChange={e => setForm({ ...form, healthCheck: { ...form.healthCheck, startPeriodSeconds: Number(e.target.value) || 0 } })} min="0" disabled={!form.healthCheck.enabled} /></div>
              </div>

              <div className="form-actions">
                <button type="button" className="btn btn-ghost btn-sm" onClick={prev}>Back</button>
                <button type="button" className="btn btn-primary btn-sm" onClick={() => setStep(4)}>Next</button>
              </div>
            </form>
          )}

          {step === 4 && (
            <form onSubmit={handleSubmit}>
              <div className="form-group">
                <label>CPU request (cores)</label>
                <input type="number" value={form.cpuRequest} onChange={e => setForm({ ...form, cpuRequest: Number(e.target.value) || 0 })} step="0.1" min="0" />
              </div>
              <div className="form-group">
                <label>CPU limit (cores)</label>
                <input type="number" value={form.cpuLimit} onChange={e => setForm({ ...form, cpuLimit: Number(e.target.value) || 0 })} step="0.1" min="0" />
              </div>
              <div className="form-group">
                <label>Memory request (MB)</label>
                <input type="number" value={form.memoryRequest} onChange={e => setForm({ ...form, memoryRequest: Number(e.target.value) || 0 })} step="1" min="0" />
              </div>
              <div className="form-group">
                <label>Memory limit (MB)</label>
                <input type="number" value={form.memoryLimit} onChange={e => setForm({ ...form, memoryLimit: Number(e.target.value) || 0 })} step="1" min="0" />
              </div>
              <div className="form-actions">
                <button type="button" className="btn btn-ghost btn-sm" onClick={prev}>Back</button>
                <button type="button" className="btn btn-primary btn-sm" onClick={() => setStep(5)}>Next</button>
              </div>
            </form>
          )}

          {step === 5 && (
            <form onSubmit={handleSubmit}>
              <div className="form-group">
                <label>Placement strategy</label>
                <select value={form.placement} onChange={e => setForm({ ...form, placement: e.target.value as 'automatic' | 'manual' })}>
                  <option value="automatic">Automatic (scheduler chooses)</option>
                  <option value="manual">Manual (preferred worker)</option>
                </select>
              </div>
              {form.placement === 'manual' && (
                <div className="form-group">
                  <label>Preferred worker node</label>
                  <input type="text" value={form.preferredNode} onChange={e => setForm({ ...form, preferredNode: e.target.value })} placeholder="e.g. sleepy_crane" />
                </div>
              )}
              <div className="form-actions">
                <button type="button" className="btn btn-ghost btn-sm" onClick={prev}>Back</button>
                <button type="button" className="btn btn-primary btn-sm" onClick={() => setStep(6)}>Next</button>
              </div>
            </form>
          )}

          {step === 6 && (
            <form onSubmit={handleSubmit}>
              <div className="form-group">
                <label>Desired replica count</label>
                <input type="number" value={form.replicas} onChange={e => setForm({ ...form, replicas: Number(e.target.value) || 1 })} min="1" max="10" />
              </div>
              <div className="form-actions">
                <button type="button" className="btn btn-ghost btn-sm" onClick={prev}>Back</button>
                <button type="button" className="btn btn-primary btn-sm" onClick={() => setStep(7)}>Next</button>
              </div>
            </form>
          )}

          {step === 7 && (
            <div>
              <div className="kv"><span className="kicker">Name</span><span className="v mono">{form.name}</span></div>
              <div className="kv"><span className="kicker">Image</span><span className="v mono">{form.image}:{form.tag}</span></div>
              <div className="kv"><span className="kicker">Environment</span><span className="v">{form.environment}</span></div>
              <div className="kv"><span className="kicker">Type</span><span className="v">{form.appType}</span></div>
              <div className="kv"><span className="kicker">Replicas</span><span className="v">{form.replicas}</span></div>
              <div className="kv"><span className="kicker">Placement</span><span className="v">{form.placement}</span></div>
              <div className="kv"><span className="kicker">Restart policy</span><span className="v">{form.restartPolicy}</span></div>
              <div className="kv"><span className="kicker">Health check</span><span className="v">{form.healthCheck.enabled ? `enabled (${form.healthCheck.intervalSeconds}s interval, ${form.healthCheck.retries} retries)` : 'disabled'}</span></div>
              <div className="kv"><span className="kicker">Ports</span><span className="v">{form.ports.map(p => `${p.hostPort}:${p.containerPort}/${p.protocol}`).join(', ') || 'none'}</span></div>
              <div className="kv"><span className="kicker">Env vars</span><span className="v">{form.env.length}</span></div>

              <div className="form-actions" style={{ marginTop: 24 }}>
                <button type="button" className="btn btn-ghost btn-sm" onClick={prev}>Back</button>
                <button type="button" className="btn btn-primary btn-sm" onClick={handleSubmit} disabled={submitting}>
                  {submitting ? 'Creating…' : 'Create Application'}
                </button>
              </div>
            </div>
          )}
        </div>
      </div>
    </section>
  );
}
