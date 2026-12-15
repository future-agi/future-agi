import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0040_invited_by_and_user_organization_set_null"),
        ("prism", "0031_agentcc_api_key_live_partial_index"),
    ]

    operations = [
        migrations.CreateModel(
            name="AgentccRequestMetricBucket",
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
                ("bucket_start", models.DateTimeField()),
                (
                    "api_key_id",
                    models.CharField(blank=True, default="", max_length=255),
                ),
                ("model", models.CharField(blank=True, default="", max_length=255)),
                ("provider", models.CharField(blank=True, default="", max_length=255)),
                ("request_count", models.BigIntegerField(default=0)),
                ("error_count", models.BigIntegerField(default=0)),
                ("cache_hit_count", models.BigIntegerField(default=0)),
                ("input_tokens", models.BigIntegerField(default=0)),
                ("output_tokens", models.BigIntegerField(default=0)),
                ("total_tokens", models.BigIntegerField(default=0)),
                (
                    "cost",
                    models.DecimalField(decimal_places=6, default=0, max_digits=18),
                ),
                ("latency_ms_sum", models.BigIntegerField(default=0)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="agentcc_request_metric_buckets",
                        to="accounts.organization",
                    ),
                ),
                (
                    "workspace",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="agentcc_request_metric_buckets",
                        to="accounts.workspace",
                    ),
                ),
            ],
            options={
                "db_table": "agentcc_request_metric_bucket",
                "indexes": [
                    models.Index(
                        fields=["organization", "bucket_start"],
                        name="agentcc_metric_bucket_org_ts",
                    )
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=(
                            "organization",
                            "bucket_start",
                            "api_key_id",
                            "model",
                            "provider",
                        ),
                        name="agentcc_metric_bucket_uniq",
                    )
                ],
            },
        ),
    ]
