import DashboardShell from '@/components/DashboardShell';
import Platform from '@/components/sections/Platform';

export const metadata = { title: 'Platform · Fleet Dashboard' };

export default function PlatformPage() {
  return <DashboardShell><Platform /></DashboardShell>;
}
