-- Auto-pause wake flow states (AUTO_PAUSED/WAKE_PENDING/RESUMING) plus the
-- provider_stopped ssh_state emitted since the Priority C classifier change.
-- Wider CHECK constraints only; no data change. Apply before running a
-- monitor loop configured with wake attempts (scripts/fleet_monitor.py).

ALTER TABLE {{schema}}.node_health_latest
    DROP CONSTRAINT IF EXISTS node_health_latest_health;
ALTER TABLE {{schema}}.node_health_latest
    ADD CONSTRAINT node_health_latest_health
    CHECK (health_state IN ('AVAILABLE','BUSY','SLEEPING','SUSPECT','UNAVAILABLE','MAINTENANCE','DISABLED','UNKNOWN','AUTO_PAUSED','WAKE_PENDING','RESUMING'));

ALTER TABLE {{schema}}.node_health_latest
    DROP CONSTRAINT IF EXISTS node_health_latest_ssh;
ALTER TABLE {{schema}}.node_health_latest
    ADD CONSTRAINT node_health_latest_ssh
    CHECK (ssh_state IN ('ok','timeout','refused','auth_failed','dns_failed','config_error','failed','skipped','not_applicable','unknown','provider_stopped'));

ALTER TABLE {{schema}}.health_observations
    DROP CONSTRAINT IF EXISTS health_observations_health;
ALTER TABLE {{schema}}.health_observations
    ADD CONSTRAINT health_observations_health
    CHECK (health_state IN ('AVAILABLE','BUSY','SLEEPING','SUSPECT','UNAVAILABLE','MAINTENANCE','DISABLED','UNKNOWN','AUTO_PAUSED','WAKE_PENDING','RESUMING'));
