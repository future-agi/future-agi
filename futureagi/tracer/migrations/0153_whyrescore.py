"""Create the table of change explanation re-scores.

A new table only: no existing table is altered. It also joins the two
migrations numbered 0151 (change explanations and the eval version pin).
"""

import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("model_hub", "0111_userevalmetric_pinned_version"),
        ("tracer", "0151_customevalconfig_pinned_version"),
        ("tracer", "0152_changemarker"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="WhyRescore",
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
                ("unit", models.CharField(default="traces", max_length=16)),
                ("windows", models.JSONField(blank=True, default=dict)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("running", "Running"),
                            ("completed", "Completed"),
                            ("failed", "Failed"),
                        ],
                        default="pending",
                        max_length=16,
                    ),
                ),
                ("credits_estimate", models.FloatField(blank=True, null=True)),
                ("result", models.JSONField(blank=True, default=dict)),
                ("error", models.TextField(blank=True, default="")),
                (
                    "created_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="why_rescores",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "custom_eval_config",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="why_rescores",
                        to="tracer.customevalconfig",
                    ),
                ),
                (
                    "eval_task",
                    models.ForeignKey(
                        blank=True,
                        db_constraint=False,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="why_rescores",
                        to="tracer.evaltask",
                    ),
                ),
                (
                    "explanation",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="rescores",
                        to="tracer.whyexplanation",
                    ),
                ),
                (
                    "new_config",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="tracer.customevalconfig",
                    ),
                ),
                (
                    "new_version",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="why_rescores_to",
                        to="model_hub.evaltemplateversion",
                    ),
                ),
                (
                    "old_config",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="tracer.customevalconfig",
                    ),
                ),
                (
                    "old_version",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="why_rescores_from",
                        to="model_hub.evaltemplateversion",
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="why_rescores",
                        to="accounts.organization",
                    ),
                ),
                (
                    "workspace",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="why_rescores",
                        to="accounts.workspace",
                    ),
                ),
            ],
            options={
                "db_table": "tracer_why_rescore",
                "ordering": ["-created_at"],
                "indexes": [
                    models.Index(
                        fields=["explanation", "created_at"],
                        name="why_rescore_expl_created_idx",
                    )
                ],
            },
        ),
    ]
