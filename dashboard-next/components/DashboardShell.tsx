'use client';

import Link from 'next/link';
import { usePathname, useRouter } from 'next/navigation';
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { apiFetch, redirectToLogin } from '@/lib/api';

type Theme = 'system' | 'dark' | 'light';

interface Settings {
  theme: Theme;
  autoRefresh: boolean;
  compact: boolean;
  animations: boolean;
  staleThreshold: number;
  defaultLimit: number;
  chartPoints: number;
}

type SettingKey = keyof Settings;
type Role = 'viewer' | 'operator' | 'admin';

const roleRank: Record<Role, number> = { viewer: 0, operator: 1, admin: 2 };

function normalizeRole(value: unknown): Role {
  return value === 'admin' || value === 'operator' || value === 'viewer' ? value : 'viewer';
}

interface DashboardContextValue {
  username: string;
  role: Role;
  can: (required: Role) => boolean;
  refreshKey: number;
  refresh: () => void;
  settings: Settings;
  setSetting: <K extends SettingKey>(key: K, value: Settings[K]) => void;
  showToast: (message: string, type?: 'info' | 'success' | 'error') => void;
}

const defaultSettings: Settings = {
  theme: 'system',
  autoRefresh: true,
  compact: false,
  animations: true,
  staleThreshold: 900,
  defaultLimit: 50,
  chartPoints: 100,
};

const DashboardContext = createContext<DashboardContextValue | null>(null);

export function useDashboard(): DashboardContextValue {
  const value = useContext(DashboardContext);
  if (!value) throw new Error('useDashboard must be used inside DashboardShell');
  return value;
}

