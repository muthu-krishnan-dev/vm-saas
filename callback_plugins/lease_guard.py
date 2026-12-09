from __future__ import absolute_import, division, print_function

import datetime as dt
import json
import os
import sys

from ansible.plugins.callback import CallbackBase

DOCUMENTATION = '''
name: lease_guard
type: aggregate
short_description: Abort playbook execution when the execution lease is lost
description:
  - Reads the lease guard file written by scripts/run_with_lease.py.
  - Fails before each task when the lease is not active, expired, or generation-mismatched.
requirements:
  - LEASE_GUARD_FILE in the controller environment
'''

CALLBACK_VERSION = 2.0
CALLBACK_NAME = 'lease_guard'
CALLBACK_TYPE = 'aggregate'
CALLBACK_NEEDS_ENABLED = True


class CallbackModule(CallbackBase):
    def _fail(self, message):
        sys.stderr.write(f'LEASE_GUARD: {message}\n')
        sys.stderr.flush()
        raise SystemExit(86)

    def _check(self):
        path = os.environ.get('LEASE_GUARD_FILE')
        if not path:
            return
        try:
            with open(path, 'r', encoding='utf-8') as f:
                state = json.load(f)
        except Exception as exc:
            self._fail(f'lease guard cannot read {path}: {exc.__class__.__name__}')

        if state.get('state') != 'active':
            reason = state.get('reason') or state.get('state') or 'unknown'
            self._fail(f'execution lease is not active: {reason}')

        expected = {
            'job_id': os.environ.get('LEASE_JOB_ID'),
            'owner': os.environ.get('LEASE_OWNER'),
            'generation': os.environ.get('LEASE_GENERATION'),
        }
        for key, want in expected.items():
            if want is None:
                continue
            have = state.get(key)
            if have is None or str(have) != str(want):
                self._fail(f'execution lease {key} mismatch')

        expires = state.get('expires_at')
        if not expires:
            self._fail('execution lease has no expires_at')
        try:
            expiry = dt.datetime.fromisoformat(expires.replace('Z', '+00:00'))
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=dt.timezone.utc)
        except Exception:
            self._fail('execution lease has invalid expires_at')
        if dt.datetime.now(dt.timezone.utc) >= expiry:
            self._fail('execution lease has expired')

    def v2_playbook_on_start(self, playbook):
        self._check()

    def v2_playbook_on_task_start(self, task, is_conditional):
        self._check()

    def v2_playbook_on_handler_task_start(self, task):
        self._check()
