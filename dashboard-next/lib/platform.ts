import { apiFetch } from '@/lib/api';

export interface PlatformApp {
  appId: string;
  name: string;
  image: string;
  environment?: string;
}

export interface DomainRecord {
  domainId: string;
  appId: string;
  hostname: string;
  environmentName?: string;
  targetPort: number;
  tlsEnabled?: boolean;
  tlsMode?: string;
  status: string;
  dnsRecordId?: string | null;
  lastError?: string | null;
  config?: Record<string, unknown>;
  enabled?: boolean;
  createdAt?: string;
  updatedAt?: string;
  domainType?: 'custom' | 'generated';
  cloudflareZoneId?: string | null;
  cloudflareRecordId?: string | null;
  proxied?: boolean;
  dnsStatus?: string;
  verificationStatus?: string;
  certificateStatus?: string;
  lastCheckedAt?: string | null;
}

export interface DeploymentRequest {
  requestId: string;
  appId: string;
  environmentName?: string;
  sourceType: string;
  sourceRef?: string | null;
  commitSha?: string | null;
  imageRef?: string | null;
  status: string;
  claimedBy?: string | null;
  error?: string | null;
  createdAt?: string;
  updatedAt?: string;
}

export interface IngressRoute {
  routeId: string;
  appId: string;
  hostname: string;
  pathPrefix?: string;
  targetHost?: string | null;
  targetPort: number;
  tlsEnabled?: boolean;
  enabled?: boolean;
  configHash?: string;
  source?: string;
  updatedAt?: string;
}

export interface GitSource {
  sourceId: string;
  appId: string;
  provider: string;
  repoUrl: string;
  branch: string;
  commitSha?: string | null;
  deployKeyRef?: string | null;
  webhookSecretRef?: string | null;
  autoDeploy?: boolean;
  updatedAt?: string;
}

export interface WebhookDelivery {
  deliveryId: string;
  provider: string;
  providerDeliveryId: string;
  appId?: string | null;
  repoUrl?: string | null;
  eventType?: string | null;
  refName?: string | null;
  commitSha?: string | null;
  signatureValid?: boolean;
  accepted?: boolean;
  status: string;
  attempts?: number;
  error?: string | null;
  createdAt?: string;
}

export interface AuditEvent {
  auditId: number;
  appId?: string | null;
  actor?: string | null;
  action: string;
  resourceType: string;
  resourceId?: string | null;
  detail?: unknown;
  createdAt?: string;
}

export interface SecretRef {
  secretId: string;
  appId: string;
  name: string;
  provider: string;
  ref: string;
  createdAt?: string;
  updatedAt?: string;
}

export interface PlatformData {
  domains: DomainRecord[];
  requests: DeploymentRequest[];
  routes: IngressRoute[];
  sources: GitSource[];
  deliveries: WebhookDelivery[];
  audit: AuditEvent[];
  secrets: SecretRef[];
}

export async function fetchPlatformData(appId: string): Promise<PlatformData> {
  const encoded = encodeURIComponent(appId);
  const [domains, requests, routes, sources, deliveries, audit, secrets] = await Promise.all([
    apiFetch<{ domains: DomainRecord[] }>(`/api/v1/domains?appId=${encoded}&limit=200`),
    apiFetch<{ requests: DeploymentRequest[] }>(`/api/v1/deployment-requests?appId=${encoded}&limit=200`),
    apiFetch<{ routes: IngressRoute[] }>(`/api/v1/ingress/routes?appId=${encoded}`),
    apiFetch<{ sources: GitSource[] }>(`/api/v1/applications/${encoded}/git-sources`),
    apiFetch<{ deliveries: WebhookDelivery[] }>(`/api/v1/webhook-deliveries?limit=200`),
    apiFetch<{ events: AuditEvent[] }>(`/api/v1/platform/audit?appId=${encoded}&limit=200`),
    apiFetch<{ secrets: SecretRef[] }>(`/api/v1/applications/${encoded}/secret-refs`),
  ]);
  return {
    domains: domains.domains || [],
    requests: requests.requests || [],
    routes: routes.routes || [],
    sources: sources.sources || [],
    deliveries: (deliveries.deliveries || []).filter(item => !item.appId || item.appId === appId),
    audit: audit.events || [],
    secrets: secrets.secrets || [],
  };
}

export async function createDomain(appId: string, input: { hostname: string; targetPort: number; environmentName?: string; domainType?: 'custom' | 'generated'; cloudflareZoneId?: string; proxied?: boolean }): Promise<DomainRecord> {
  return apiFetch<DomainRecord>('/api/v1/domains', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ appId, ...input }),
  });
}

export async function generateDomain(appId: string, appName: string, targetPort?: number): Promise<DomainRecord> {
  return apiFetch<DomainRecord>('/api/v1/domains/generate', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ appId, appName, targetPort: targetPort || 80 }),
  });
}

export async function deleteDomain(domainId: string, confirmDeleteDns: boolean): Promise<void> {
  await apiFetch(`/api/v1/domains/${encodeURIComponent(domainId)}`, {
    method: 'DELETE',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ confirmDeleteDns }),
  });
}

export async function createDeploymentRequest(appId: string, input: { imageRef?: string; sourceType?: string; sourceRef?: string; payload?: unknown }): Promise<void> {
  await apiFetch('/api/v1/deployment-requests', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ appId, ...input }),
  });
}

export async function saveGitSource(appId: string, input: { provider: string; repoUrl: string; branch: string; autoDeploy: boolean; deployKeyRef?: string; webhookSecretRef?: string }): Promise<void> {
  await apiFetch(`/api/v1/applications/${encodeURIComponent(appId)}/git-sources`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ...input, config: {} }),
  });
}


export async function saveSecretRef(appId: string, input: { name: string; provider: string; ref: string }): Promise<void> {
  await apiFetch(`/api/v1/applications/${encodeURIComponent(appId)}/secret-refs`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(input),
  });
}

export async function deleteSecretRef(appId: string, name: string): Promise<void> {
  await apiFetch(`/api/v1/applications/${encodeURIComponent(appId)}/secret-refs/${encodeURIComponent(name)}`, { method: 'DELETE' });
}
