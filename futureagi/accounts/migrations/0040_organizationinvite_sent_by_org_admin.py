from django.db import migrations, models

# The column only: a nullable boolean with no default is a catalog change, no
# table rewrite and no scan, so its ACCESS EXCLUSIVE lock is held only for
# that change. The backfill is 0041_backfill_organizationinvite_sent_by_org_admin,
# outside this lock. Every sign-in reads accounts_organization_invite, and
# while the ALTER waits for its lock behind a running transaction, new reads
# queue behind it; a short lock_timeout bounds that wait (5 seconds, the
# value 0026_authtoken_scope uses). SET LOCAL ends with this migration's
# transaction, so it needs the migration to stay atomic.
LOCK_TIMEOUT = "SET LOCAL lock_timeout = '5s'"

# large_volume_rehearsal is True: the gate takes no other value. The
# rehearsal records how long the ALTER waits for and holds its lock.
UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:accounts_organization_invite",
    ],
    "mitigation": (
        "Adds a nullable boolean with no default to accounts_organization_invite "
        "and writes no rows: a catalog-only change, no table rewrite and no scan. "
        "The migration is atomic and its only other statement is the SET LOCAL "
        "lock_timeout before the ALTER, so the ALTER TABLE's ACCESS EXCLUSIVE "
        "lock on "
        "accounts_organization_invite is held from the ALTER until the "
        "migration's transaction commits right after it. That lock blocks every "
        "read and write of the table, each sign-in included "
        "(accept_pending_invites reads it). The data_migration class is the "
        "RunSQL that first runs SET LOCAL lock_timeout = '5s' in the same "
        "transaction (the 5 second value of 0026_authtoken_scope), so the ALTER "
        "waits at most 5 seconds for the lock; while it waits, new reads and "
        "writes of the table, sign-ins included, queue behind it. On a timeout "
        "the migration fails, its transaction rolls back with nothing changed, "
        "and it can be run again. The backfill is the separate migration 0041, "
        "outside this lock. Reverse: removing the field drops the column under "
        "the same ACCESS EXCLUSIVE lock, set first to the same 5 second bound."
    ),
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0038_orgapikey_rl_trainer"),
    ]

    operations = [
        # Forward, the bound is set before the AddField; reverse runs the
        # operations in the opposite order, so the second RunSQL sets it
        # before the column is dropped.
        migrations.RunSQL(LOCK_TIMEOUT, migrations.RunSQL.noop),
        migrations.AddField(
            model_name="organizationinvite",
            name="sent_by_org_admin",
            field=models.BooleanField(default=None, null=True),
        ),
        migrations.RunSQL(migrations.RunSQL.noop, LOCK_TIMEOUT),
    ]
