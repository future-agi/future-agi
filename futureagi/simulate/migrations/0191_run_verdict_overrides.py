import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0190_suite_schedules"),
    ]

    operations = [
        migrations.CreateModel(
            name="RunVerdictOverride",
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
                ("grader_key", models.CharField(max_length=255)),
                (
                    "verdict",
                    models.CharField(
                        choices=[
                            ("pass", "Pass"),
                            ("fail", "Fail"),
                            ("na", "Not applicable"),
                        ],
                        max_length=8,
                    ),
                ),
                ("note", models.TextField(blank=True, default="")),
                (
                    "call_execution",
                    models.ForeignKey(
                        db_constraint=False,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="verdict_overrides",
                        to="simulate.callexecution",
                    ),
                ),
                (
                    "eval_config",
                    models.ForeignKey(
                        blank=True,
                        help_text="The evaluation config behind grader_key, when it is one",
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="simulate.simulateevalconfig",
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="accounts.organization",
                    ),
                ),
                (
                    "reviewer",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "test_execution",
                    models.ForeignKey(
                        db_constraint=False,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="verdict_overrides",
                        to="simulate.testexecution",
                    ),
                ),
                (
                    "workspace",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="accounts.workspace",
                    ),
                ),
            ],
            options={
                "db_table": "simulate_run_verdict_override",
                "indexes": [
                    models.Index(
                        fields=["test_execution", "grader_key"],
                        name="idx_run_override_run_grader",
                    )
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("call_execution", "grader_key", "reviewer"),
                        name="uniq_run_verdict_override",
                    )
                ],
            },
        ),
    ]
