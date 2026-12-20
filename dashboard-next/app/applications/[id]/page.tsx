import DashboardShell from '@/components/DashboardShell';
import ApplicationDetail from '@/components/sections/ApplicationDetail';

export const metadata = { title: 'Application · Fleet Dashboard' };

export async function generateStaticParams() {
  return [{ id: '1' }];
}

export default function ApplicationDetailPage() {
  return <DashboardShell><ApplicationDetail /></DashboardShell>;
}
