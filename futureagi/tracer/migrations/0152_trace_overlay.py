"""Project-scoped trace bookmark overlay (mirrors trace_session_overlay)."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0151_observe_media"),
    ]

    operations = [
        migrations.CreateModel(
            name="TraceOverlay",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("deleted", models.BooleanField(db_index=True, default=False)),
                ("deleted_at", models.DateTimeField(blank=True, null=True)),
                ("trace_id", models.UUIDField(db_index=True)),
                ("project_id", models.UUIDField(db_index=True)),
                ("bookmarked", models.BooleanField(default=False)),
            ],
            options={
                "db_table": "trace_overlay",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("project_id", "trace_id"), name="uniq_trace_overlay"
                    )
                ],
                "indexes": [
                    models.Index(
                        fields=["project_id", "bookmarked"],
                        name="trace_overlay_bookmarked",
                    )
                ],
            },
        ),
    ]
