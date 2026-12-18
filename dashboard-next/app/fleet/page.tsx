import DashboardShell from '@/components/DashboardShell';
import Fleet from '@/components/sections/Fleet';

export const metadata = { title: 'Fleet · Fleet Dashboard' };

export default function FleetPage() {
  return <DashboardShell><Fleet /></DashboardShell>;
}
