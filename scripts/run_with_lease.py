#!/usr/bin/env python3
import argparse
import datetime as dt
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import lease


def utcnow():
    return dt.datetime.now(dt.timezone.utc)


def iso(value=None):
    value = value or utcnow()
    if isinstance(value, str):
        return value
    return value.astimezone(dt.timezone.utc).isoformat().replace('+00:00', 'Z')


class Guard:
    def __init__(self, path, scope, job_id, owner, generation):
        self.path = Path(path)
        self.scope = scope
        self.job_id = job_id
        self.owner = owner
        self.generation = generation
        self.lock = threading.Lock()

    def write(self, state, expires_at, reason=None):
        payload = {
            'state': state,
            'scope': self.scope,
            'job_id': self.job_id,
            'owner': self.owner,
            'generation': self.generation,
            'expires_at': iso(expires_at),
            'updated_at': iso(),
        }
        if reason:
            payload['reason'] = reason
        with self.lock:
            tmp = self.path.with_name(self.path.name + '.tmp')
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump(payload, f, sort_keys=True)
                f.write('\n')
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
            os.chmod(self.path, 0o600)


def terminate(proc, grace=5.0):
    if proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=grace)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except ProcessLookupError:
        pass


def main():
    if '--' not in sys.argv:
        print('usage: run_with_lease.py [options] -- <command> [args...]', file=sys.stderr)
        return 64
    split = sys.argv.index('--')
    own_args = sys.argv[1:split]
    command = sys.argv[split + 1:]
    if not command:
        print('error: command required after --', file=sys.stderr)
        return 64

    ap = argparse.ArgumentParser(description='Run a command while holding a distributed execution lease.')
    ap.add_argument('--scope', default='fleet')
    ap.add_argument('--job-id', default=None)
    ap.add_argument('--runner-id', default=socket.gethostname())
    ap.add_argument('--owner', default=None)
    ap.add_argument('--ttl', type=int, default=300)
    ap.add_argument('--renew-interval', type=float, default=None)
    ap.add_argument('--db-url-env', default='NEON_LEASE_DATABASE_URL')
    ap.add_argument('--guard-dir', default=None)
    args = ap.parse_args(own_args)

    job_id = str(uuid.UUID(args.job_id)) if args.job_id else str(uuid.uuid4())
    owner = args.owner or f'{args.runner_id}:{os.getpid()}'
    interval = args.renew_interval if args.renew_interval is not None else max(5.0, args.ttl / 3.0)

    acquired = lease.acquire(args.scope, job_id, args.runner_id, owner, args.ttl, args.db_url_env)
    if not acquired.get('ok'):
        print(json.dumps({'ok': False, 'phase': 'acquire', 'reason': acquired.get('reason')}, sort_keys=True))
        return 75

    generation = int(acquired['generation'])
    expires_at = acquired['expires_at']
    fd, guard_path = tempfile.mkstemp(prefix='lease-guard-', suffix='.json', dir=args.guard_dir)
    os.close(fd)
    os.chmod(guard_path, 0o600)
    guard = Guard(guard_path, args.scope, job_id, owner, generation)
    guard.write('active', expires_at)

    env = os.environ.copy()
    env.update({
        'LEASE_GUARD_FILE': guard_path,
        'LEASE_SCOPE': args.scope,
        'LEASE_JOB_ID': job_id,
        'LEASE_OWNER': owner,
        'LEASE_GENERATION': str(generation),
    })
    repo_root = Path(__file__).resolve().parent.parent
    callback_dir = repo_root / 'callback_plugins'
    if callback_dir.is_dir():
        existing = env.get('ANSIBLE_CALLBACK_PLUGINS', '')
        env['ANSIBLE_CALLBACK_PLUGINS'] = str(callback_dir) + ((os.pathsep + existing) if existing else '')
        enabled = env.get('ANSIBLE_CALLBACKS_ENABLED', '')
        names = [n for n in enabled.split(',') if n]
        if 'lease_guard' not in names:
            names.insert(0, 'lease_guard')
        env['ANSIBLE_CALLBACKS_ENABLED'] = ','.join(names)

    stop = threading.Event()
    lost = threading.Event()
    lost_reason = {'reason': ''}
    proc = None

    def mark_lost(reason):
        if lost.is_set():
            return
        lost_reason['reason'] = reason
        lost.set()
        guard.write('lost', expires_at, reason=reason)
        if proc is not None:
            terminate(proc)

    def renewer():
        failures = 0
        while not stop.wait(interval):
            if lost.is_set():
                return
            try:
                result = lease.renew(args.scope, job_id, owner, generation, args.ttl, args.db_url_env)
            except Exception:
                failures += 1
                if failures >= 3:
                    mark_lost('renew_database_error')
                    return
                continue
            if stop.is_set():
                return
            if not result.get('ok'):
                mark_lost(result.get('reason') or 'lease_lost')
                return
            failures = 0
            if stop.is_set():
                return
            guard.write('active', result['expires_at'])

    def on_signal(signum, frame):
        stop.set()
        guard.write('lost', expires_at, reason=f'signal_{signum}')
        if proc is not None:
            terminate(proc)

    old_handlers = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        old_handlers[sig] = signal.signal(sig, on_signal)

    rc = 127
    try:
        proc = subprocess.Popen(command, env=env, start_new_session=True)
        thread = threading.Thread(target=renewer, name='lease-renewer', daemon=True)
        thread.start()
        rc = proc.wait()
        stop.set()
        thread.join(timeout=2.0)
    except FileNotFoundError:
        stop.set()
        print(json.dumps({'ok': False, 'phase': 'spawn', 'reason': 'command_not_found'}, sort_keys=True))
        return 127
    finally:
        stop.set()
        for sig, handler in old_handlers.items():
            signal.signal(sig, handler)
        try:
            os.unlink(guard_path)
        except FileNotFoundError:
            pass

    if lost.is_set():
        print(json.dumps({'ok': False, 'phase': 'run', 'reason': lost_reason['reason'], 'child_rc': rc}, sort_keys=True))
        return 76

    released = lease.release(args.scope, job_id, owner, generation, args.db_url_env)
    if not released.get('ok'):
        print(json.dumps({'ok': False, 'phase': 'release', 'reason': released.get('reason')}, sort_keys=True))
        return 77
    if rc != 0:
        print(json.dumps({'ok': False, 'phase': 'child', 'child_rc': rc, 'state': 'released'}, sort_keys=True))
        return rc
    print(json.dumps({'ok': True, 'scope': args.scope, 'job_id': job_id, 'owner': owner,
                      'generation': generation, 'state': 'released'}, sort_keys=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
