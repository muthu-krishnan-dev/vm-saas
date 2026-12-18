'use client';

import { useDashboard } from '@/components/DashboardShell';

export default function Settings() {
  const { settings, setSetting, refresh } = useDashboard();

  const updateNumber = (key: 'staleThreshold' | 'defaultLimit' | 'chartPoints', value: string, min: number, max: number) => {
    const parsed = Number(value);
    if (!Number.isFinite(parsed)) return;
    setSetting(key, Math.min(max, Math.max(min, Math.round(parsed))));
  };

  return (
    <section className="content-section">
      <div className="section-header">
        <h2>Settings</h2>
        <div className="section-actions">
          <button className="btn btn-ghost btn-sm" onClick={refresh}>Refresh data</button>
        </div>
      </div>

      <div className="settings-panel">
        <SettingRow label="Theme" description="Color theme for the dashboard">
          <select value={settings.theme} onChange={event => setSetting('theme', event.target.value as 'system' | 'dark' | 'light')}>
            <option value="system">System</option>
            <option value="dark">Dark</option>
            <option value="light">Light</option>
          </select>
        </SettingRow>

        <SettingRow label="Auto-refresh" description="Reload visible data every 60 seconds">
          <input type="checkbox" checked={settings.autoRefresh} onChange={event => setSetting('autoRefresh', event.target.checked)} />
        </SettingRow>

        <SettingRow label="Compact tables" description="Reduce padding in dense tables">
          <input type="checkbox" checked={settings.compact} onChange={event => setSetting('compact', event.target.checked)} />
        </SettingRow>

        <SettingRow label="Animations" description="Enable UI transitions and animations">
          <input type="checkbox" checked={settings.animations} onChange={event => setSetting('animations', event.target.checked)} />
        </SettingRow>

        <SettingRow label="Stale threshold" description="Display preference for evidence age, in seconds">
          <input type="number" min={60} max={86400} value={settings.staleThreshold} onChange={event => updateNumber('staleThreshold', event.target.value, 60, 86400)} />
        </SettingRow>

        <SettingRow label="Default page limit" description="Rows requested for fleet and node observation views">
          <input type="number" min={10} max={500} value={settings.defaultLimit} onChange={event => updateNumber('defaultLimit', event.target.value, 10, 500)} />
        </SettingRow>

        <SettingRow label="Chart points" description="Maximum samples shown per trend chart">
          <input type="number" min={20} max={500} value={settings.chartPoints} onChange={event => updateNumber('chartPoints', event.target.value, 20, 500)} />
        </SettingRow>
      </div>

      <div className="card stacked-card">
        <div className="card-header">Keyboard Shortcuts</div>
        <div className="shortcut-grid">
          <div><kbd>Ctrl/⌘ + R</kbd><span>Refresh current data</span></div>
          <div><kbd>Esc</kbd><span>Close navigation and menus</span></div>
          <div><kbd>Alt + T</kbd><span>Cycle theme</span></div>
        </div>
      </div>
    </section>
  );
}

function SettingRow({ label, description, children }: { label: string; description: string; children: React.ReactNode }) {
  return (
    <div className="setting-row">
      <div className="setting-label">
        <span>{label}</span>
        <small>{description}</small>
      </div>
      <div className="setting-control">{children}</div>
    </div>
  );
}
