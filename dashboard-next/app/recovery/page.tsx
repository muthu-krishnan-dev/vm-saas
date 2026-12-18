import DashboardShell from '@/components/DashboardShell';
import Recovery from '@/components/sections/Recovery';

export const metadata = { title: 'Recovery · Fleet Dashboard' };

export default function RecoveryPage() {
  return <DashboardShell><Recovery /></DashboardShell>;
}
