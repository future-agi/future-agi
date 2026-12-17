"""The Future AGI -> Omega EE host-events outbox and EE's purge receipts.

Both tables are new and empty. 0049 installs the triggers that fill the outbox.
"""

import uuid

from django.db import migrations, models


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
    ]
