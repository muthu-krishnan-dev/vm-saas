import DashboardShell from '@/components/DashboardShell';
import Images from '@/components/sections/Images';

export const metadata = { title: 'Images · Fleet Dashboard' };

export default function ImagesPage() {
  return <DashboardShell><Images /></DashboardShell>;
}
