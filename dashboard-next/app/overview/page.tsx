import DashboardShell from '@/components/DashboardShell';
import Overview from '@/components/sections/Overview';

export const metadata = { title: 'Overview · Fleet Dashboard' };

export default function OverviewPage() {
  return <DashboardShell><Overview /></DashboardShell>;
}
