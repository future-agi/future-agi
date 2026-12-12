"""Add OrganizationRetentionPolicy for variable trace/log/eval/simulation retention."""

import django.core.validators
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("usage", "0039_scoped_credit_micro_precision"),
    ]

    operations = [
        migrations.CreateModel(
            name="OrganizationRetentionPolicy",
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
                (
                    "data_type",
                    models.CharField(
                        choices=[
                            ("traces", "Traces & spans"),
                            ("gateway_logs", "Gateway logs"),
                            ("eval_results", "Eval results"),
                            ("simulation_recordings", "Simulation recordings"),
                        ],
                        db_index=True,
                        max_length=32,
                    ),
                ),
                (
                    "retention_days",
                    models.PositiveIntegerField(
                        help_text="Active retention window in days (1–3650).",
                        validators=[
                            django.core.validators.MinValueValidator(1),
                            django.core.validators.MaxValueValidator(3650),
                        ],
                    ),
                ),
                (
                    "gateway_log_storage_mode",
                    models.CharField(
                        choices=[
                            ("off", "Off (ZDR passthrough · $0)"),
                            ("raw_050", "Raw gateway logs ($0.50/GB)"),
                            ("observe_100", "Full Observe traces ($1.00/GB)"),
                        ],
                        default="raw_050",
                        help_text="Gateway log payload persistence mode (only applies to gateway_logs).",
                        max_length=24,
                    ),
                ),
                (
                    "pending_days",
                    models.PositiveIntegerField(
                        blank=True,
                        help_text="Scheduled shorter retention window pending 7-day deletion grace period.",
                        null=True,
                        validators=[
                            django.core.validators.MinValueValidator(1),
                            django.core.validators.MaxValueValidator(3650),
                        ],
                    ),
                ),
                (
                    "pending_effective_at",
                    models.DateTimeField(
                        blank=True,
                        help_text="UTC timestamp when a scheduled shortening takes effect.",
                        null=True,
                    ),
                ),
                (
                    "custom_enterprise_override",
                    models.BooleanField(
                        default=False,
                        help_text="True when retention_days uses a custom Enterprise contract window outside standard presets.",
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="retention_policies",
                        to="accounts.organization",
                    ),
                ),
                (
                    "set_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "db_table": "usage_organization_retention_policy",
                "indexes": [
                    models.Index(
                        fields=["organization", "data_type"],
                        name="idx_org_ret_policy_org_type",
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("deleted", False)),
                        fields=("organization", "data_type"),
                        name="uniq_active_org_retention_policy_per_data_type",
                    ),
                ],
            },
        ),
    ]
