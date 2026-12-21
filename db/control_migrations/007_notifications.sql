-- Notification channels, subscriptions, and delivery outbox (additive).

CREATE TABLE IF NOT EXISTS {{schema}}.notification_channels (
    channel_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    app_id uuid,
    environment_name text NOT NULL DEFAULT 'default',
    name text NOT NULL,
    provider text NOT NULL,
    config jsonb NOT NULL DEFAULT '{}'::jsonb,
    enabled boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS notification_channels_app ON {{schema}}.notification_channels (app_id, environment_name);

CREATE TABLE IF NOT EXISTS {{schema}}.notification_subscriptions (
    subscription_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    app_id uuid NOT NULL,
    environment_name text NOT NULL DEFAULT 'default',
    channel_id uuid NOT NULL,
    event_types jsonb NOT NULL DEFAULT '[]'::jsonb,
    enabled boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS notification_subscriptions_app ON {{schema}}.notification_subscriptions (app_id, environment_name);

CREATE TABLE IF NOT EXISTS {{schema}}.notification_deliveries (
    delivery_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    subscription_id uuid NOT NULL,
    channel_id uuid NOT NULL,
    app_id uuid NOT NULL,
    environment_name text NOT NULL DEFAULT 'default',
    event_type text NOT NULL,
    dedupe_key text NOT NULL,
    status text NOT NULL DEFAULT 'PENDING',
    attempts integer NOT NULL DEFAULT 0,
    last_error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS notification_deliveries_dedupe ON {{schema}}.notification_deliveries (dedupe_key);
CREATE INDEX IF NOT EXISTS notification_deliveries_status ON {{schema}}.notification_deliveries (status, created_at DESC);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'infra_lease_runtime') THEN
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON {{schema}}.notification_channels TO infra_lease_runtime';
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON {{schema}}.notification_subscriptions TO infra_lease_runtime';
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON {{schema}}.notification_deliveries TO infra_lease_runtime';
        EXECUTE 'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {{schema}} TO infra_lease_runtime';
    END IF;
END $$;
