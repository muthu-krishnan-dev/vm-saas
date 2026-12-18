'use client';

import { useEffect } from 'react';
import { useRouter } from 'next/navigation';

export default function HomePage() {
  const router = useRouter();

  useEffect(() => {
    router.replace('/overview/');
  }, [router]);

  return (
    <div className="login-page">
      <div className="loading"><div className="spinner" />Opening dashboard…</div>
    </div>
  );
}
