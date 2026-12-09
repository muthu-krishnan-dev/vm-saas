#!/usr/bin/env python3
import argparse
import datetime as dt
import json
import os
import sys
import uuid

import psycopg


def utcnow():
    return dt.datetime.now(dt.timezone.utc)


def iso(value):
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=dt.timezone.utc)
        return value.astimezone(dt.timezone.utc).isoformat().replace('+00:00', 'Z')
    return value


def connect(db_url_env):
    url = os.environ.get(db_url_env)
    if not url:
        raise RuntimeError(f'missing env {db_url_env}')
    return psycopg.connect(url, autocommit=False)


def audit(cur, scope, job_id, generation, runner_id, event, detail=None):
    cur.execute(
        """
        INSERT INTO infra_control.execution_audit
          (scope, job_id, generation, runner_id, event, detail)
        VALUES (%s, %s, %s, %s, %s, %s::jsonb)
        """,
        (scope, str(job_id), int(generation), runner_id, event, json.dumps(detail or {})),
    )


def acquire(scope, job_id, runner_id, owner, ttl, db_url_env='NEON_LEASE_DATABASE_URL'):
    if ttl < 1:
        return {'ok': False, 'reason': 'invalid_ttl'}
    try:
        job_uuid = str(uuid.UUID(str(job_id)))
    except ValueError:
        return {'ok': False, 'reason': 'invalid_job_id'}
    with connect(db_url_env) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO infra_control.execution_leases AS l
                  (scope, job_id, runner_id, lease_owner, generation,
                   acquired_at, renewed_at, expires_at, state, last_error)
                VALUES (%s, %s, %s, %s, 1, now(), now(),
                        now() + make_interval(secs => %s), 'active', NULL)
                ON CONFLICT (scope) DO UPDATE SET
                  job_id = EXCLUDED.job_id,
                  runner_id = EXCLUDED.runner_id,
                  lease_owner = EXCLUDED.lease_owner,
                  generation = l.generation + 1,
                  acquired_at = now(),
                  renewed_at = now(),
                  expires_at = EXCLUDED.expires_at,
                  state = 'active',
                  last_error = NULL
                WHERE l.state IN ('released', 'expired', 'failed')
                   OR l.expires_at <= now()
                RETURNING generation, expires_at
                """,
                (scope, job_uuid, runner_id, owner, ttl),
            )
            row = cur.fetchone()
            if not row:
                conn.rollback()
                return {'ok': False, 'reason': 'lease_held'}
            generation, expires_at = row
            audit(cur, scope, job_uuid, generation, runner_id, 'acquire', {'ttl_seconds': ttl, 'owner': owner})
        conn.commit()
    return {'ok': True, 'scope': scope, 'job_id': job_uuid, 'owner': owner,
            'runner_id': runner_id, 'generation': generation, 'expires_at': iso(expires_at)}


def renew(scope, job_id, owner, generation, ttl, db_url_env='NEON_LEASE_DATABASE_URL'):
    if ttl < 1:
        return {'ok': False, 'reason': 'invalid_ttl'}
    try:
        job_uuid = str(uuid.UUID(str(job_id)))
    except ValueError:
        return {'ok': False, 'reason': 'invalid_job_id'}
    with connect(db_url_env) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE infra_control.execution_leases
                   SET renewed_at = now(),
                       expires_at = now() + make_interval(secs => %s),
                       state = 'active'
                 WHERE scope = %s AND job_id = %s AND lease_owner = %s
                   AND generation = %s AND state = 'active'
                   AND expires_at > now()
                RETURNING expires_at
                """,
                (ttl, scope, job_uuid, owner, int(generation)),
            )
            row = cur.fetchone()
            if not row:
                conn.rollback()
                return {'ok': False, 'reason': 'lease_lost'}
            audit(cur, scope, job_uuid, generation, owner, 'renew', {'ttl_seconds': ttl})
        conn.commit()
    return {'ok': True, 'scope': scope, 'job_id': job_uuid, 'owner': owner,
            'generation': int(generation), 'expires_at': iso(row[0])}


def release(scope, job_id, owner, generation, db_url_env='NEON_LEASE_DATABASE_URL'):
    try:
        job_uuid = str(uuid.UUID(str(job_id)))
    except ValueError:
        return {'ok': False, 'reason': 'invalid_job_id'}
    with connect(db_url_env) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE infra_control.execution_leases
                   SET state = 'released', renewed_at = now()
                 WHERE scope = %s AND job_id = %s AND lease_owner = %s
                   AND generation = %s AND state = 'active'
                RETURNING generation
                """,
                (scope, job_uuid, owner, int(generation)),
            )
            row = cur.fetchone()
            if not row:
                conn.rollback()
                return {'ok': False, 'reason': 'lease_lost'}
            audit(cur, scope, job_uuid, generation, owner, 'release', {})
        conn.commit()
    return {'ok': True, 'scope': scope, 'job_id': job_uuid, 'owner': owner,
            'generation': int(generation), 'state': 'released'}


def abort(scope, job_id, owner, generation, reason, db_url_env='NEON_LEASE_DATABASE_URL'):
    try:
        job_uuid = str(uuid.UUID(str(job_id)))
    except ValueError:
        return {'ok': False, 'reason': 'invalid_job_id'}
    with connect(db_url_env) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE infra_control.execution_leases
                   SET state = 'failed', renewed_at = now(), last_error = %s
                 WHERE scope = %s AND job_id = %s AND lease_owner = %s
                   AND generation = %s AND state = 'active'
                RETURNING generation
                """,
                (reason[:1000], scope, job_uuid, owner, int(generation)),
            )
            row = cur.fetchone()
            if not row:
                conn.rollback()
                return {'ok': False, 'reason': 'lease_lost'}
            audit(cur, scope, job_uuid, generation, owner, 'abort', {'reason': reason[:1000]})
        conn.commit()
    return {'ok': True, 'scope': scope, 'job_id': job_uuid, 'owner': owner,
            'generation': int(generation), 'state': 'failed'}


