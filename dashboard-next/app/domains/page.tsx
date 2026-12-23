import DashboardShell from '@/components/DashboardShell';
import Domains from '@/components/sections/Domains';

export const metadata = { title: 'Domains · Fleet Dashboard' };

export default function DomainsPage() {
  return <DashboardShell><Domains /></DashboardShell>;
}
