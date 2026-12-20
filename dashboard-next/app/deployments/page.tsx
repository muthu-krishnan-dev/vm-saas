import DashboardShell from '@/components/DashboardShell';
import Deployments from '@/components/sections/Deployments';

export const metadata = { title: 'Deployments · Fleet Dashboard' };

export default function DeploymentsPage() {
  return <DashboardShell><Deployments /></DashboardShell>;
}
