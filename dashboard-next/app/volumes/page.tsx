import DashboardShell from '@/components/DashboardShell';
import Volumes from '@/components/sections/Volumes';

export const metadata = { title: 'Volumes · Fleet Dashboard' };

export default function VolumesPage() {
  return <DashboardShell><Volumes /></DashboardShell>;
}
