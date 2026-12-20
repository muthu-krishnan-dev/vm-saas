import DashboardShell from '@/components/DashboardShell';
import ApplicationWizard from '@/components/sections/ApplicationWizard';

export const metadata = { title: 'Create Application · Fleet Dashboard' };

export default function NewApplicationPage() {
  return <DashboardShell><ApplicationWizard /></DashboardShell>;
}