export function useDashboardData<T>(url: string, externalRefreshKey?: number) {
  const { settings } = useDashboard();
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshKey, setRefreshKey] = useState(0);

  useEffect(() => {
    if (!url) {
      setData(null);
      setError(null);
      setLoading(false);
      return;
    }
    let active = true;
    setLoading(true);
    setError(null);
    apiFetch<T>(url)
      .then(value => {
        if (active) setData(value);
      })
      .catch(err => {
        if (active) setError(err instanceof Error ? err.message : 'Failed to load data');
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [url, refreshKey, externalRefreshKey, settings.staleThreshold, settings.defaultLimit, settings.chartPoints]);

  const reload = useCallback(() => setRefreshKey(k => k + 1), []);

  return { data, error, loading, reload };
}

const sections = [
  { id: 'overview', label: 'Overview', icon: '📊' },
  { id: 'applications', label: 'Applications', icon: '📦' },
  { id: 'deployments', label: 'Deployments', icon: '🚀' },
  { id: 'platform', label: 'Platform', icon: '🧩' },
  { id: 'events', label: 'Events', icon: '📋' },
  { id: 'domains', label: 'Domains', icon: '🌐' },
  { id: 'images', label: 'Images', icon: '🐳' },
  { id: 'volumes', label: 'Volumes', icon: '💾' },
  { id: 'scheduling', label: 'Scheduling', icon: '📅' },
  { id: 'fleet', label: 'Fleet', icon: '🖥️' },
  { id: 'leadership', label: 'Leadership', icon: '👑' },
  { id: 'monitoring', label: 'Monitoring', icon: '📈' },
  { id: 'recovery', label: 'Recovery', icon: '🔧' },
  { id: 'settings', label: 'Settings', icon: '⚙️' },
];

export default function DashboardShell({ children }: { children: ReactNode }) {
  const router = useRouter();
  const pathname = usePathname();
  const currentPath = pathname?.endsWith('/') ? pathname : `${pathname}/`;
  const [username, setUsername] = useState('dashboard');
  const [role, setRole] = useState<Role>('viewer');
  const [authorized, setAuthorized] = useState(false);
  const [refreshKey, setRefreshKey] = useState(0);
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const [settings, setSettings] = useState<Settings>(defaultSettings);
  const [toasts, setToasts] = useState<Array<{ id: number; message: string; type: 'info' | 'success' | 'error' }>>([]);
  const refreshTimer = useRef<ReturnType<typeof setInterval> | null>(null);

  const applyTheme = useCallback((theme: Theme) => {
    const dark = theme === 'dark' || (theme === 'system' && window.matchMedia('(prefers-color-scheme: dark)').matches);
    document.documentElement.setAttribute('data-theme', theme);
    document.documentElement.style.colorScheme = dark ? 'dark' : 'light';
  }, []);

  useEffect(() => {
    const stored = {
      theme: (localStorage.getItem('theme') as Theme | null) || defaultSettings.theme,
      autoRefresh: localStorage.getItem('autoRefresh'),
      compact: localStorage.getItem('compact'),
      animations: localStorage.getItem('animations'),
      staleThreshold: localStorage.getItem('stale-threshold'),
      defaultLimit: localStorage.getItem('default-limit'),
      chartPoints: localStorage.getItem('chart-points'),
    };
    const next: Settings = {
      theme: ['system', 'dark', 'light'].includes(stored.theme) ? stored.theme : 'system',
      autoRefresh: stored.autoRefresh === null ? true : stored.autoRefresh === 'true',
      compact: stored.compact === 'true',
      animations: stored.animations === null ? true : stored.animations === 'true',
      staleThreshold: numberSetting(stored.staleThreshold, defaultSettings.staleThreshold),
      defaultLimit: numberSetting(stored.defaultLimit, defaultSettings.defaultLimit),
      chartPoints: numberSetting(stored.chartPoints, defaultSettings.chartPoints),
    };
    setSettings(next);
    applyTheme(next.theme);
    setUsername(sessionStorage.getItem('dashUser') || 'dashboard');
    setRole(normalizeRole(sessionStorage.getItem('dashRole')));

    apiFetch<{ authenticated?: boolean; username?: string; role?: string }>('/api/auth/status')
      .then(status => {
        if (!status.authenticated) throw new Error('unauthorized');
        if (status.username) {
          setUsername(status.username);
          sessionStorage.setItem('dashUser', status.username);
        }
        const nextRole = normalizeRole(status.role);
        setRole(nextRole);
        sessionStorage.setItem('dashRole', nextRole);
        setAuthorized(true);
      })
      .catch(() => redirectToLogin());
  }, [applyTheme]);

  useEffect(() => {
    document.body.classList.toggle('compact', settings.compact);
    document.body.classList.toggle('no-anim', !settings.animations);
  }, [settings.compact, settings.animations]);

  useEffect(() => {
    const media = window.matchMedia('(prefers-color-scheme: dark)');
    const onChange = () => {
      if (settings.theme === 'system') applyTheme('system');
    };
    media.addEventListener('change', onChange);
    return () => media.removeEventListener('change', onChange);
  }, [applyTheme, settings.theme]);

  const refresh = useCallback(() => setRefreshKey(value => value + 1), []);

  useEffect(() => {
    if (!authorized || !settings.autoRefresh) return;
    refreshTimer.current = setInterval(refresh, 60_000);
    return () => {
      if (refreshTimer.current) clearInterval(refreshTimer.current);
      refreshTimer.current = null;
    };
  }, [authorized, settings.autoRefresh, refresh]);

  const showToast = useCallback((message: string, type: 'info' | 'success' | 'error' = 'info') => {
    const id = Date.now() + Math.random();
    setToasts(current => [...current, { id, message, type }]);
    setTimeout(() => setToasts(current => current.filter(toast => toast.id !== id)), 4000);
  }, []);

  const setSetting = useCallback(<K extends SettingKey>(key: K, value: Settings[K]) => {
    setSettings(current => {
      const next = { ...current, [key]: value };
      const storageKey: Record<SettingKey, string> = {
        theme: 'theme',
        autoRefresh: 'autoRefresh',
        compact: 'compact',
        animations: 'animations',
        staleThreshold: 'stale-threshold',
        defaultLimit: 'default-limit',
        chartPoints: 'chart-points',
      };
      localStorage.setItem(storageKey[key], String(value));
      if (key === 'theme') applyTheme(value as Theme);
      return next;
    });
  }, [applyTheme]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'r') {
        event.preventDefault();
        refresh();
        showToast('Refreshed', 'success');
      } else if (event.key === 'Escape') {
        setSidebarOpen(false);
        setMenuOpen(false);
      } else if (event.altKey && event.key.toLowerCase() === 't') {
        const order: Theme[] = ['system', 'dark', 'light'];
        const current = order.indexOf(settings.theme);
        setSetting('theme', order[(current + 1) % order.length]);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [refresh, settings.theme, setSetting, showToast]);

  const handleLogout = async () => {
    try {
      await apiFetch('/api/logout', { method: 'POST' });
    } catch {
      redirectToLogin();
      return;
    }
    sessionStorage.removeItem('dashUser');
    sessionStorage.removeItem('dashToken');
    sessionStorage.removeItem('dashRole');
    router.replace('/login/');
    router.refresh();
  };

  const value = useMemo<DashboardContextValue>(() => ({
    username,
    role,
    can: (required: Role) => roleRank[role] >= roleRank[required],
    refreshKey,
    refresh,
    settings,
    setSetting,
    showToast,
  }), [username, role, refreshKey, refresh, settings, setSetting, showToast]);

  if (!authorized) {
    return (
      <div className="login-page">
        <div className="loading"><div className="spinner" />Checking session…</div>
      </div>
    );
  }

  return (
    <DashboardContext.Provider value={value}>
      <div className="main">
        <aside className={`sidebar ${sidebarOpen ? 'open' : ''}`} aria-label="Main navigation">
          <div className="sidebar-header">
            <Link href="/overview/" className="brand" onClick={() => setSidebarOpen(false)}>
              <span className="brand-mark">FM</span>
              Fleet Dashboard
            </Link>
          </div>
          <nav>
            {sections.map(section => (
              <Link
                key={section.id}
                href={`/${section.id}/`}
                className={`nav-item ${currentPath === `/${section.id}/` ? 'active' : ''}`}
                onClick={() => setSidebarOpen(false)}
              >
                <span>{section.icon}</span>
                <span>{section.label}</span>
              </Link>
            ))}
          </nav>
        </aside>

        {sidebarOpen && <button className="sidebar-scrim" aria-label="Close navigation" onClick={() => setSidebarOpen(false)} />}

        <header className="topbar">
          <div className="topbar-left">
            <button className="sidebar-toggle" onClick={() => setSidebarOpen(!sidebarOpen)} aria-label="Toggle sidebar">
              <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                <line x1="3" y1="6" x2="21" y2="6" />
                <line x1="3" y1="12" x2="21" y2="12" />
                <line x1="3" y1="18" x2="21" y2="18" />
              </svg>
            </button>
            <div className="brand">
              <span className="brand-mark">FM</span>
              Fleet Management
            </div>
          </div>
          <div className="topbar-right">
            <button className="btn btn-ghost btn-sm" onClick={() => { refresh(); showToast('Refreshed', 'success'); }}>Refresh</button>
            <label className="auto-toggle">
              <input
                type="checkbox"
                checked={settings.autoRefresh}
                onChange={event => setSetting('autoRefresh', event.target.checked)}
              />
              Auto
            </label>
            <div className="connection-status connected">
              <span className="dot" />
              <span>Connected</span>
            </div>
            <select
              aria-label="Theme"
              value={settings.theme}
              onChange={event => setSetting('theme', event.target.value as Theme)}
              className="theme-select"
            >
              <option value="system">System</option>
              <option value="dark">Dark</option>
              <option value="light">Light</option>
            </select>
            <div className="user-menu">
              <button className="user-menu-btn" onClick={() => setMenuOpen(!menuOpen)} aria-expanded={menuOpen}>
                <span>{username}</span>
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                  <polyline points="6 9 12 15 18 9" />
                </svg>
              </button>
              {menuOpen && (
                <div className="dropdown">
                  <button className="dropdown-item" onClick={() => { refresh(); setMenuOpen(false); showToast('Refreshed', 'success'); }}>Refresh</button>
                  <button className="dropdown-item" onClick={() => setSetting('autoRefresh', !settings.autoRefresh)}>
                    {settings.autoRefresh ? 'Disable' : 'Enable'} auto-refresh
                  </button>
                  <button className="dropdown-item" onClick={handleLogout}>Sign out</button>
                </div>
              )}
            </div>
          </div>
        </header>

        <main className="dashboard-main">
          {children}
          <footer className="app-footer">
            Read-only visualization · No control actions · Data comes only from stored monitoring observations
          </footer>
        </main>

        <div className="toast-stack">
          {toasts.map(toast => (
            <div key={toast.id} className={`toast ${toast.type}`}>{toast.message}</div>
          ))}
        </div>
      </div>
    </DashboardContext.Provider>
  );
}

function numberSetting(value: string | null, fallback: number): number {
  const parsed = Number(value);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : fallback;
}
