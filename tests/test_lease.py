#!/usr/bin/env python3
import json
import os
import shutil
import subprocess
import sys
import time
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'scripts'))
import lease  # noqa: E402


HAS_DB = bool(os.environ.get('NEON_LEASE_DATABASE_URL'))


@unittest.skipUnless(HAS_DB, 'NEON_LEASE_DATABASE_URL not set')
class LeaseTests(unittest.TestCase):
    def setUp(self):
        self.scope = f'test-lease-{int(time.time())}-{os.getpid()}-{uuid.uuid4().hex[:8]}'
        self.job = str(uuid.uuid4())

    def test_contention_fencing_and_release(self):
        a = lease.acquire(self.scope, self.job, 'runnerA', 'A:1', 30)
        self.assertTrue(a['ok'])
        self.assertEqual(a['generation'], 1)

        b = lease.acquire(self.scope, self.job, 'runnerB', 'B:1', 30)
        self.assertFalse(b['ok'])
        self.assertEqual(b['reason'], 'lease_held')

        self.assertTrue(lease.renew(self.scope, self.job, 'A:1', 1, 30)['ok'])
        self.assertTrue(lease.release(self.scope, self.job, 'A:1', 1)['ok'])

        b2 = lease.acquire(self.scope, self.job, 'runnerB', 'B:1', 30)
        self.assertTrue(b2['ok'])
        self.assertEqual(b2['generation'], 2)

        stale = lease.renew(self.scope, self.job, 'A:1', 1, 30)
        self.assertFalse(stale['ok'])
        self.assertEqual(stale['reason'], 'lease_lost')
        self.assertTrue(lease.release(self.scope, self.job, 'B:1', 2)['ok'])

    def test_expired_takeover(self):
        self.assertTrue(lease.acquire(self.scope, self.job, 'runnerA', 'A:1', 1)['ok'])
        time.sleep(1.3)
        st = lease.status(self.scope)
        self.assertTrue(st['found'])
        self.assertEqual(st['effective_state'], 'expired')
        b = lease.acquire(self.scope, self.job, 'runnerB', 'B:1', 30)
        self.assertTrue(b['ok'])
        self.assertEqual(b['generation'], 2)
        self.assertFalse(lease.renew(self.scope, self.job, 'A:1', 1, 30)['ok'])
        self.assertTrue(lease.release(self.scope, self.job, 'B:1', 2)['ok'])

    def test_wrapper_aborts_on_lease_loss(self):
        scope = self.scope
        job = self.job
        owner = f'wrapper-test:{os.getpid()}'
        cmd = [sys.executable, str(ROOT / 'scripts/run_with_lease.py'),
               '--scope', scope, '--job-id', job, '--runner-id', 'runnerA',
               '--owner', owner, '--ttl', '20', '--renew-interval', '2',
               '--', 'bash', '-c', 'sleep 20']
        p = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(4)
        rel = subprocess.run([sys.executable, str(ROOT / 'scripts/lease.py'), 'release',
                              '--scope', scope, '--job-id', job, '--owner', owner,
                              '--generation', '1'], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(rel.returncode, 0, rel.stdout + rel.stderr)
        out, err = p.communicate(timeout=20)
        self.assertEqual(p.returncode, 76, out + err)


@unittest.skipUnless(HAS_DB, 'NEON_LEASE_DATABASE_URL not set')
class LeaseGuardTests(unittest.TestCase):
    def test_lost_guard_aborts_ansible(self):
        if not shutil.which('ansible-playbook'):
            self.skipTest('ansible-playbook not installed')
        guard = ROOT / 'state' / f'lease-guard-test-{os.getpid()}.json'
        guard.parent.mkdir(parents=True, exist_ok=True)
        guard.write_text(json.dumps({
            'state': 'lost',
            'reason': 'unit_test',
            'job_id': str(uuid.uuid4()),
            'owner': 'test:1',
            'generation': 1,
            'expires_at': '2099-01-01T00:00:00Z',
        }))
        os.chmod(guard, 0o600)
        env = os.environ.copy()
        env.update({
            'ANSIBLE_CALLBACK_PLUGINS': str(ROOT / 'callback_plugins'),
            'ANSIBLE_CALLBACKS_ENABLED': 'lease_guard',
            'LEASE_GUARD_FILE': str(guard),
            'LEASE_JOB_ID': '00000000-0000-0000-0000-000000000001',
            'LEASE_OWNER': 'test:1',
            'LEASE_GENERATION': '1',
        })
        try:
            p = subprocess.run(
                ['ansible-playbook', '-i', 'inventory/hosts.yml', 'playbooks/ping.yml', '--limit', 'worker_mgmt'],
                cwd=ROOT, env=env, capture_output=True, text=True,
            )
        finally:
            guard.unlink(missing_ok=True)
        self.assertEqual(p.returncode, 86, p.stdout + p.stderr)
        self.assertIn('LEASE_GUARD:', p.stderr)


if __name__ == '__main__':
    unittest.main(verbosity=2)
