import uuid

import django.core.validators
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0189_merge_0188_rl_metering_and_0188_sdk_prompt_lineage"),
    ]

    operations = [
        migrations.CreateModel(
            name="SuiteSchedule",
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
                    "cadence",
                    models.CharField(
                        choices=[("daily", "Daily"), ("weekly", "Weekly")],
                        default="daily",
                        max_length=16,
                    ),
                ),
                (
                    "hour_utc",
                    models.PositiveSmallIntegerField(
                        default=0,
                        validators=[django.core.validators.MaxValueValidator(23)],
                    ),
                ),
                (
                    "weekday",
                    models.PositiveSmallIntegerField(
                        blank=True,
                        null=True,
                        validators=[django.core.validators.MaxValueValidator(6)],
                    ),
                ),
                (
                    "trials",
                    models.PositiveSmallIntegerField(
                        default=1,
                        validators=[
                            django.core.validators.MinValueValidator(1),
                            django.core.validators.MaxValueValidator(20),
                        ],
                    ),
                ),
                ("paused", models.BooleanField(default=False)),
                (
                    "regression_threshold_pts",
                    models.PositiveSmallIntegerField(
                        default=10,
                        validators=[
                            django.core.validators.MinValueValidator(1),
                            django.core.validators.MaxValueValidator(100),
                        ],
                    ),
                ),
                ("last_slot_at", models.DateTimeField(blank=True, null=True)),
                (
                    "created_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "environment",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="suite_schedules",
                        to="simulate.hostedharnessjob",
                    ),
                ),
                (
                    "environment_version",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="simulate.harnessenvironmentversion",
                    ),
                ),
                (
                    "named_suite",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="schedules",
                        to="simulate.harnessnamedsuite",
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
                "db_table": "simulate_suite_schedule",
            },
        ),
        migrations.CreateModel(
            name="SuiteScheduleRun",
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
                ("slot_at", models.DateTimeField()),
                ("test_execution_id", models.UUIDField(blank=True, null=True)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("running", "Running"),
                            ("completed", "Completed"),
                            ("failed", "Failed"),
                            ("cancelled", "Cancelled"),
                            ("skipped", "Skipped"),
                        ],
                        default="running",
                        max_length=16,
                    ),
                ),
                ("pass_rate", models.PositiveSmallIntegerField(blank=True, null=True)),
                (
                    "previous_pass_rate",
                    models.PositiveSmallIntegerField(blank=True, null=True),
                ),
                ("regression", models.BooleanField(default=False)),
                ("alerted_at", models.DateTimeField(blank=True, null=True)),
                (
                    "skip_reason",
                    models.CharField(blank=True, default="", max_length=500),
                ),
                ("skip_code", models.CharField(blank=True, default="", max_length=64)),
                ("finished_at", models.DateTimeField(blank=True, null=True)),
                (
                    "run",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="simulate.hostedharnessjob",
                    ),
                ),
                (
                    "schedule",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="runs",
                        to="simulate.suiteschedule",
                    ),
                ),
            ],
            options={
                "db_table": "simulate_suite_schedule_run",
            },
        ),
        migrations.AddIndex(
            model_name="suiteschedule",
            index=models.Index(
                fields=["environment", "-created_at"], name="idx_suite_schedule_env"
            ),
        ),
        migrations.AddIndex(
            model_name="suiteschedule",
            index=models.Index(
                fields=["paused", "deleted"], name="idx_suite_schedule_active"
            ),
        ),
        migrations.AddConstraint(
            model_name="suiteschedule",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("cadence", "daily"), ("weekday__isnull", False), _connector="OR"
                ),
                name="suite_schedule_weekly_has_weekday",
            ),
        ),
        migrations.AddIndex(
            model_name="suiteschedulerun",
            index=models.Index(
                fields=["schedule", "-slot_at"], name="idx_suite_schedule_run_slot"
            ),
        ),
        migrations.AddIndex(
            model_name="suiteschedulerun",
            index=models.Index(fields=["status"], name="idx_suite_schedule_run_status"),
        ),
        migrations.AddConstraint(
            model_name="suiteschedulerun",
            constraint=models.UniqueConstraint(
                fields=("schedule", "slot_at"), name="uniq_suite_schedule_run_slot"
            ),
        ),
    ]
