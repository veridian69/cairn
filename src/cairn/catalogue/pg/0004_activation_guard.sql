-- The activation receipt is what lets start-up accept a catalogue, so only
-- the table's owner may write one. A table privilege cannot say that: a
-- member of pg_write_all_data inserts without holding one.
--
-- The owner is read from the catalogue: the roles' names belong to the
-- manifest, not to this file. current_user, not session_user: a member of
-- the owner role that has taken it with SET ROLE acts as the owner. A
-- superuser that has not is refused as well. The owner and a superuser can
-- still disable or drop the trigger.
--
-- EXISTS is never NULL, so an owner that cannot be read refuses.

CREATE FUNCTION cairn.store_activation_ownership() RETURNS trigger
LANGUAGE plpgsql SECURITY INVOKER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_roles r ON r.oid OPERATOR(pg_catalog.=) c.relowner
        WHERE c.oid OPERATOR(pg_catalog.=) TG_RELID
          AND r.rolname OPERATOR(pg_catalog.=) current_user
    ) THEN
        RAISE EXCEPTION USING
            ERRCODE = '23Q01',
            MESSAGE = TG_ARGV[0],
            SCHEMA = TG_TABLE_SCHEMA,
            TABLE = TG_TABLE_NAME;
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER trg_store_activation_ownership BEFORE INSERT ON cairn.store_activation
    FOR EACH ROW EXECUTE FUNCTION cairn.store_activation_ownership('store_activation_ownership');
