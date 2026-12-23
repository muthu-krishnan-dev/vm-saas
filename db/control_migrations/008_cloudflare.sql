-- Cloudflare integration (additive)
CREATE TABLE IF NOT EXISTS {{schema}}.platform_settings (
    key text PRIMARY KEY,
    value text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS {{schema}}.cloudflare_accounts (
    account_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    api_token_encrypted text NOT NULL,
    account_email text,
    status text NOT NULL DEFAULT 'connected',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS {{schema}}.cloudflare_zones (
    zone_id text PRIMARY KEY,
    account_id uuid REFERENCES {{schema}}.cloudflare_accounts(account_id) ON DELETE CASCADE,
    name text NOT NULL,
    status text,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- application_domains columns added in db/migrations/006_domain_management.sql (infra_registry)

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'infra_lease_runtime') THEN
        EXECUTE 'GRANT USAGE ON SCHEMA {{schema}} TO infra_lease_runtime';
        EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON {{schema}}.platform_settings TO infra_lease_runtime';
        EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON {{schema}}.cloudflare_accounts TO infra_lease_runtime';
        EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON {{schema}}.cloudflare_zones TO infra_lease_runtime';
    END IF;
END $$;
