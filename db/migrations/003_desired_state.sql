-- Phase C: Desired vs Observed State
-- Adds desired_* columns to infrastructure_nodes for intent tracking

ALTER TABLE {{schema}}.infrastructure_nodes
    ADD COLUMN IF NOT EXISTS desired_lifecycle_state text,
    ADD COLUMN IF NOT EXISTS desired_enabled boolean,
    ADD COLUMN IF NOT EXISTS desired_scheduling_eligible boolean,
    ADD COLUMN IF NOT EXISTS desired_maintenance_mode boolean,
    ADD COLUMN IF NOT EXISTS desired_controller_eligible boolean,
    ADD COLUMN IF NOT EXISTS desired_runtime text,
    ADD COLUMN IF NOT EXISTS desired_cpu_cores integer,
    ADD COLUMN IF NOT EXISTS desired_memory_mb integer,
    ADD COLUMN IF NOT EXISTS desired_root_disk_gb numeric(10, 2),
    ADD COLUMN IF NOT EXISTS desired_data_disk_gb numeric(10, 2);

-- Add constraint for desired_lifecycle_state
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.table_constraints
        WHERE table_schema = '{{schema}}'
        AND table_name = 'infrastructure_nodes'
        AND constraint_name = 'infrastructure_nodes_desired_lifecycle_state'
    ) THEN
        ALTER TABLE {{schema}}.infrastructure_nodes
            ADD CONSTRAINT infrastructure_nodes_desired_lifecycle_state
            CHECK (desired_lifecycle_state IS NULL OR desired_lifecycle_state IN (
                'REGISTERED', 'AVAILABLE', 'BUSY', 'DRAINING', 'MAINTENANCE',
                'SLEEPING', 'SUSPECT', 'UNAVAILABLE', 'DISABLED', 'DEREGISTERED'
            ));
    END IF;
END $$;

-- Add desired_runtime constraint
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.table_constraints
        WHERE table_schema = '{{schema}}'
        AND table_name = 'infrastructure_nodes'
        AND constraint_name = 'infrastructure_nodes_desired_runtime'
    ) THEN
        ALTER TABLE {{schema}}.infrastructure_nodes
            ADD CONSTRAINT infrastructure_nodes_desired_runtime
            CHECK (desired_runtime IS NULL OR desired_runtime ~ '^[A-Za-z0-9_]+$');
    END IF;
END $$;

-- Add positive integer constraints for desired resources
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.table_constraints
        WHERE table_schema = '{{schema}}'
        AND table_name = 'infrastructure_nodes'
        AND constraint_name = 'infrastructure_nodes_desired_cpu_cores'
    ) THEN
        ALTER TABLE {{schema}}.infrastructure_nodes
            ADD CONSTRAINT infrastructure_nodes_desired_cpu_cores
            CHECK (desired_cpu_cores IS NULL OR desired_cpu_cores > 0);
    END IF;
END $$;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.table_constraints
        WHERE table_schema = '{{schema}}'
        AND table_name = 'infrastructure_nodes'
        AND constraint_name = 'infrastructure_nodes_desired_memory_mb'
    ) THEN
        ALTER TABLE {{schema}}.infrastructure_nodes
            ADD CONSTRAINT infrastructure_nodes_desired_memory_mb
            CHECK (desired_memory_mb IS NULL OR desired_memory_mb > 0);
    END IF;
END $$;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.table_constraints
        WHERE table_schema = '{{schema}}'
        AND table_name = 'infrastructure_nodes'
        AND constraint_name = 'infrastructure_nodes_desired_root_disk'
    ) THEN
        ALTER TABLE {{schema}}.infrastructure_nodes
            ADD CONSTRAINT infrastructure_nodes_desired_root_disk
            CHECK (desired_root_disk_gb IS NULL OR desired_root_disk_gb >= 0);
    END IF;
END $$;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.table_constraints
        WHERE table_schema = '{{schema}}'
        AND table_name = 'infrastructure_nodes'
        AND constraint_name = 'infrastructure_nodes_desired_data_disk'
    ) THEN
        ALTER TABLE {{schema}}.infrastructure_nodes
            ADD CONSTRAINT infrastructure_nodes_desired_data_disk
            CHECK (desired_data_disk_gb IS NULL OR desired_data_disk_gb >= 0);
    END IF;
END $$;

-- Index for nodes with desired state drift
CREATE INDEX IF NOT EXISTS infrastructure_nodes_drift_idx
    ON {{schema}}.infrastructure_nodes (node_id)
    WHERE (
        (desired_lifecycle_state IS NOT NULL AND desired_lifecycle_state != lifecycle_state)
        OR (desired_enabled IS NOT NULL AND desired_enabled != enabled)
        OR (desired_scheduling_eligible IS NOT NULL AND desired_scheduling_eligible != scheduling_eligible)
        OR (desired_maintenance_mode IS NOT NULL AND desired_maintenance_mode != maintenance_mode)
        OR (desired_controller_eligible IS NOT NULL AND desired_controller_eligible != controller_eligible)
    );
