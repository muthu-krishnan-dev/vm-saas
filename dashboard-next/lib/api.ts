export interface ApiErrorOptions {
  status: number;
  body?: unknown;
}

export class ApiError extends Error {
  status: number;
  body: unknown;

  constructor(message: string, options: ApiErrorOptions) {
    super(message);
    this.status = options.status;
    this.body = options.body;
  }
}

export function redirectToLogin(): void {
  if (typeof window === 'undefined') return;
  if (window.location.pathname === '/login/' || window.location.pathname === '/login') return;
  const next = `${window.location.pathname}${window.location.search}`;
  sessionStorage.removeItem('dashUser');
  sessionStorage.removeItem('dashToken');
  sessionStorage.removeItem('dashRole');
  window.location.assign(`/login/?next=${encodeURIComponent(next)}`);
}

export async function apiFetch<T>(url: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  const token = typeof window !== 'undefined' ? sessionStorage.getItem('dashToken') : null;
  if (token) headers.set('X-Dashboard-Token', token);

  const response = await fetch(url, {
    ...init,
    headers,
    credentials: 'include',
    cache: 'no-store',
  });

  let body: unknown = null;
  const text = await response.text();
  if (text) {
    try {
      body = JSON.parse(text);
    } catch {
      body = text;
    }
  }

  if (!response.ok) {
    if (response.status === 401) redirectToLogin();
    const message = extractMessage(body) || `Request failed (${response.status})`;
    throw new ApiError(message, { status: response.status, body });
  }

  return body as T;
}

function extractMessage(body: unknown): string | null {
  if (!body || typeof body !== 'object') return null;
  const value = (body as Record<string, unknown>).error;
  return typeof value === 'string' ? value : null;
}
