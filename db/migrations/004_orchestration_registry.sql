CREATE TABLE IF NOT EXISTS {{schema}}.applications (
    app_id uuid PRIMARY KEY,
    environment text NOT NULL DEFAULT 'default',
    name text NOT NULL,
    description text NOT NULL DEFAULT '',
    app_type text NOT NULL,
    image text NOT NULL,
    spec jsonb NOT NULL,
    config_hash text NOT NULL,
    secret_refs jsonb NOT NULL DEFAULT '{}'::jsonb,
    desired_state text NOT NULL DEFAULT 'RUNNING',
    config_version bigint NOT NULL DEFAULT 1,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    deleted_at timestamptz,
    CONSTRAINT applications_app_type CHECK (app_type IN ('SERVICE','BATCH','STATEFUL')),
    CONSTRAINT applications_desired_state CHECK (desired_state IN ('RUNNING','STOPPED','REMOVED')),
    CONSTRAINT applications_name CHECK (length(name) BETWEEN 2 AND 128),
    CONSTRAINT applications_image CHECK (length(image) BETWEEN 1 AND 512)
);

CREATE UNIQUE INDEX IF NOT EXISTS applications_env_name_active
    ON {{schema}}.applications (environment, name)
    WHERE deleted_at IS NULL;

CREATE INDEX IF NOT EXISTS applications_type_state
    ON {{schema}}.applications (app_type, desired_state, updated_at DESC);

CREATE TABLE IF NOT EXISTS {{schema}}.application_placements (
    placement_id uuid PRIMARY KEY,
    app_id uuid NOT NULL REFERENCES {{schema}}.applications (app_id) ON DELETE CASCADE,
    replica_index integer NOT NULL,
    node_id text NOT NULL,
    placement_mode text NOT NULL DEFAULT 'AUTOMATIC',
    storage_owner_node_id text,
    portable boolean NOT NULL DEFAULT false,
    actual_state text NOT NULL DEFAULT 'NOT_DEPLOYED',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT application_placements_mode
        CHECK (placement_mode IN ('AUTOMATIC','PREFERRED','REQUIRED','SPREAD')),
    CONSTRAINT application_placements_actual_state
        CHECK (actual_state IN ('NOT_DEPLOYED','WAITING','PULLING','CREATING','STARTING',
                                'RUNNING','UNHEALTHY','EXITED','FAILED','STOPPED',
                                'UNAVAILABLE','UNKNOWN'))
);

CREATE UNIQUE INDEX IF NOT EXISTS application_placements_app_replica
    ON {{schema}}.application_placements (app_id, replica_index);

CREATE INDEX IF NOT EXISTS application_placements_node
    ON {{schema}}.application_placements (node_id, actual_state);
