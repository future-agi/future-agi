import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    """Two new, empty tables for blind test evaluations, and a nullable link from an RL session
    to the evaluation that opened it. No existing row is read or written: every existing session
    keeps a null link, which is what it means today."""

    dependencies = [
        ("accounts", "0036_merge_platform_emit_and_invite_accepted_by"),
        ("simulate", "0158_harness_catalogue_entries_and_interest"),
    ]

    operations = [
        migrations.CreateModel(
            name="RlEvaluation",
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
                    "mode",
                    models.CharField(
                        choices=[
                            ("policy_only", "Policy only"),
                            ("hosted_agent", "Hosted agent"),
                        ],
                        max_length=16,
                    ),
                ),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("running", "Running"),
                            ("completed", "Completed"),
                            ("failed", "Failed"),
                            ("canceled", "Canceled"),
                        ],
                        default="pending",
                        max_length=16,
                    ),
                ),
                ("checkpoint_id", models.CharField(max_length=128)),
                ("env_name", models.CharField(max_length=255)),
                ("target_key", models.CharField(max_length=80)),
                ("policy_base_url", models.CharField(max_length=2048)),
                (
                    "policy_model",
                    models.CharField(blank=True, default="", max_length=200),
                ),
                (
                    "policy_secret",
                    models.CharField(blank=True, default="", max_length=255),
                ),
                ("agent_prompt", models.TextField(blank=True, default="")),
                ("trials", models.PositiveSmallIntegerField()),
                ("test_tasks", models.PositiveIntegerField()),
                (
                    "idempotency_key",
                    models.CharField(blank=True, default="", max_length=255),
                ),
                ("request_digest", models.CharField(max_length=64)),
                ("total", models.PositiveIntegerField(default=0)),
                ("graded", models.PositiveIntegerField(default=0)),
                ("passed", models.PositiveIntegerField(default=0)),
                ("failed", models.PositiveIntegerField(default=0)),
                ("ungraded_by", models.JSONField(blank=True, default=dict)),
                (
                    "stop_reason",
                    models.CharField(blank=True, default="", max_length=32),
                ),
                ("release", models.JSONField(blank=True, default=dict)),
                ("started_at", models.DateTimeField(blank=True, null=True)),
                ("deadline_at", models.DateTimeField(blank=True, null=True)),
                ("ended_at", models.DateTimeField(blank=True, null=True)),
                (
                    "api_key",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="accounts.orgapikey",
                    ),
                ),
                (
                    "environment_release",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="simulate.harnessenvironmentrelease",
                    ),
                ),
                (
                    "locked_version",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="simulate.harnesslockedversion",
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
                    "suite_release",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="simulate.harnesssuiterelease",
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
                "db_table": "simulate_rl_evaluation",
                "indexes": [
                    models.Index(
                        fields=["organization", "target_key", "checkpoint_id"],
                        name="idx_rleval_dedupe",
                    ),
                    models.Index(fields=["state"], name="idx_rleval_state"),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("idempotency_key", ""), _negated=True),
                        fields=("organization", "idempotency_key"),
                        name="uq_rleval_idempotency",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="RlEvaluationTrial",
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
                ("task", models.CharField(max_length=255)),
                ("trial_index", models.PositiveSmallIntegerField()),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("running", "Running"),
                            ("graded", "Graded"),
                            ("ungraded", "Ungraded"),
                        ],
                        default="pending",
                        max_length=16,
                    ),
                ),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("busy_waits", models.PositiveSmallIntegerField(default=0)),
                ("not_before", models.DateTimeField(blank=True, null=True)),
                ("claimed_at", models.DateTimeField(blank=True, null=True)),
                ("reward", models.FloatField(blank=True, null=True)),
                (
                    "ungraded_code",
                    models.CharField(blank=True, default="", max_length=32),
                ),
                ("checkpoint_asked_at", models.DateTimeField(blank=True, null=True)),
                (
                    "evaluation",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="trial_rows",
                        to="simulate.rlevaluation",
                    ),
                ),
                (
                    "session",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="simulate.rlsession",
                    ),
                ),
            ],
            options={
                "db_table": "simulate_rl_evaluation_trial",
                "indexes": [
                    models.Index(
                        fields=["evaluation", "state"], name="idx_rleval_trial_state"
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("evaluation", "task", "trial_index"),
                        name="uq_rleval_trial",
                    ),
                ],
            },
        ),
        migrations.AddField(
            model_name="rlsession",
            name="test_evaluation",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="test_sessions",
                to="simulate.rlevaluation",
            ),
        ),
    ]
