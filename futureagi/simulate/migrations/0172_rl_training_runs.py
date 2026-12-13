import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.models import Q


class Migration(migrations.Migration):
    """Additive training-run grouping and attempt label fields for RL sessions and evaluations."""

    dependencies = [
        ("accounts", "0036_merge_platform_emit_and_invite_accepted_by"),
        ("simulate", "0171_callexecution_surface_measurement_status"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="RlTrainingRun",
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
                ("target_key", models.CharField(max_length=80)),
                ("name", models.CharField(max_length=128)),
                (
                    "trains",
                    models.CharField(
                        choices=[("model", "Model"), ("agent", "Agent")],
                        max_length=16,
                    ),
                ),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("running", "Running"),
                            ("finished", "Finished"),
                            ("cancelled", "Cancelled"),
                        ],
                        default="running",
                        max_length=16,
                    ),
                ),
                ("last_round", models.IntegerField(blank=True, null=True)),
                (
                    "last_checkpoint",
                    models.CharField(blank=True, default="", max_length=128),
                ),
                ("finished_at", models.DateTimeField(blank=True, null=True)),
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
                    "environment",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="simulate.hostedharnessjob",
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
                "db_table": "simulate_rl_training_run",
            },
        ),
        migrations.AddField(
            model_name="rlevaluation",
            name="auto_started",
            field=models.BooleanField(db_default=False, default=False),
        ),
        migrations.AddField(
            model_name="rlevaluation",
            name="started_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="rlevaluation",
            name="source_run",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="source_evaluations",
                to="simulate.hostedharnessjob",
            ),
        ),
        migrations.AddField(
            model_name="rlevaluation",
            name="training_run",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="evaluations",
                to="simulate.rltrainingrun",
            ),
        ),
        migrations.AddField(
            model_name="rlsession",
            name="checkpoint",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=128
            ),
        ),
        migrations.AddField(
            model_name="rlsession",
            name="round",
            field=models.IntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="rlsession",
            name="training_run",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="sessions",
                to="simulate.rltrainingrun",
            ),
        ),
        migrations.AddConstraint(
            model_name="rltrainingrun",
            constraint=models.UniqueConstraint(
                condition=Q(deleted=False, workspace__isnull=False),
                fields=("organization", "workspace", "target_key", "name"),
                name="uq_rl_training_run_name_ws",
            ),
        ),
        migrations.AddConstraint(
            model_name="rltrainingrun",
            constraint=models.UniqueConstraint(
                condition=Q(deleted=False, workspace__isnull=True),
                fields=("organization", "target_key", "name"),
                name="uq_rl_training_run_name_org",
            ),
        ),
    ]
