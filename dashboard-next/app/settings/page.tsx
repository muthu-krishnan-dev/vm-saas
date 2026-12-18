import DashboardShell from '@/components/DashboardShell';
import Settings from '@/components/sections/Settings';

export const metadata = { title: 'Settings · Fleet Dashboard' };

export default function SettingsPage() {
  return <DashboardShell><Settings /></DashboardShell>;
}
