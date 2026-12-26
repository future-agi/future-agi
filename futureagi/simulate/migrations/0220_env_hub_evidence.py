import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0219_env_hub_registry"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="EnvHubEvalCard",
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
                ("model_label", models.CharField(max_length=255)),
                ("mean", models.FloatField(blank=True, null=True)),
                ("ci95_low", models.FloatField(blank=True, null=True)),
                ("ci95_high", models.FloatField(blank=True, null=True)),
                ("delta", models.FloatField(blank=True, null=True)),
                ("delta_low", models.FloatField(blank=True, null=True)),
                ("delta_high", models.FloatField(blank=True, null=True)),
                ("graded", models.PositiveIntegerField(default=0)),
                ("planned", models.PositiveIntegerField(default=0)),
                ("document", models.JSONField(blank=True, default=dict)),
                ("published_at", models.DateTimeField(blank=True, null=True)),
                ("withdrawn_at", models.DateTimeField(blank=True, null=True)),
                (
                    "baseline",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="comparisons",
                        to="simulate.envhubevalcard",
                    ),
                ),
                (
                    "evaluation",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="simulate.rlevaluation",
                    ),
                ),
                (
                    "published_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "version",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="eval_cards",
                        to="simulate.envhubversion",
                    ),
                ),
            ],
            options={
                "db_table": "simulate_env_hub_eval_card",
            },
        ),
        migrations.CreateModel(
            name="EnvHubReplay",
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
                ("task_id", models.CharField(max_length=255)),
                (
                    "outcome",
                    models.CharField(
                        choices=[
                            ("complete", "Complete"),
                            ("step_limit", "Step limit"),
                            ("grading_error", "Grading error"),
                            ("cancelled", "Cancelled"),
                        ],
                        max_length=32,
                    ),
                ),
                ("reward", models.FloatField(blank=True, null=True)),
                ("document", models.JSONField(blank=True, default=dict)),
                (
                    "media_key",
                    models.CharField(blank=True, default="", max_length=1024),
                ),
                ("published_at", models.DateTimeField(blank=True, null=True)),
                ("withdrawn_at", models.DateTimeField(blank=True, null=True)),
                (
                    "published_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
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
                (
                    "version",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="replays",
                        to="simulate.envhubversion",
                    ),
                ),
            ],
            options={
                "db_table": "simulate_env_hub_replay",
            },
        ),
        migrations.AddIndex(
            model_name="envhubevalcard",
            index=models.Index(
                fields=["version", "-published_at"],
                name="idx_envhub_evalcard_ver_pub",
            ),
        ),
        migrations.AddIndex(
            model_name="envhubreplay",
            index=models.Index(
                fields=["version", "-published_at"],
                name="idx_envhub_replay_ver_pub",
            ),
        ),
        migrations.AddIndex(
            model_name="envhubreplay",
            index=models.Index(
                fields=["version", "task_id"],
                name="idx_envhub_replay_ver_task",
            ),
        ),
    ]
