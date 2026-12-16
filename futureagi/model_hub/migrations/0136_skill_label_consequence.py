"""Create the skill label consequence table. New table only; no existing rows change."""

import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0030_queue_existing_demo_trace_publications"),
        ("model_hub", "0134_provider_key_auth_email_claim"),
    ]

    operations = [
        migrations.CreateModel(
            name="HubSkillLabelConsequence",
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
                (
                    "outcome",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("regressed", "Regressed"),
                            ("held", "Held"),
                            ("insufficient_evidence", "Insufficient Evidence"),
                        ],
                        max_length=24,
                        null=True,
                    ),
                ),
                ("verdict", models.CharField(blank=True, max_length=24)),
                ("window_hours", models.PositiveSmallIntegerField()),
                ("window_complete", models.BooleanField(default=False)),
                ("trigger", models.JSONField(blank=True, null=True)),
                ("evidence", models.JSONField(default=dict)),
                ("scan", models.JSONField(blank=True, default=dict)),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("next_attempt_at", models.DateTimeField(blank=True, null=True)),
                ("last_error_code", models.CharField(blank=True, max_length=64)),
                ("abandoned_at", models.DateTimeField(blank=True, null=True)),
                ("evaluated_at", models.DateTimeField(blank=True, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "label_event",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="consequence",
                        to="model_hub.hubskilllabelevent",
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="hub_skill_label_consequences",
                        to="accounts.organization",
                    ),
                ),
                (
                    "workspace",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="hub_skill_label_consequences",
                        to="accounts.workspace",
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["outcome", "next_attempt_at"],
                        name="hub_skill_consequence_due_idx",
                    )
                ],
            },
        ),
    ]
