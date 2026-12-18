"""Capture triggers for the Omega host-events outbox (0048).

Membership and user access changes (accounts.host_events.capture_sql) and workspace and
organization deletions (accounts.lifecycle.capture_sql) are written to the outbox by Postgres
triggers in the writer's transaction; the relay (accounts.host_events.relay) delivers them.
Not atomic, like 0047: each table's trigger is installed in its own short transaction.
"""

from django.db import migrations

from tfc.migration_database import executor_alias_scope

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:accounts_host_event_outbox",
        "postgres:accounts_organization_membership",
        "postgres:accounts_workspacemembership",
        "postgres:accounts_user",
        "postgres:accounts_workspace",
        "postgres:accounts_organization",
    ],
    "mitigation": (
        "Installs nine AFTER ... FOR EACH ROW triggers on Postgres only; no existing row is "
        "read or rewritten. The migration is not atomic: each DROP TRIGGER IF EXISTS / CREATE "
        "TRIGGER pair runs in its own transaction with a 500ms lock timeout, retried twice "
        "on a lock timeout or deadlock. A first install takes SHARE ROW EXCLUSIVE; a re-run "
        "or the reverse drops an existing trigger under ACCESS EXCLUSIVE. Either lock is held "
        "only for its own statement pair, and no reader or writer waits longer than the "
        "timeout. Every statement is idempotent, so a failed run is re-run. Reverse drops the "
        "triggers and the functions. After it, an access change to "
        "a membership or user, and a workspace or organization deletion, also inserts one "
        "outbox row in the same transaction; the rehearsal must measure membership and "
        "account write latency with the triggers on."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/12614#discussion_r4968801552",
    "large_volume_rehearsal": True,
}


def install_capture(apps, schema_editor):
    with executor_alias_scope(schema_editor):
        from accounts.host_events.capture_sql import install
        from accounts.lifecycle.capture_sql import install as install_lifecycle

        install(schema_editor)
        install_lifecycle(schema_editor)


def uninstall_capture(apps, schema_editor):
    with executor_alias_scope(schema_editor):
        from accounts.host_events.capture_sql import uninstall
        from accounts.lifecycle.capture_sql import uninstall as uninstall_lifecycle

        uninstall_lifecycle(schema_editor)
        uninstall(schema_editor)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("accounts", "0048_omega_host_events_outbox_and_purge_receipts"),
    ]

    operations = [
        migrations.RunPython(install_capture, uninstall_capture),
    ]
