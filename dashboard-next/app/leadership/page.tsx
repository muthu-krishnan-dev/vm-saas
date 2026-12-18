import DashboardShell from '@/components/DashboardShell';
import Leadership from '@/components/sections/Leadership';

export const metadata = { title: 'Leadership · Fleet Dashboard' };

export default function LeadershipPage() {
  return <DashboardShell><Leadership /></DashboardShell>;
}
