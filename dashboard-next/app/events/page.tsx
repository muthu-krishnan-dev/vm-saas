import DashboardShell from '@/components/DashboardShell';
import Events from '@/components/sections/Events';

export const metadata = { title: 'Events · Fleet Dashboard' };

export default function EventsPage() {
  return <DashboardShell><Events /></DashboardShell>;
}
