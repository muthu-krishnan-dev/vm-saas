CREATE SCHEMA IF NOT EXISTS {{schema}};

CREATE TABLE IF NOT EXISTS {{schema}}.schema_migrations (
    version text PRIMARY KEY,
    checksum text NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS {{schema}}.infrastructure_nodes (
    node_id text PRIMARY KEY,
    display_name text NOT NULL,
    provider text NOT NULL DEFAULT 'SSH',
    region text,
    environment text NOT NULL DEFAULT 'PERSONAL',
    enabled boolean NOT NULL DEFAULT true,
    scheduling_eligible boolean NOT NULL DEFAULT true,
    maintenance_mode boolean NOT NULL DEFAULT false,
    controller_eligible boolean NOT NULL DEFAULT false,
    runtime text NOT NULL DEFAULT 'DOCKER',
    lifecycle_state text NOT NULL DEFAULT 'REGISTERED',
    cpu_cores integer,
    memory_mb integer,
    root_disk_gb numeric(10, 2),
    data_disk_gb numeric(10, 2),
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    config_version bigint NOT NULL DEFAULT 1,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    deleted_at timestamptz,
    CONSTRAINT infrastructure_nodes_node_id_format
        CHECK (node_id ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$'),
    CONSTRAINT infrastructure_nodes_lifecycle_state
        CHECK (lifecycle_state IN (
            'REGISTERED', 'AVAILABLE', 'BUSY', 'DRAINING', 'MAINTENANCE',
            'SLEEPING', 'SUSPECT', 'UNAVAILABLE', 'DISABLED', 'DEREGISTERED'
        )),
    CONSTRAINT infrastructure_nodes_cpu_cores CHECK (cpu_cores IS NULL OR cpu_cores > 0),
    CONSTRAINT infrastructure_nodes_memory_mb CHECK (memory_mb IS NULL OR memory_mb > 0),
    CONSTRAINT infrastructure_nodes_root_disk CHECK (root_disk_gb IS NULL OR root_disk_gb >= 0),
    CONSTRAINT infrastructure_nodes_data_disk CHECK (data_disk_gb IS NULL OR data_disk_gb >= 0)
);

CREATE INDEX IF NOT EXISTS infrastructure_nodes_active_idx
    ON {{schema}}.infrastructure_nodes (enabled, scheduling_eligible)
    WHERE deleted_at IS NULL;
CREATE INDEX IF NOT EXISTS infrastructure_nodes_environment_idx
    ON {{schema}}.infrastructure_nodes (environment);
CREATE INDEX IF NOT EXISTS infrastructure_nodes_runtime_idx
    ON {{schema}}.infrastructure_nodes (runtime);

CREATE TABLE IF NOT EXISTS {{schema}}.node_connections (
    node_id text PRIMARY KEY REFERENCES {{schema}}.infrastructure_nodes(node_id) ON DELETE CASCADE,
    connection_type text NOT NULL DEFAULT 'SSH',
    ansible_connection text NOT NULL DEFAULT 'ssh',
    ansible_host text NOT NULL,
    ansible_port integer NOT NULL DEFAULT 22,
    ansible_user text NOT NULL,
    provider text,
    private_key_ref text,
    known_hosts_ref text,
    host_key_policy text NOT NULL DEFAULT 'accept-new',
    extra_vars jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT node_connections_port CHECK (ansible_port BETWEEN 1 AND 65535),
    CONSTRAINT node_connections_host CHECK (length(btrim(ansible_host)) > 0),
    CONSTRAINT node_connections_user CHECK (length(btrim(ansible_user)) > 0)
);

CREATE TABLE IF NOT EXISTS {{schema}}.node_labels (
    node_id text NOT NULL REFERENCES {{schema}}.infrastructure_nodes(node_id) ON DELETE CASCADE,
    key text NOT NULL,
    value text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (node_id, key),
    CONSTRAINT node_labels_key CHECK (key ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$')
);

CREATE INDEX IF NOT EXISTS node_labels_lookup_idx
    ON {{schema}}.node_labels (key, value);

CREATE TABLE IF NOT EXISTS {{schema}}.node_capabilities (
    node_id text NOT NULL REFERENCES {{schema}}.infrastructure_nodes(node_id) ON DELETE CASCADE,
    capability text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (node_id, capability),
    CONSTRAINT node_capabilities_value CHECK (length(btrim(capability)) > 0)
);

CREATE TABLE IF NOT EXISTS {{schema}}.node_runtime_configurations (
    node_id text NOT NULL REFERENCES {{schema}}.infrastructure_nodes(node_id) ON DELETE CASCADE,
    runtime text NOT NULL,
    config jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (node_id, runtime)
);

CREATE TABLE IF NOT EXISTS {{schema}}.node_registration_events (
    event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    node_id text NOT NULL,
    event text NOT NULL,
    detail jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS node_registration_events_node_idx
    ON {{schema}}.node_registration_events (node_id, created_at DESC);

CREATE TABLE IF NOT EXISTS {{schema}}.node_state_history (
    history_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    node_id text NOT NULL,
    previous_state text,
    new_state text NOT NULL,
    reason text,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS node_state_history_node_idx
    ON {{schema}}.node_state_history (node_id, created_at DESC);

CREATE TABLE IF NOT EXISTS {{schema}}.node_maintenance_windows (
    window_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    node_id text NOT NULL REFERENCES {{schema}}.infrastructure_nodes(node_id) ON DELETE CASCADE,
    starts_at timestamptz NOT NULL,
    ends_at timestamptz NOT NULL,
    reason text,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT node_maintenance_window_range CHECK (ends_at > starts_at)
);

CREATE TABLE IF NOT EXISTS {{schema}}.inventory_outbox (
    outbox_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    node_id text,
    operation text NOT NULL,
    status text NOT NULL DEFAULT 'pending',
    attempts integer NOT NULL DEFAULT 0,
    last_error text,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    processed_at timestamptz,
    CONSTRAINT inventory_outbox_status
        CHECK (status IN ('pending', 'processing', 'done', 'failed'))
);

CREATE INDEX IF NOT EXISTS inventory_outbox_pending_idx
    ON {{schema}}.inventory_outbox (status, outbox_id)
    WHERE status IN ('pending', 'failed');

CREATE SEQUENCE IF NOT EXISTS {{schema}}.inventory_version_seq START WITH 1;

CREATE TABLE IF NOT EXISTS {{schema}}.inventory_versions (
    version bigint PRIMARY KEY,
    content_sha256 text NOT NULL,
    node_count integer NOT NULL,
    inventory_yaml text NOT NULL,
    inventory_json jsonb NOT NULL,
    source text NOT NULL DEFAULT 'infra-cli',
    note text,
    status text NOT NULL DEFAULT 'published',
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT inventory_versions_status CHECK (status IN ('published', 'superseded', 'failed'))
);

CREATE TABLE IF NOT EXISTS {{schema}}.inventory_state (
    id boolean PRIMARY KEY DEFAULT true,
    current_version bigint REFERENCES {{schema}}.inventory_versions(version),
    last_success_at timestamptz,
    last_error text,
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT inventory_state_singleton CHECK (id)
);

INSERT INTO {{schema}}.inventory_state (id)
VALUES (true)
ON CONFLICT (id) DO NOTHING;

CREATE OR REPLACE FUNCTION {{schema}}.set_updated_at()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    NEW.updated_at := now();
    IF TG_TABLE_NAME = 'infrastructure_nodes' AND TG_OP = 'UPDATE'
       AND NEW.config_version = OLD.config_version THEN
        NEW.config_version := OLD.config_version + 1;
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION {{schema}}.enqueue_inventory_change()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    v_node_id text;
BEGIN
    IF TG_OP = 'DELETE' THEN
        v_node_id := OLD.node_id;
    ELSE
        v_node_id := NEW.node_id;
    END IF;
    INSERT INTO {{schema}}.inventory_outbox (node_id, operation, payload)
    VALUES (
        v_node_id,
        lower(TG_OP),
        jsonb_build_object('table', TG_TABLE_NAME, 'node_id', v_node_id)
    );
    RETURN COALESCE(NEW, OLD);
END;
$$;

CREATE OR REPLACE FUNCTION {{schema}}.touch_node_config()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    v_node_id text;
BEGIN
    IF TG_OP = 'DELETE' THEN
        v_node_id := OLD.node_id;
    ELSE
        v_node_id := NEW.node_id;
    END IF;
    UPDATE {{schema}}.infrastructure_nodes
       SET updated_at = now()
     WHERE node_id = v_node_id;
    RETURN COALESCE(NEW, OLD);
END;
$$;

DROP TRIGGER IF EXISTS infrastructure_nodes_set_updated ON {{schema}}.infrastructure_nodes;
CREATE TRIGGER infrastructure_nodes_set_updated
    BEFORE INSERT OR UPDATE ON {{schema}}.infrastructure_nodes
    FOR EACH ROW EXECUTE FUNCTION {{schema}}.set_updated_at();

DROP TRIGGER IF EXISTS infrastructure_nodes_outbox ON {{schema}}.infrastructure_nodes;
CREATE TRIGGER infrastructure_nodes_outbox
    AFTER INSERT OR UPDATE OR DELETE ON {{schema}}.infrastructure_nodes
    FOR EACH ROW EXECUTE FUNCTION {{schema}}.enqueue_inventory_change();

DROP TRIGGER IF EXISTS node_connections_set_updated ON {{schema}}.node_connections;
CREATE TRIGGER node_connections_set_updated
    BEFORE INSERT OR UPDATE ON {{schema}}.node_connections
    FOR EACH ROW EXECUTE FUNCTION {{schema}}.set_updated_at();

DROP TRIGGER IF EXISTS node_connections_touch_node ON {{schema}}.node_connections;
CREATE TRIGGER node_connections_touch_node
    AFTER INSERT OR UPDATE OR DELETE ON {{schema}}.node_connections
    FOR EACH ROW EXECUTE FUNCTION {{schema}}.touch_node_config();

DROP TRIGGER IF EXISTS node_labels_touch_node ON {{schema}}.node_labels;
CREATE TRIGGER node_labels_touch_node
    AFTER INSERT OR UPDATE OR DELETE ON {{schema}}.node_labels
    FOR EACH ROW EXECUTE FUNCTION {{schema}}.touch_node_config();

DROP TRIGGER IF EXISTS node_capabilities_touch_node ON {{schema}}.node_capabilities;
CREATE TRIGGER node_capabilities_touch_node
    AFTER INSERT OR UPDATE OR DELETE ON {{schema}}.node_capabilities
    FOR EACH ROW EXECUTE FUNCTION {{schema}}.touch_node_config();

DROP TRIGGER IF EXISTS node_runtime_set_updated ON {{schema}}.node_runtime_configurations;
CREATE TRIGGER node_runtime_set_updated
    BEFORE INSERT OR UPDATE ON {{schema}}.node_runtime_configurations
    FOR EACH ROW EXECUTE FUNCTION {{schema}}.set_updated_at();

DROP TRIGGER IF EXISTS node_runtime_touch_node ON {{schema}}.node_runtime_configurations;
CREATE TRIGGER node_runtime_touch_node
    AFTER INSERT OR UPDATE OR DELETE ON {{schema}}.node_runtime_configurations
    FOR EACH ROW EXECUTE FUNCTION {{schema}}.touch_node_config();

DROP TRIGGER IF EXISTS inventory_outbox_set_updated ON {{schema}}.inventory_outbox;
CREATE TRIGGER inventory_outbox_set_updated
    BEFORE UPDATE ON {{schema}}.inventory_outbox
    FOR EACH ROW EXECUTE FUNCTION {{schema}}.set_updated_at();
