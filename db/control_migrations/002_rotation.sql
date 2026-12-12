-- Controller rotation experiment state (Phase: fleet rotation & activity persistence).
-- Singleton schedule/state row plus append-only handover history. Leadership itself
-- remains in execution_leases (scope 'controller'); this schema never replaces it.
-- Rehearsal/experiment only: dry-run by default at the CLI layer.

CREATE TABLE IF NOT EXISTS {{schema}}.rotation_state (
    id integer PRIMARY KEY CHECK (id = 1),
    state text NOT NULL DEFAULT 'ACTIVE',
    current_controller text,
    next_candidate text,
    next_handover_at timestamptz,
    leadership_generation bigint,
    last_candidate text,
    last_candidate_failed_at timestamptz,
    min_interval_seconds integer NOT NULL DEFAULT 7200 CHECK (min_interval_seconds > 0),
    max_interval_seconds integer NOT NULL DEFAULT 10800 CHECK (max_interval_seconds >= min_interval_seconds),
    wake_policy text NOT NULL DEFAULT 'NONE',
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT rotation_state_state
        CHECK (state IN ('ACTIVE','HANDOVER_PENDING','CANDIDATE_PREPARING',
                         'CANDIDATE_READY','LEADERSHIP_TRANSFER','HANDOVER_FAILED')),
    CONSTRAINT rotation_state_wake_policy
        CHECK (wake_policy IN ('NONE','NEXT_CANDIDATE','MANUAL'))
);

CREATE TABLE IF NOT EXISTS {{schema}}.rotation_handover_history (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    occurred_at timestamptz NOT NULL DEFAULT now(),
    from_controller text,
    to_candidate text,
    outcome text NOT NULL,
    leadership_generation_before bigint,
    leadership_generation_after bigint,
    wake_attempted boolean NOT NULL DEFAULT false,
    detail jsonb NOT NULL DEFAULT '{}'::jsonb,
    CONSTRAINT rotation_history_outcome
        CHECK (outcome IN ('succeeded','failed_no_candidate','failed_not_ready',
                           'failed_wake','failed_leadership','aborted_interrupted'))
);

CREATE INDEX IF NOT EXISTS rotation_history_time
    ON {{schema}}.rotation_handover_history (occurred_at DESC);

-- Least-privilege runtime access for the existing execution-lease role.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'infra_lease_runtime') THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON {{schema}}.rotation_state TO infra_lease_runtime';
        EXECUTE 'GRANT SELECT, INSERT ON {{schema}}.rotation_handover_history TO infra_lease_runtime';
        EXECUTE 'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {{schema}} TO infra_lease_runtime';
    END IF;
END $$;
