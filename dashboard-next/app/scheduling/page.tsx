import DashboardShell from '@/components/DashboardShell';
import Scheduling from '@/components/sections/Scheduling';

export const metadata = { title: 'Scheduling · Fleet Dashboard' };

export default function SchedulingPage() {
  return <DashboardShell><Scheduling /></DashboardShell>;
}
