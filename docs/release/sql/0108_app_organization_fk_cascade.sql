-- UPDATE-SAFETY-0108 remedy (see docs/release/UPDATE-SAFETY-0108.md).
--
-- For a database that applied prism 0108_mcp_upstream_client_per_app with its
-- FIRST body (commit 4047c9d0 added this file and that body, kept as
-- futureagi/agentcc/tests/data/prism_0108_first_body_431d16eb.py.txt): there
-- the foreign key on
-- agentcc_mcp_upstream_client.app_organization_id has no ON DELETE action
-- (confdeltype 'a'). This puts it back under the same name as
-- ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED, the same DDL the current
-- 0108 body runs. Django's recorded migration state does not change.
--
-- One READ COMMITTED transaction. It resolves the tables on the session's
-- search_path (set it to the application's schema; it stops if either table
-- is missing or they sit in different schemas), locks the client table, then
-- reads django_migrations and pg_constraint. It changes nothing when 0108 is
-- not recorded and its column is absent, or when the key already cascades
-- ('c'). Any other state stops with an error and changes nothing: 0108
-- recorded without its column (or the reverse); not exactly one key on the
-- column; a key that is not a validated one-column reference to the same
-- schema's accounts_organization(id), ON UPDATE NO ACTION, MATCH SIMPLE,
-- DEFERRABLE INITIALLY DEFERRED; or a disabled trigger of that key. A comment
-- on the key is kept. Safe to run more than once.
--
-- Run:  psql -v ON_ERROR_STOP=1 -X -f docs/release/sql/0108_app_organization_fk_cascade.sql
BEGIN ISOLATION LEVEL READ COMMITTED;
SET LOCAL lock_timeout = '5s';
DO $$
DECLARE
    client_table regclass := to_regclass('agentcc_mcp_upstream_client');
    recorded_table regclass := to_regclass('django_migrations');
    organization_table regclass;
    app_schema oid;
    recorded boolean;
    has_column boolean;
    fk_name text;
    fk_deltype "char";
    fk_shape text;
    fk_comment text;
    fk_count integer := 0;
BEGIN
    IF client_table IS NULL OR recorded_table IS NULL THEN
        RAISE EXCEPTION
            'UPDATE-SAFETY-0108: agentcc_mcp_upstream_client or django_migrations is not on search_path (%); set search_path to the application schema', current_setting('search_path');
    END IF;
    SELECT relnamespace INTO app_schema FROM pg_class WHERE oid = client_table;
    IF app_schema <> (SELECT relnamespace FROM pg_class WHERE oid = recorded_table) THEN
        RAISE EXCEPTION
            'UPDATE-SAFETY-0108: % and % are in different schemas; set search_path to the application schema', client_table, recorded_table;
    END IF;
    SELECT c.oid INTO organization_table
      FROM pg_class c
     WHERE c.relnamespace = app_schema AND c.relname = 'accounts_organization';
    -- Hold the table before reading its state, so a second run waits for the
    -- first and then reads the result.
    EXECUTE format('LOCK TABLE %s IN ACCESS EXCLUSIVE MODE', client_table);
    EXECUTE format(
        'SELECT EXISTS (SELECT 1 FROM %s WHERE app = %L AND name = %L)',
        recorded_table, 'prism', '0108_mcp_upstream_client_per_app'
    ) INTO recorded;
    SELECT EXISTS (
        SELECT 1 FROM pg_attribute
         WHERE attrelid = client_table
           AND attname = 'app_organization_id' AND NOT attisdropped
    ) INTO has_column;
    IF NOT recorded AND NOT has_column THEN
        RAISE NOTICE 'UPDATE-SAFETY-0108: 0108 not applied in %; nothing to do', app_schema::regnamespace;
        RETURN;
    END IF;
    IF recorded <> has_column THEN
        RAISE EXCEPTION
            'UPDATE-SAFETY-0108: 0108 recorded=% but app_organization_id present=%; applied-state review required', recorded, has_column;
    END IF;
    FOR fk_name, fk_deltype, fk_shape, fk_comment IN
        SELECT c.conname, c.confdeltype,
               concat_ws(',', c.confrelid = organization_table,
                         (SELECT string_agg(r.attname, ' ' ORDER BY r.attnum)
                            FROM pg_attribute r
                           WHERE r.attrelid = c.confrelid
                             AND r.attnum = ANY (c.confkey)),
                         cardinality(c.conkey), c.confupdtype, c.confmatchtype,
                         c.condeferrable, c.condeferred, c.convalidated,
                         (SELECT count(*) FROM pg_trigger t
                           WHERE t.tgconstraint = c.oid AND t.tgenabled = 'D')),
               obj_description(c.oid, 'pg_constraint')
          FROM pg_constraint c
          JOIN pg_attribute a
            ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
         WHERE c.conrelid = client_table
           AND c.contype = 'f'
           AND a.attname = 'app_organization_id'
    LOOP
        fk_count := fk_count + 1;
    END LOOP;
    IF fk_count <> 1 THEN
        RAISE EXCEPTION
            'UPDATE-SAFETY-0108: expected one foreign key on %.app_organization_id, found %; applied-state review required', client_table, fk_count;
    END IF;
    IF fk_shape <> 't,id,1,a,s,t,t,t,0' THEN
        RAISE EXCEPTION
            'UPDATE-SAFETY-0108: foreign key % has an unexpected shape (%; expected t,id,1,a,s,t,t,t,0); applied-state review required', fk_name, fk_shape;
    END IF;
    IF fk_deltype = 'c' THEN
        RAISE NOTICE 'UPDATE-SAFETY-0108: % on % already cascades; nothing to do', fk_name, client_table;
        RETURN;
    END IF;
    IF fk_deltype <> 'a' THEN
        RAISE EXCEPTION
            'UPDATE-SAFETY-0108: foreign key % has ON DELETE action %, neither the first body (a) nor the current one (c); applied-state review required', fk_name, fk_deltype;
    END IF;
    EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', client_table, fk_name);
    EXECUTE format(
        'ALTER TABLE %s ADD CONSTRAINT %I '
        'FOREIGN KEY (app_organization_id) REFERENCES %s(id) '
        'ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED',
        client_table, fk_name, organization_table
    );
    IF fk_comment IS NOT NULL THEN
        EXECUTE format('COMMENT ON CONSTRAINT %I ON %s IS %L', fk_name, client_table, fk_comment);
    END IF;
    RAISE NOTICE 'UPDATE-SAFETY-0108: % on % now ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED', fk_name, client_table;
END
$$;
COMMIT;
