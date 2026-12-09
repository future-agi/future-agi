"""Media offloaded from span input/output at ingest."""

import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0150_monitor_anomaly_detection_and_daily_cost"),
        ("accounts", "0044_service_grant_run_authorization"),
    ]

    operations = [
        migrations.CreateModel(
            name="ObserveMedia",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("deleted", models.BooleanField(db_index=True, default=False)),
                ("deleted_at", models.DateTimeField(blank=True, null=True)),
                ("sha256", models.CharField(max_length=64)),
                ("mime_type", models.CharField(max_length=127)),
                ("size_bytes", models.BigIntegerField()),
                ("storage_key", models.CharField(max_length=512)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="observe_media",
                        to="accounts.organization",
                    ),
                ),
                (
                    "project",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="observe_media",
                        to="tracer.project",
                    ),
                ),
                (
                    "workspace",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="observe_media",
                        to="accounts.workspace",
                    ),
                ),
            ],
            options={
                "db_table": "tracer_observe_media",
                "ordering": ["created_at"],
            },
        ),
        migrations.AddConstraint(
            model_name="observemedia",
            constraint=models.UniqueConstraint(
                condition=models.Q(("deleted", False)),
                fields=("project", "sha256", "mime_type"),
                name="observe_media_project_sha_uniq",
            ),
        ),
    ]
