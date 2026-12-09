import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("model_hub", "0175_review_result_pair_run")]

    operations = [
        migrations.CreateModel(
            name="ExperimentSchedule",
            fields=[
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("deleted", models.BooleanField(db_index=True, default=False)),
                ("deleted_at", models.DateTimeField(blank=True, null=True)),
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                (
                    "frequency",
                    models.CharField(
                        choices=[("daily", "Daily"), ("weekly", "Weekly")],
                        max_length=10,
                    ),
                ),
                ("time", models.TimeField(default="09:00")),
                ("weekday", models.PositiveSmallIntegerField(default=0)),
                ("timezone", models.CharField(default="UTC", max_length=64)),
                ("threshold", models.PositiveIntegerField(default=0)),
                (
                    "notification_emails",
                    models.JSONField(blank=True, default=list),
                ),
                ("webhook_url", models.TextField(blank=True, null=True)),
                ("last_slot_at", models.DateTimeField(blank=True, null=True)),
                ("last_run_at", models.DateTimeField(blank=True, null=True)),
                ("last_run_id", models.UUIDField(blank=True, null=True)),
                ("alerted_run_id", models.UUIDField(blank=True, null=True)),
                (
                    "experiment",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="schedule",
                        to="model_hub.experimentstable",
                    ),
                ),
            ],
            options={
                "db_table": "model_hub_experiment_schedule",
                "ordering": ("-created_at",),
                "abstract": False,
            },
        ),
    ]
