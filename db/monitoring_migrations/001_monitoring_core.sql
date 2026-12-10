-- Phase D Part 1: lightweight fleet monitoring observations.
-- Separate schema from infra_registry / infra_control / infra_secrets.
-- Observations are deduplicated by (health, ssh, runtime, failure_category)
-- change plus an hourly heartbeat; see scripts/fleet_monitor.py.

CREATE TABLE IF NOT EXISTS {{schema}}.node_health_latest (
    node_id text PRIMARY KEY,
    health_state text NOT NULL,
    provider_state text NOT NULL DEFAULT 'unknown',
    ssh_state text NOT NULL DEFAULT 'unknown',
    runtime_state text NOT NULL DEFAULT 'unknown',
    lifecycle_state text,
    failure_category text,
    failure_detail text,
    source text NOT NULL DEFAULT 'scheduler',
    consecutive_failures int NOT NULL DEFAULT 0,
    consecutive_timeouts int NOT NULL DEFAULT 0,
    metrics jsonb NOT NULL DEFAULT '{}'::jsonb,
    observed_at timestamptz NOT NULL,
    last_success_at timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT node_health_latest_health
        CHECK (health_state IN ('AVAILABLE','BUSY','SLEEPING','SUSPECT','UNAVAILABLE','MAINTENANCE','DISABLED','UNKNOWN')),
    CONSTRAINT node_health_latest_ssh
        CHECK (ssh_state IN ('ok','timeout','refused','auth_failed','dns_failed','config_error','failed','skipped','not_applicable','unknown')),
    CONSTRAINT node_health_latest_runtime
        CHECK (runtime_state IN ('ok','failed','unknown','skipped','not_applicable'))
);

CREATE TABLE IF NOT EXISTS {{schema}}.health_observations (
    observation_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    node_id text NOT NULL,
    health_state text NOT NULL,
    provider_state text NOT NULL DEFAULT 'unknown',
    ssh_state text NOT NULL DEFAULT 'unknown',
    runtime_state text NOT NULL DEFAULT 'unknown',
    failure_category text,
    failure_detail text,
    source text NOT NULL DEFAULT 'scheduler',
    metrics jsonb NOT NULL DEFAULT '{}'::jsonb,
    observed_at timestamptz NOT NULL,
    CONSTRAINT health_observations_health
        CHECK (health_state IN ('AVAILABLE','BUSY','SLEEPING','SUSPECT','UNAVAILABLE','MAINTENANCE','DISABLED','UNKNOWN'))
);

CREATE INDEX IF NOT EXISTS health_observations_node_time
    ON {{schema}}.health_observations (node_id, observed_at DESC);

CREATE TABLE IF NOT EXISTS {{schema}}.health_state_events (
    event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    node_id text NOT NULL,
    previous_health text,
    new_health text NOT NULL,
    failure_category text,
    source text NOT NULL DEFAULT 'scheduler',
    occurred_at timestamptz NOT NULL
);

CREATE INDEX IF NOT EXISTS health_state_events_time
    ON {{schema}}.health_state_events (occurred_at DESC);
CREATE INDEX IF NOT EXISTS health_state_events_node_time
    ON {{schema}}.health_state_events (node_id, occurred_at DESC);
