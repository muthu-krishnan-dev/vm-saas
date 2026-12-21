-- Durable git build jobs for deployment requests (additive).

CREATE TABLE IF NOT EXISTS {{schema}}.build_jobs (
    job_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    request_id uuid NOT NULL,
    app_id uuid NOT NULL,
    environment_name text NOT NULL DEFAULT 'default',
    source_id uuid,
    repo_url text NOT NULL,
    ref text,
    commit_sha text,
    image_ref text,
    status text NOT NULL DEFAULT 'PENDING',
    attempts integer NOT NULL DEFAULT 0,
    claimed_by text,
    claim_expires_at timestamptz,
    leader_generation bigint,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    result jsonb,
    error text,
    log_ref text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    finished_at timestamptz,
    CONSTRAINT build_jobs_status CHECK (status IN ('PENDING','CLAIMED','BUILDING','PUSHING','BUILT','FAILED','CANCELLED')),
    CONSTRAINT build_jobs_request_unique UNIQUE (request_id, commit_sha, ref)
);
CREATE INDEX IF NOT EXISTS build_jobs_request_idx ON {{schema}}.build_jobs (request_id);
CREATE INDEX IF NOT EXISTS build_jobs_app_time ON {{schema}}.build_jobs (app_id, created_at DESC);
CREATE INDEX IF NOT EXISTS build_jobs_status ON {{schema}}.build_jobs (status, created_at DESC);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'infra_lease_runtime') THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON {{schema}}.build_jobs TO infra_lease_runtime';
        EXECUTE 'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {{schema}} TO infra_lease_runtime';
    END IF;
END $$;
