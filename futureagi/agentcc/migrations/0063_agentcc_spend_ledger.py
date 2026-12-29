"""Create the agentcc_spend_ledger table for durable daily gateway spend rollups.

``agentcc_spend_ledger`` is a new, empty table that stores daily rolled-up
gateway spend totals written atomically when request-log retention deletes
expired ``agentcc_request_log`` rows. No existing tables or rows are modified.

Reversible: the reverse drops ``agentcc_spend_ledger``.
"""

import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0052_service_grants_and_orgapikey_scope"),
        ("prism", "0062_request_log_default_order"),
    ]

    operations = [
        migrations.CreateModel(
            name="AgentccSpendLedger",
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
                ("spend_date", models.DateField()),
                (
                    "api_key_id",
                    models.CharField(
                        blank=True, db_default="", default="", max_length=255
                    ),
                ),
                (
                    "key_name",
                    models.CharField(
                        blank=True, db_default="", default="", max_length=255
                    ),
                ),
                (
                    "user_id",
                    models.CharField(
                        blank=True, db_default="", default="", max_length=255
                    ),
                ),
                (
                    "model",
                    models.CharField(
                        blank=True, db_default="", default="", max_length=255
                    ),
                ),
                ("request_count", models.BigIntegerField(db_default=0, default=0)),
                (
                    "cost",
                    models.DecimalField(
                        db_default=0, decimal_places=6, default=0, max_digits=18
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="agentcc_spend_ledger_entries",
                        to="accounts.organization",
                    ),
                ),
            ],
            options={
                "db_table": "agentcc_spend_ledger",
                "indexes": [
                    models.Index(
                        fields=["organization", "spend_date"],
                        name="agentcc_spend_ledger_org_date",
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=(
                            "organization",
                            "spend_date",
                            "api_key_id",
                            "key_name",
                            "user_id",
                            "model",
                        ),
                        name="agentcc_spend_ledger_bucket_uniq",
                    ),
                ],
            },
        ),
    ]