def status(scope, db_url_env='NEON_LEASE_DATABASE_URL'):
    with connect(db_url_env) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT scope, job_id, runner_id, lease_owner, generation,
                       acquired_at, renewed_at, expires_at, state, last_error,
                       CASE WHEN state = 'active' AND expires_at <= now()
                            THEN 'expired' ELSE state END AS effective_state
                  FROM infra_control.execution_leases
                 WHERE scope = %s
                """,
                (scope,),
            )
            row = cur.fetchone()
            if not row:
                return {'ok': True, 'found': False, 'scope': scope}
            keys = ['scope', 'job_id', 'runner_id', 'owner', 'generation',
                    'acquired_at', 'renewed_at', 'expires_at', 'state',
                    'last_error', 'effective_state']
            out = dict(zip(keys, row))
            for k in ['job_id']:
                out[k] = str(out[k])
            for k in ['acquired_at', 'renewed_at', 'expires_at']:
                out[k] = iso(out[k])
    return {'ok': True, 'found': True, **out}


def list_leases(db_url_env='NEON_LEASE_DATABASE_URL'):
    with connect(db_url_env) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT scope, job_id, runner_id, lease_owner, generation,
                       expires_at, state,
                       CASE WHEN state = 'active' AND expires_at <= now()
                            THEN 'expired' ELSE state END
                  FROM infra_control.execution_leases
                 ORDER BY scope
                """
            )
            rows = []
            for r in cur.fetchall():
                rows.append({
                    'scope': r[0], 'job_id': str(r[1]), 'runner_id': r[2],
                    'owner': r[3], 'generation': r[4], 'expires_at': iso(r[5]),
                    'state': r[6], 'effective_state': r[7],
                })
    return {'ok': True, 'leases': rows}


def parser():
    ap = argparse.ArgumentParser(description='Distributed execution lease client for infra_control.')
    ap.add_argument('--db-url-env', default='NEON_LEASE_DATABASE_URL')
    sub = ap.add_subparsers(dest='command', required=True)

    p = sub.add_parser('acquire')
    p.add_argument('--scope', required=True)
    p.add_argument('--job-id', required=True)
    p.add_argument('--runner-id', required=True)
    p.add_argument('--owner', required=True)
    p.add_argument('--ttl', type=int, default=300)

    p = sub.add_parser('renew')
    p.add_argument('--scope', required=True)
    p.add_argument('--job-id', required=True)
    p.add_argument('--owner', required=True)
    p.add_argument('--generation', required=True, type=int)
    p.add_argument('--ttl', type=int, default=300)

    p = sub.add_parser('release')
    p.add_argument('--scope', required=True)
    p.add_argument('--job-id', required=True)
    p.add_argument('--owner', required=True)
    p.add_argument('--generation', required=True, type=int)

    p = sub.add_parser('abort')
    p.add_argument('--scope', required=True)
    p.add_argument('--job-id', required=True)
    p.add_argument('--owner', required=True)
    p.add_argument('--generation', required=True, type=int)
    p.add_argument('--reason', required=True)

    p = sub.add_parser('status')
    p.add_argument('--scope', required=True)

    sub.add_parser('list')
    return ap


def main():
    args = parser().parse_args()
    try:
        if args.command == 'acquire':
            result = acquire(args.scope, args.job_id, args.runner_id, args.owner, args.ttl, args.db_url_env)
        elif args.command == 'renew':
            result = renew(args.scope, args.job_id, args.owner, args.generation, args.ttl, args.db_url_env)
        elif args.command == 'release':
            result = release(args.scope, args.job_id, args.owner, args.generation, args.db_url_env)
        elif args.command == 'abort':
            result = abort(args.scope, args.job_id, args.owner, args.generation, args.reason, args.db_url_env)
        elif args.command == 'status':
            result = status(args.scope, args.db_url_env)
        elif args.command == 'list':
            result = list_leases(args.db_url_env)
        else:
            result = {'ok': False, 'reason': 'unknown_command'}
    except Exception as exc:
        result = {'ok': False, 'reason': 'database_error', 'error': exc.__class__.__name__}
    print(json.dumps(result, sort_keys=True))
    if not result.get('ok'):
        sys.exit(2)


if __name__ == '__main__':
    main()
