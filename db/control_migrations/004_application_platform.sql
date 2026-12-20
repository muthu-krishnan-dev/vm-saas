-- Application deployment platform control-plane extensions (additive).

CREATE TABLE IF NOT EXISTS {{schema}}.deployment_requests (
    request_id uuid PRIMARY KEY,
    app_id uuid NOT NULL,
    environment_name text NOT NULL DEFAULT 'default',
    source_type text NOT NULL DEFAULT 'manual',
    source_ref text,
    commit_sha text,
    image_ref text,
    requested_by text,
    claimed_by text,
    status text NOT NULL DEFAULT 'PENDING',
    idempotency_key text,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    result jsonb,
    error text,
    leader_generation bigint,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    started_at timestamptz,
    finished_at timestamptz,
    CONSTRAINT deployment_requests_status CHECK (status IN ('PENDING','CLAIMED','BUILDING','DEPLOYING','STARTING','HEALTH_CHECKING','SUCCESS','FAILED','CANCELLED','ROLLING_BACK','ROLLED_BACK','INTERRUPTED'))
);
CREATE UNIQUE INDEX IF NOT EXISTS deployment_requests_idempotency
    ON {{schema}}.deployment_requests (idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS deployment_requests_app_time
    ON {{schema}}.deployment_requests (app_id, created_at DESC);
CREATE INDEX IF NOT EXISTS deployment_requests_status
    ON {{schema}}.deployment_requests (status, created_at DESC);

CREATE TABLE IF NOT EXISTS {{schema}}.webhook_deliveries (
    delivery_id uuid PRIMARY KEY,
    provider text NOT NULL,
    provider_delivery_id text NOT NULL,
    app_id uuid,
    repo_url text,
    event_type text NOT NULL DEFAULT '',
    ref_name text,
    commit_sha text,
    signature_valid boolean NOT NULL DEFAULT false,
    accepted boolean NOT NULL DEFAULT false,
    status text NOT NULL DEFAULT 'RECEIVED',
    attempts integer NOT NULL DEFAULT 0,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    error text,
    received_at timestamptz NOT NULL DEFAULT now(),
    processed_at timestamptz,
    CONSTRAINT webhook_deliveries_status CHECK (status IN ('RECEIVED','ACCEPTED','REJECTED','PROCESSED','FAILED','DUPLICATE'))
);
CREATE UNIQUE INDEX IF NOT EXISTS webhook_deliveries_provider_id
    ON {{schema}}.webhook_deliveries (provider, provider_delivery_id);

CREATE TABLE IF NOT EXISTS {{schema}}.deployment_audit (
    audit_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    app_id uuid,
    actor text,
    action text NOT NULL,
    resource_type text NOT NULL,
    resource_id text,
    detail jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS deployment_audit_app_time ON {{schema}}.deployment_audit (app_id, created_at DESC);

CREATE TABLE IF NOT EXISTS {{schema}}.ingress_desired_routes (
    route_id uuid PRIMARY KEY,
    app_id uuid NOT NULL,
    environment_name text NOT NULL DEFAULT 'default',
    hostname text NOT NULL,
    path_prefix text NOT NULL DEFAULT '/',
    target_node_id text,
    target_host text,
    target_port integer NOT NULL,
    tls_enabled boolean NOT NULL DEFAULT true,
    enabled boolean NOT NULL DEFAULT true,
    source text NOT NULL DEFAULT 'app-domain',
    config_hash text NOT NULL DEFAULT '',
    leader_generation bigint,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS ingress_desired_routes_host_path
    ON {{schema}}.ingress_desired_routes (hostname, path_prefix);
CREATE INDEX IF NOT EXISTS ingress_desired_routes_app ON {{schema}}.ingress_desired_routes (app_id);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'infra_lease_runtime') THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON {{schema}}.deployment_requests TO infra_lease_runtime';
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON {{schema}}.webhook_deliveries TO infra_lease_runtime';
        EXECUTE 'GRANT SELECT, INSERT ON {{schema}}.deployment_audit TO infra_lease_runtime';
        EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON {{schema}}.ingress_desired_routes TO infra_lease_runtime';
        EXECUTE 'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {{schema}} TO infra_lease_runtime';
    END IF;
END $$;
