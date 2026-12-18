export function formatTime(iso?: string | null): string {
  if (!iso) return '--';
  return iso.replace('T', ' ').replace(/Z$/, 'Z');
}

export function relativeTime(iso?: string | null): string {
  if (!iso) return '--';
  const time = Date.parse(iso);
  if (Number.isNaN(time)) return iso;
  const seconds = Math.max(0, Math.floor((Date.now() - time) / 1000));
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
  return `${Math.floor(seconds / 86400)}d ago`;
}

export function untilTime(iso?: string | null): string {
  if (!iso) return '--';
  const time = Date.parse(iso);
  if (Number.isNaN(time)) return iso;
  return `${relativeTime(iso).replace('ago', 'from now')}`;
}

export function formatDuration(seconds?: number | null): string {
  if (!Number.isFinite(seconds ?? NaN)) return '--';
  const value = Math.max(0, Math.floor(seconds as number));
  const hours = Math.floor(value / 3600);
  const minutes = Math.floor((value % 3600) / 60);
  const remainder = value % 60;
  if (hours) return `${hours}h ${minutes}m`;
  if (minutes) return `${minutes}m ${remainder}s`;
  return `${remainder}s`;
}

export function healthClass(state?: string | null): string {
  switch (state) {
    case 'AVAILABLE':
      return 'ok';
    case 'SUSPECT':
    case 'WAKE_PENDING':
    case 'RESUMING':
      return 'warn';
    case 'UNAVAILABLE':
    case 'UNKNOWN':
    case 'FAILED':
      return 'danger';
    case 'DISABLED':
    case 'SLEEPING':
      return 'disabled';
    default:
      return 'muted';
  }
}

export function evidenceClass(evidence?: string | null): string {
  if (evidence === 'verified-ssh' || evidence === 'local') return 'verified';
  if (evidence === 'inferred-tailscale') return 'inferred';
  return 'muted';
}

export function evidenceLabel(evidence?: string | null, sshState?: string | null): string {
  const labels: Record<string, string> = {
    'verified-ssh': 'verified · SSH',
    local: 'verified · local',
    'inferred-tailscale': 'inferred · Tailscale',
    none: 'no evidence',
  };
  return labels[evidence || ''] || `probe · ${sshState || '?'}`;
}
