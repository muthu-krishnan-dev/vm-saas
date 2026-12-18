import DashboardShell from '@/components/DashboardShell';
import Monitoring from '@/components/sections/Monitoring';

export const metadata = { title: 'Monitoring · Fleet Dashboard' };

export default function MonitoringPage() {
  return <DashboardShell><Monitoring /></DashboardShell>;
}
