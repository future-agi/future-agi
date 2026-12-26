import uuid

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0171_evaltask_failure_reason"),
    ]

    operations = [
        migrations.CreateModel(
            name="RetentionPendingTrace",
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
                ("project_id", models.UUIDField()),
                ("trace_id", models.UUIDField()),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "db_table": "tracer_retention_pending_trace",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("project_id", "trace_id"),
                        name="uniq_retention_pending_project_trace",
                    )
                ],
            },
        ),
    ]
