import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0028_merge_authtoken_scope_and_simulation_agent_key"),
        ("simulate", "0139_release_backed_versions"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="HarnessImageWorldInspection",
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
                ("name", models.CharField(max_length=128)),
                ("image_ref", models.CharField(max_length=1024)),
                (
                    "runtime",
                    models.CharField(
                        choices=[
                            ("postgres_rest", "Postgres + REST"),
                            ("mysql_rest", "MySQL + REST"),
                            ("sqlite_mcp", "SQLite + MCP"),
                        ],
                        max_length=32,
                    ),
                ),
                ("probe_source", models.CharField(default="", max_length=32)),
                ("resolved_image_digest", models.CharField(default="", max_length=128)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("inspected", "Inspected"),
                            ("proved", "Proved"),
                            ("published", "Published"),
                            ("failed", "Failed"),
                        ],
                        default="inspected",
                        max_length=24,
                    ),
                ),
                ("tables", models.JSONField(default=list)),
                ("tools", models.JSONField(default=list)),
                ("personal_data", models.JSONField(default=list)),
                ("relationships", models.JSONField(default=list)),
                ("stages", models.JSONField(default=list)),
                ("not_read", models.JSONField(default=list)),
                ("reviews", models.JSONField(default=dict)),
                ("checks", models.JSONField(default=dict)),
                ("check_details", models.JSONField(default=dict)),
                ("error", models.TextField(blank=True, null=True)),
                ("failure_code", models.CharField(blank=True, default="", max_length=64)),
                ("failed_stage", models.CharField(blank=True, default="", max_length=64)),
                ("inspected_at", models.DateTimeField(blank=True, null=True)),
                ("schema_sql", models.TextField(blank=True, default="")),
                (
                    "release_digest",
                    models.CharField(blank=True, max_length=71, null=True),
                ),
                (
                    "suite_digest",
                    models.CharField(blank=True, max_length=71, null=True),
                ),
                ("scenario_count", models.PositiveIntegerField(default=0)),
                (
                    "created_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="harness_image_world_inspections",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="harness_image_world_inspections",
                        to="accounts.organization",
                    ),
                ),
                (
                    "release",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="image_world_inspections",
                        to="simulate.harnessenvironmentrelease",
                    ),
                ),
                (
                    "workspace",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="harness_image_world_inspections",
                        to="accounts.workspace",
                    ),
                ),
            ],
            options={
                "db_table": "simulate_harness_image_world_inspection",
                "ordering": ("-created_at",),
            },
        ),
        migrations.AddIndex(
            model_name="harnessimageworldinspection",
            index=models.Index(
                fields=["organization", "workspace", "-created_at"],
                name="sim_img_world_org_ws_idx",
            ),
        ),
    ]
