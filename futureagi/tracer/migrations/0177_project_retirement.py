# The deleted projects whose stored data is still being marked deleted
# (``tracer.services.project_retirement``). One new, empty table with no
# foreign key; no existing row or column changes, and reversing it drops the
# table.
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0176_topic_reading_verdicts"),
    ]

    operations = [
        migrations.CreateModel(
            name="ProjectRetirement",
            fields=[
                ("project_id", models.UUIDField(primary_key=True, serialize=False)),
                ("organization_id", models.UUIDField()),
                ("cutoff", models.DateTimeField()),
                ("needs_clickhouse", models.BooleanField(default=True)),
                ("progress", models.JSONField(blank=True, default=dict)),
                ("unresolved", models.JSONField(blank=True, default=list)),
                ("attempts", models.PositiveIntegerField(default=0)),
                ("due_at", models.DateTimeField()),
                ("finished_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "db_table": "tracer_project_retirement",
                "indexes": [
                    models.Index(
                        condition=models.Q(("finished_at__isnull", True)),
                        fields=["due_at"],
                        name="project_retirement_due_idx",
                    ),
                ],
            },
        ),
    ]
