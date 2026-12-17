"""The Future AGI -> Omega EE host-events outbox, its capture triggers, and EE's purge receipts.

Membership and user changes (accounts.host_events.capture_sql) and workspace and organization
deletions (accounts.lifecycle.capture_sql) are captured by Postgres triggers in the writer's
transaction; the relay (accounts.host_events.relay) delivers them and records EE's receipts.
"""

import uuid

from django.db import migrations, models

from tfc.migration_database import executor_alias_scope

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:accounts_host_event_outbox",
        "postgres:accounts_omega_purge_receipt",
        "postgres:accounts_organization_membership",
        "postgres:accounts_workspacemembership",
        "postgres:accounts_user",
        "postgres:accounts_workspace",
        "postgres:accounts_organization",
    ],
    "mitigation": (
        "Creates accounts_host_event_outbox (two indexes) and accounts_omega_purge_receipt, "
        "both new and empty, and installs nine AFTER ... FOR EACH ROW triggers on Postgres "
        "only. No existing row is read or rewritten. Each DROP TRIGGER IF EXISTS / CREATE "
        "TRIGGER pair runs in its own savepoint with a 500ms lock timeout and is retried "
        "twice on a lock timeout or deadlock, so writers never queue behind it for long. "
        "Re-runnable; reverse drops the triggers, the functions and both tables. After it, "
        "an access change to a membership or user, and a workspace or organization "
        "deletion, also inserts one outbox row in the same transaction; the rehearsal "
        "must measure membership and account write latency with the triggers on."
    ),
    "reviewer": "",
    "review": "",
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
    dependencies = [
        ("accounts", "0047_auth_scope_revision"),
    ]

    operations = [
        migrations.CreateModel(
            name="HostEventOutbox",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                (
                    "event_id",
                    models.UUIDField(default=uuid.uuid4, editable=False, unique=True),
                ),
                ("source", models.CharField(max_length=32)),
                ("operation", models.CharField(max_length=8)),
                ("user_id", models.UUIDField()),
                ("organization_id", models.UUIDField(blank=True, null=True)),
                ("workspace_id", models.UUIDField(blank=True, null=True)),
                ("old_state", models.JSONField(default=dict)),
                ("new_state", models.JSONField(blank=True, null=True)),
                ("captured_at", models.DateTimeField()),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("delivered", "Delivered"),
                            ("skipped", "Skipped"),
                        ],
                        default="pending",
                        max_length=16,
                    ),
                ),
                ("event", models.JSONField(blank=True, null=True)),
                ("attempts", models.PositiveIntegerField(default=0)),
                ("next_attempt_at", models.DateTimeField()),
                ("lease_until", models.DateTimeField(blank=True, null=True)),
                ("delivered_at", models.DateTimeField(blank=True, null=True)),
                ("sent_at", models.DateTimeField(blank=True, null=True)),
                ("ee_received_at_ms", models.BigIntegerField(blank=True, null=True)),
                ("last_error", models.CharField(blank=True, default="", max_length=64)),
            ],
            options={
                "db_table": "accounts_host_event_outbox",
                "indexes": [
                    models.Index(
                        fields=["status", "next_attempt_at"], name="host_event_due"
                    ),
                    models.Index(
                        fields=["status", "captured_at"], name="host_event_age"
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="OmegaPurgeReceipt",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("event_id", models.UUIDField(unique=True)),
                ("kind", models.CharField(max_length=32)),
                ("organization_id", models.UUIDField(db_index=True)),
                ("workspace_id", models.UUIDField(blank=True, null=True)),
                (
                    "outcome",
                    models.CharField(
                        choices=[("purged", "Purged"), ("ignored", "Ignored")],
                        max_length=16,
                    ),
                ),
                ("requested_at", models.DateTimeField()),
                ("completed_at", models.DateTimeField(blank=True, null=True)),
                ("receipt", models.JSONField(default=dict)),
                ("recorded_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "db_table": "accounts_omega_purge_receipt",
            },
        ),
        migrations.RunPython(install_capture, uninstall_capture),
    ]
