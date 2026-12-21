'use client';

import { useEffect, useState } from 'react';
import { useRouter } from 'next/navigation';

function destination(): string {
  const requested = new URLSearchParams(window.location.search).get('next');
  if (!requested || !requested.startsWith('/') || requested.startsWith('//')) return '/overview/';
  const url = new URL(requested, window.location.origin);
  if (url.origin !== window.location.origin || url.pathname === '/login/' || url.pathname === '/login') {
    return '/overview/';
  }
  const path = url.pathname.endsWith('/') ? url.pathname : `${url.pathname}/`;
  return `${path}${url.search}`;
}

export default function LoginForm() {
  const router = useRouter();
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    const token = new URLSearchParams(window.location.search).get('token');
    if (token) {
      sessionStorage.setItem('dashToken', token);
      router.replace(destination());
      router.refresh();
    }
  }, [router]);

  const handleSubmit = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setError('');
    setLoading(true);
    const form = new FormData(event.currentTarget);
    const username = String(form.get('username') || '');
    const password = String(form.get('password') || '');
    const token = sessionStorage.getItem('dashToken');

    try {
      const response = await fetch('/api/login', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...(token ? { 'X-Dashboard-Token': token } : {}),
        },
        body: JSON.stringify({ username, password }),
        credentials: 'include',
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || 'Login failed');
      sessionStorage.setItem('dashUser', data.username || username);
      if (data.token) sessionStorage.setItem('dashToken', data.token);
      router.replace(destination());
      router.refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Login failed');
      setLoading(false);
    }
  };

  return (
    <div className="login-page">
      <div className="login-card">
        <header className="login-header">
          <div className="brand-mark" aria-hidden="true">FM</div>
          <h1>Fleet Management</h1>
          <p>Sign in to access the dashboard</p>
        </header>
        {error && <div className="error-msg visible">{error}</div>}
        <form onSubmit={handleSubmit} noValidate>
          <div className="form-group">
            <label htmlFor="username">Username</label>
            <input type="text" id="username" name="username" autoComplete="username" required autoFocus placeholder="admin" />
          </div>
          <div className="form-group">
            <label htmlFor="password">Password</label>
            <input type="password" id="password" name="password" autoComplete="current-password" required placeholder="••••••••" />
          </div>
          <button type="submit" className="btn btn-primary" style={{ width: '100%' }} disabled={loading}>
            {loading ? 'Signing in…' : 'Sign In'}
          </button>
        </form>
        <footer className="login-footer">
          <p>Fleet Management Dashboard · Read-only visualization layer</p>
        </footer>
      </div>
    </div>
  );
}
