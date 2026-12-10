CREATE OR REPLACE FUNCTION {{schema}}.set_updated_at()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    NEW.updated_at := now();
    IF TG_TABLE_NAME = 'infrastructure_nodes' THEN
        IF TG_OP = 'UPDATE' AND NEW.config_version = OLD.config_version THEN
            NEW.config_version := OLD.config_version + 1;
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
