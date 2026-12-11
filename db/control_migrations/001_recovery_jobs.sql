-- Phase E Part 1: persistent recovery jobs in the control-plane schema.
-- Jobs are created by recovery policy from monitoring observations and
-- claimed under the execution lease. No execution happens in this phase
-- (Phase H); RUNNING/SUCCEEDED/FAILED are forward-compatible states.

CREATE TABLE IF NOT EXISTS {{schema}}.recovery_jobs (
    job_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    node_id text NOT NULL,
    job_type text NOT NULL DEFAULT 'NODE_RECOVERY',
    status text NOT NULL DEFAULT 'PENDING',
    priority int NOT NULL DEFAULT 100,
    reason text NOT NULL,
    evidence jsonb NOT NULL DEFAULT '{}'::jsonb,
    attempts int NOT NULL DEFAULT 0,
    claimed_by text,
    claim_expires_at timestamptz,
    lease_generation bigint,
    last_error text,
    result jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    finished_at timestamptz,
    CONSTRAINT recovery_jobs_status
        CHECK (status IN ('PENDING','CLAIMED','RUNNING','SUCCEEDED','FAILED','CANCELLED'))
);

-- At most one active job per (node, type): duplicate prevention at the DB level.
CREATE UNIQUE INDEX IF NOT EXISTS recovery_jobs_active_unique
    ON {{schema}}.recovery_jobs (node_id, job_type)
    WHERE status IN ('PENDING','CLAIMED','RUNNING');

CREATE INDEX IF NOT EXISTS recovery_jobs_claim_order
    ON {{schema}}.recovery_jobs (priority, created_at, job_id)
    WHERE status = 'PENDING';

CREATE INDEX IF NOT EXISTS recovery_jobs_node_time
    ON {{schema}}.recovery_jobs (node_id, created_at DESC);

CREATE INDEX IF NOT EXISTS recovery_jobs_status_time
    ON {{schema}}.recovery_jobs (status, created_at DESC);

-- Least-privilege runtime access for the existing execution-lease role.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'infra_lease_runtime') THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON {{schema}}.recovery_jobs TO infra_lease_runtime';
        EXECUTE 'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {{schema}} TO infra_lease_runtime';
    END IF;
END $$;
