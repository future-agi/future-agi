"""The database owns each API key's sync_version.

First every existing row is marked confirmed at its version, so the deploy
sends the gateway nothing it already has. Then a BEFORE INSERT OR UPDATE
trigger keeps the versions for every writer, the ORM, the admin, raw SQL and
an older release of this code alike:

- A change to a column the gateway loads, or to whether it serves the key at
  all, raises sync_version in the same statement. So does an explicit raise
  (``F("sync_version") + 1``) with no other change. Any other UPDATE keeps it.
- A raise, and every INSERT, takes a transaction-scoped advisory lock on the
  row's gateway_key_id and then sets the version above every version any row
  with that gateway_key_id has, soft-deleted and revoked rows included. Two
  writers of one gateway_key_id therefore never take the same version: the
  second waits for the first to commit or roll back, then reads what it left
  (each statement of a VOLATILE function reads afresh under READ COMMITTED).
  The partial unique constraint on live rows still admits only one live row
  per gateway_key_id.
- sync_version never goes down. gateway_notified_version never goes down,
  never passes sync_version, and never rises in a statement that raises
  sync_version: a change is confirmed only by a later write of the
  confirmation alone.
"""

from django.db import migrations

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": ["postgres:agentcc_api_key"],
    "mitigation": (
        "One UPDATE backfill of gateway_notified_version on a small table, "
        "then CREATE FUNCTION and CREATE TRIGGER under a short lock. The "
        "reverse drops the trigger and the function."
    ),
    "large_volume_rehearsal": True,
    "reviewer": "arjunfagi",
    "review": "https://github.com/future-agi/future-agi/pull/7856#discussion_r4905639553",
}

# The first key of the two-int advisory lock a version raise takes; the
# second is hashtext(gateway_key_id). "AGWK" in ASCII.
VERSION_LOCK_CLASS = 0x4147574B

BACKFILL_NOTIFIED_SQL = (
    "UPDATE agentcc_api_key SET gateway_notified_version = sync_version "
    "WHERE gateway_notified_version < sync_version"
)

CREATE_FUNCTION_SQL = f"""
CREATE OR REPLACE FUNCTION agentcc_api_key_version_guard() RETURNS trigger
LANGUAGE plpgsql VOLATILE AS $fn$
DECLARE
    highest bigint;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF NEW.sync_version <= OLD.sync_version
           AND (NEW.gateway_key_id, NEW.key_hash, NEW.key_prefix, NEW.name,
                NEW.owner, NEW.status, NEW.allowed_models,
                NEW.allowed_providers, NEW.metadata, NEW.expires_at,
                NEW.organization_id, NEW.deleted)
               IS NOT DISTINCT FROM
               (OLD.gateway_key_id, OLD.key_hash, OLD.key_prefix, OLD.name,
                OLD.owner, OLD.status, OLD.allowed_models,
                OLD.allowed_providers, OLD.metadata, OLD.expires_at,
                OLD.organization_id, OLD.deleted)
        THEN
            -- Nothing the gateway loads changed, and no raise was asked for:
            -- the version stays, and the confirmed version may only rise,
            -- up to it.
            NEW.sync_version := OLD.sync_version;
            NEW.gateway_notified_version := LEAST(
                GREATEST(NEW.gateway_notified_version,
                         OLD.gateway_notified_version),
                NEW.sync_version);
            RETURN NEW;
        END IF;
    END IF;

    -- An INSERT, a change the gateway loads, or an explicit raise. One
    -- writer per gateway_key_id at a time from here to the end of its
    -- transaction, so max() reads every version the others committed.
    PERFORM pg_advisory_xact_lock({VERSION_LOCK_CLASS},
                                  hashtext(NEW.gateway_key_id));
    SELECT max(sync_version) INTO highest
      FROM agentcc_api_key
     WHERE gateway_key_id = NEW.gateway_key_id;

    IF TG_OP = 'INSERT' THEN
        NEW.sync_version := GREATEST(NEW.sync_version,
                                     COALESCE(highest, 0) + 1);
        NEW.gateway_notified_version := LEAST(NEW.gateway_notified_version,
                                              NEW.sync_version);
    ELSE
        NEW.sync_version := GREATEST(NEW.sync_version,
                                     OLD.sync_version + 1,
                                     COALESCE(highest, 0) + 1);
        NEW.gateway_notified_version := OLD.gateway_notified_version;
    END IF;
    RETURN NEW;
END
$fn$;
"""

CREATE_TRIGGER_SQL = """
CREATE TRIGGER agentcc_api_key_version_guard
    BEFORE INSERT OR UPDATE ON agentcc_api_key
    FOR EACH ROW EXECUTE FUNCTION agentcc_api_key_version_guard();
"""

DROP_TRIGGER_SQL = (
    "DROP TRIGGER IF EXISTS agentcc_api_key_version_guard ON agentcc_api_key"
)

DROP_FUNCTION_SQL = "DROP FUNCTION IF EXISTS agentcc_api_key_version_guard()"


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("prism", "0032_agentccapikey_gateway_versions"),
    ]

    operations = [
        migrations.RunSQL(BACKFILL_NOTIFIED_SQL, migrations.RunSQL.noop),
        migrations.RunSQL(
            [CREATE_FUNCTION_SQL, CREATE_TRIGGER_SQL],
            [DROP_TRIGGER_SQL, DROP_FUNCTION_SQL],
        ),
    ]
