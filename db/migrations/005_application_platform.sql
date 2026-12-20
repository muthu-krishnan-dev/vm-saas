-- Application deployment platform extensions (additive).

CREATE TABLE IF NOT EXISTS {{schema}}.application_environments (
    environment_id uuid PRIMARY KEY,
    app_id uuid NOT NULL REFERENCES {{schema}}.applications (app_id) ON DELETE CASCADE,
    name text NOT NULL,
    config jsonb NOT NULL DEFAULT '{}'::jsonb,
    desired_state text NOT NULL DEFAULT 'RUNNING',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    deleted_at timestamptz,
    CONSTRAINT application_environments_name CHECK (length(name) BETWEEN 1 AND 64),
    CONSTRAINT application_environments_state CHECK (desired_state IN ('RUNNING','STOPPED','REMOVED'))
);
CREATE UNIQUE INDEX IF NOT EXISTS application_environments_app_name
    ON {{schema}}.application_environments (app_id, name) WHERE deleted_at IS NULL;

CREATE TABLE IF NOT EXISTS {{schema}}.application_git_sources (
    source_id uuid PRIMARY KEY,
    app_id uuid NOT NULL REFERENCES {{schema}}.applications (app_id) ON DELETE CASCADE,
    provider text NOT NULL DEFAULT 'github',
    repo_url text NOT NULL,
    branch text NOT NULL DEFAULT 'main',
    commit_sha text,
    deploy_key_ref text,
    webhook_secret_ref text,
    auto_deploy boolean NOT NULL DEFAULT false,
    config jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT application_git_sources_provider CHECK (provider IN ('github','git','docker_image','compose'))
);

CREATE TABLE IF NOT EXISTS {{schema}}.application_webhook_inbox (
    event_id uuid PRIMARY KEY,
    source_id uuid REFERENCES {{schema}}.application_git_sources (source_id) ON DELETE SET NULL,
    provider text NOT NULL,
    delivery_id text NOT NULL,
    signature_valid boolean NOT NULL DEFAULT false,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    received_at timestamptz NOT NULL DEFAULT now(),
    processed_at timestamptz,
    status text NOT NULL DEFAULT 'RECEIVED',
    error text,
    CONSTRAINT application_webhook_inbox_status CHECK (status IN ('RECEIVED','ACCEPTED','REJECTED','PROCESSED','FAILED'))
);
CREATE UNIQUE INDEX IF NOT EXISTS application_webhook_inbox_delivery
    ON {{schema}}.application_webhook_inbox (provider, delivery_id);

CREATE TABLE IF NOT EXISTS {{schema}}.application_domains (
    domain_id uuid PRIMARY KEY,
    app_id uuid NOT NULL REFERENCES {{schema}}.applications (app_id) ON DELETE CASCADE,
    environment_name text NOT NULL DEFAULT 'default',
    hostname text NOT NULL,
    path_prefix text NOT NULL DEFAULT '/',
    target_port integer NOT NULL DEFAULT 80,
    tls_enabled boolean NOT NULL DEFAULT true,
    status text NOT NULL DEFAULT 'PENDING',
    dns_record_id text,
    last_error text,
    config jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    deleted_at timestamptz,
    CONSTRAINT application_domains_hostname CHECK (length(hostname) BETWEEN 3 AND 253),
    CONSTRAINT application_domains_status CHECK (status IN ('PENDING','VERIFIED','ACTIVE','ERROR','REMOVED'))
);
CREATE UNIQUE INDEX IF NOT EXISTS application_domains_hostname_active
    ON {{schema}}.application_domains (hostname, path_prefix) WHERE deleted_at IS NULL;

CREATE TABLE IF NOT EXISTS {{schema}}.application_routes (
    route_id uuid PRIMARY KEY,
    domain_id uuid NOT NULL REFERENCES {{schema}}.application_domains (domain_id) ON DELETE CASCADE,
    app_id uuid NOT NULL REFERENCES {{schema}}.applications (app_id) ON DELETE CASCADE,
    node_id text,
    target_host text,
    target_port integer NOT NULL,
    health_path text NOT NULL DEFAULT '/',
    enabled boolean NOT NULL DEFAULT true,
    leader_generation bigint,
    config_hash text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS application_routes_app ON {{schema}}.application_routes (app_id);

CREATE TABLE IF NOT EXISTS {{schema}}.application_audit_events (
    audit_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    app_id uuid,
    actor text,
    action text NOT NULL,
    resource_type text NOT NULL,
    resource_id text,
    detail jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS application_audit_events_app_time
    ON {{schema}}.application_audit_events (app_id, created_at DESC);

CREATE TABLE IF NOT EXISTS {{schema}}.application_secret_refs (
    secret_id uuid PRIMARY KEY,
    app_id uuid NOT NULL REFERENCES {{schema}}.applications (app_id) ON DELETE CASCADE,
    name text NOT NULL,
    provider text NOT NULL DEFAULT 'env',
    ref text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT application_secret_refs_name CHECK (length(name) BETWEEN 1 AND 128)
);
CREATE UNIQUE INDEX IF NOT EXISTS application_secret_refs_app_name
    ON {{schema}}.application_secret_refs (app_id, name);
