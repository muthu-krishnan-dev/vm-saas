-- Domain management / Cloudflare integration (additive, infra_registry)

ALTER TABLE {{schema}}.application_domains
  ADD COLUMN IF NOT EXISTS domain_type text NOT NULL DEFAULT 'custom',
  ADD COLUMN IF NOT EXISTS cloudflare_zone_id text,
  ADD COLUMN IF NOT EXISTS cloudflare_record_id text,
  ADD COLUMN IF NOT EXISTS proxied boolean NOT NULL DEFAULT true,
  ADD COLUMN IF NOT EXISTS dns_status text NOT NULL DEFAULT 'pending',
  ADD COLUMN IF NOT EXISTS verification_status text NOT NULL DEFAULT 'pending',
  ADD COLUMN IF NOT EXISTS certificate_status text NOT NULL DEFAULT 'pending',
  ADD COLUMN IF NOT EXISTS last_checked_at timestamptz;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint WHERE conname = 'application_domains_domain_type_check'
  ) THEN
    ALTER TABLE {{schema}}.application_domains
      ADD CONSTRAINT application_domains_domain_type_check
      CHECK (domain_type IN ('custom', 'generated'));
  END IF;
END $$;

CREATE INDEX IF NOT EXISTS application_domains_status_idx
  ON {{schema}}.application_domains (status, dns_status);
