import DashboardShell from '@/components/DashboardShell';
import Applications from '@/components/sections/Applications';

export const metadata = { title: 'Applications · Fleet Dashboard' };

export default function ApplicationsPage() {
  return <DashboardShell><Applications /></DashboardShell>;
}
