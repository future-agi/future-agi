import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0001_initial"),
        ("simulate", "0185_harnesssourcescenariogeneration_billing_and_resume"),
    ]

    operations = [
        migrations.CreateModel(
            name="ALKSimulateIdempotency",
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
                ("endpoint", models.CharField(max_length=32)),
                ("idempotency_key", models.CharField(max_length=255)),
                ("request_fingerprint", models.CharField(max_length=64)),
                ("response_payload", models.JSONField(default=dict)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "organization",
                    models.ForeignKey(
                        db_index=False,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="alk_simulate_idempotency_records",
                        to="accounts.organization",
                    ),
                ),
            ],
            options={
                "db_table": "simulate_alk_idempotency",
                "indexes": [
                    models.Index(
                        fields=["created_at"],
                        name="idx_sim_alk_idemp_created_at",
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("organization", "endpoint", "idempotency_key"),
                        name="uq_sim_alk_idemp_org_ep_key",
                    )
                ],
            },
        ),
    ]
