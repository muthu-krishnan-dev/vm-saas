-- Application backup/restore metadata (additive).

CREATE TABLE IF NOT EXISTS {{schema}}.backup_plans (
    plan_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    app_id uuid NOT NULL,
    environment_name text NOT NULL DEFAULT 'default',
    name text NOT NULL,
    schedule_cron text,
    retention_days integer NOT NULL DEFAULT 7,
    enabled boolean NOT NULL DEFAULT true,
    config jsonb NOT NULL DEFAULT '{}'::jsonb,
    leader_generation bigint,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS backup_plans_app ON {{schema}}.backup_plans (app_id, environment_name);

CREATE TABLE IF NOT EXISTS {{schema}}.backup_runs (
    run_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    plan_id uuid NOT NULL,
    app_id uuid NOT NULL,
    environment_name text NOT NULL DEFAULT 'default',
    status text NOT NULL DEFAULT 'PENDING',
    artifact_uri text,
    size_bytes bigint,
    checksum text,
    started_at timestamptz,
    finished_at timestamptz,
    error text,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS backup_runs_plan ON {{schema}}.backup_runs (plan_id, created_at DESC);
CREATE INDEX IF NOT EXISTS backup_runs_app ON {{schema}}.backup_runs (app_id, created_at DESC);

CREATE TABLE IF NOT EXISTS {{schema}}.backup_artifacts (
    artifact_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id uuid NOT NULL,
    app_id uuid NOT NULL,
    uri text NOT NULL,
    size_bytes bigint,
    checksum text,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS backup_artifacts_run ON {{schema}}.backup_artifacts (run_id);

CREATE TABLE IF NOT EXISTS {{schema}}.restore_jobs (
    restore_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id uuid NOT NULL,
    app_id uuid NOT NULL,
    environment_name text NOT NULL DEFAULT 'default',
    status text NOT NULL DEFAULT 'PENDING',
    started_at timestamptz,
    finished_at timestamptz,
    error text,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS restore_jobs_run ON {{schema}}.restore_jobs (run_id);

CREATE TABLE IF NOT EXISTS {{schema}}.retention_policies (
    policy_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    scope text NOT NULL,
    target_table text NOT NULL,
    days integer NOT NULL DEFAULT 30,
    enabled boolean NOT NULL DEFAULT true,
    updated_by text,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT retention_policies_unique UNIQUE (scope, target_table)
);

CREATE TABLE IF NOT EXISTS {{schema}}.prune_runs (
    prune_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    scope text NOT NULL,
    target_table text NOT NULL,
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    deleted_rows bigint NOT NULL DEFAULT 0,
    status text NOT NULL DEFAULT 'RUNNING',
    error text
);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'infra_lease_runtime') THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON {{schema}}.backup_plans TO infra_lease_runtime';
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON {{schema}}.backup_runs TO infra_lease_runtime';
        EXECUTE 'GRANT SELECT, INSERT ON {{schema}}.backup_artifacts TO infra_lease_runtime';
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON {{schema}}.restore_jobs TO infra_lease_runtime';
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON {{schema}}.retention_policies TO infra_lease_runtime';
        EXECUTE 'GRANT SELECT, INSERT ON {{schema}}.prune_runs TO infra_lease_runtime';
        EXECUTE 'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {{schema}} TO infra_lease_runtime';
    END IF;
END $$;
