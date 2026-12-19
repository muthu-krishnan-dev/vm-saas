CREATE TABLE IF NOT EXISTS {{schema}}.deployment_operations (
    operation_id uuid PRIMARY KEY,
    app_id uuid NOT NULL,
    replica_index integer NOT NULL,
    node_id text NOT NULL,
    operation_type text NOT NULL,
    status text NOT NULL DEFAULT 'PENDING',
    priority integer NOT NULL DEFAULT 100,
    idempotency_key text NOT NULL,
    config_hash text NOT NULL,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    leader_generation bigint,
    claimed_by text,
    claim_expires_at timestamptz,
    attempts integer NOT NULL DEFAULT 0,
    requested_by text,
    last_error text,
    result jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    finished_at timestamptz,
    CONSTRAINT deployment_operations_type
        CHECK (operation_type IN ('DEPLOY','STOP','RESTART','REMOVE')),
    CONSTRAINT deployment_operations_status
        CHECK (status IN ('PENDING','CLAIMED','RUNNING','SUCCEEDED','FAILED','CANCELLED'))
);

CREATE UNIQUE INDEX IF NOT EXISTS deployment_operations_idempotency
    ON {{schema}}.deployment_operations (idempotency_key);

CREATE UNIQUE INDEX IF NOT EXISTS deployment_operations_active
    ON {{schema}}.deployment_operations (app_id, replica_index, operation_type)
    WHERE status IN ('PENDING','CLAIMED','RUNNING');

CREATE INDEX IF NOT EXISTS deployment_operations_claim_order
    ON {{schema}}.deployment_operations (priority, created_at, operation_id)
    WHERE status = 'PENDING';

CREATE INDEX IF NOT EXISTS deployment_operations_app_time
    ON {{schema}}.deployment_operations (app_id, created_at DESC);

CREATE INDEX IF NOT EXISTS deployment_operations_node_time
    ON {{schema}}.deployment_operations (node_id, created_at DESC);

CREATE TABLE IF NOT EXISTS {{schema}}.application_observations (
    observation_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    app_id uuid NOT NULL,
    replica_index integer NOT NULL,
    node_id text NOT NULL,
    actual_state text NOT NULL,
    health_state text NOT NULL DEFAULT 'UNKNOWN',
    config_hash text,
    image_digest text,
    resource_usage jsonb NOT NULL DEFAULT '{}'::jsonb,
    detail jsonb NOT NULL DEFAULT '{}'::jsonb,
    observed_at timestamptz NOT NULL,
    last_success_at timestamptz,
    source text NOT NULL DEFAULT 'worker',
    CONSTRAINT application_observations_actual_state
        CHECK (actual_state IN ('NOT_DEPLOYED','WAITING','PULLING','CREATING','STARTING',
                                'RUNNING','UNHEALTHY','EXITED','FAILED','STOPPED',
                                'UNAVAILABLE','UNKNOWN'))
);

CREATE INDEX IF NOT EXISTS application_observations_app_time
    ON {{schema}}.application_observations (app_id, replica_index, observed_at DESC);

CREATE INDEX IF NOT EXISTS application_observations_node_time
    ON {{schema}}.application_observations (node_id, observed_at DESC);

CREATE TABLE IF NOT EXISTS {{schema}}.scheduling_decisions (
    decision_id uuid PRIMARY KEY,
    app_id uuid NOT NULL,
    replica_index integer NOT NULL,
    selected_node_id text,
    alternatives jsonb NOT NULL DEFAULT '[]'::jsonb,
    candidates jsonb NOT NULL DEFAULT '[]'::jsonb,
    score numeric NOT NULL DEFAULT 0,
    wake_required boolean NOT NULL DEFAULT false,
    blocking_constraints jsonb NOT NULL DEFAULT '[]'::jsonb,
    explanation text NOT NULL,
    requested_by text,
    leader_generation bigint,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS scheduling_decisions_app_time
    ON {{schema}}.scheduling_decisions (app_id, created_at DESC);

CREATE INDEX IF NOT EXISTS scheduling_decisions_node_time
    ON {{schema}}.scheduling_decisions (selected_node_id, created_at DESC);

CREATE TABLE IF NOT EXISTS {{schema}}.reconciliation_decisions (
    decision_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    app_id uuid NOT NULL,
    replica_index integer NOT NULL,
    difference_class text NOT NULL,
    severity text NOT NULL DEFAULT 'INFO',
    decision text NOT NULL,
    dedupe_key text NOT NULL UNIQUE,
    operation_id uuid,
    resolved_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS reconciliation_decisions_app_time
    ON {{schema}}.reconciliation_decisions (app_id, created_at DESC);

CREATE INDEX IF NOT EXISTS reconciliation_decisions_unresolved
    ON {{schema}}.reconciliation_decisions (decision, created_at DESC)
    WHERE resolved_at IS NULL;

CREATE TABLE IF NOT EXISTS {{schema}}.application_events (
    event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    app_id uuid NOT NULL,
    replica_index integer,
    event text NOT NULL,
    detail jsonb NOT NULL DEFAULT '{}'::jsonb,
    actor text,
    leader_generation bigint,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS application_events_app_time
    ON {{schema}}.application_events (app_id, created_at DESC);

CREATE INDEX IF NOT EXISTS application_events_time
    ON {{schema}}.application_events (created_at DESC);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'infra_lease_runtime') THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON {{schema}}.deployment_operations TO infra_lease_runtime';
        EXECUTE 'GRANT SELECT, INSERT ON {{schema}}.application_observations TO infra_lease_runtime';
        EXECUTE 'GRANT SELECT, INSERT ON {{schema}}.scheduling_decisions TO infra_lease_runtime';
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON {{schema}}.reconciliation_decisions TO infra_lease_runtime';
        EXECUTE 'GRANT SELECT, INSERT ON {{schema}}.application_events TO infra_lease_runtime';
        EXECUTE 'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {{schema}} TO infra_lease_runtime';
    END IF;
END $$;
