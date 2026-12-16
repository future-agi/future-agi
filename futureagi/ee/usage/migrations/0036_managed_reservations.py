import uuid

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("usage", "0035_usagebudget_threshold_value_help_text")]

    operations = [
        migrations.CreateModel(
            name="ManagedSettlementReceipt",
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
                ("gateway_request_id", models.CharField(max_length=255)),
                (
                    "dispatch_id",
                    models.CharField(blank=True, default="", max_length=200),
                ),
                (
                    "kind",
                    models.CharField(
                        choices=[("spend", "Spend"), ("void", "Void")], max_length=8
                    ),
                ),
                ("amount_micros", models.BigIntegerField()),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="accounts.organization",
                    ),
                ),
                (
                    "workspace",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="accounts.workspace",
                    ),
                ),
                (
                    "entry",
                    models.OneToOneField(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="usage.managedcreditentry",
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["organization", "dispatch_id"],
                        name="mr_receipt_org_dispatch_idx",
                    )
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("organization", "gateway_request_id"),
                        name="mr_receipt_org_request_uniq",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(amount_micros__gte=0),
                        name="mr_receipt_amount_nonneg",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(kind="spend")
                        | models.Q(kind="void", amount_micros=0, entry__isnull=True),
                        name="mr_receipt_void_no_spend",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="ManagedReservation",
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
                ("model", models.CharField(max_length=255)),
                ("operation", models.CharField(max_length=64)),
                ("purpose", models.CharField(max_length=64)),
                ("dispatch_id", models.CharField(max_length=200, unique=True)),
                (
                    "gateway_request_id",
                    models.CharField(blank=True, default="", max_length=255),
                ),
                (
                    "billed_cost_hint",
                    models.DecimalField(decimal_places=12, max_digits=24, null=True),
                ),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("OPEN", "Open"),
                            ("SENT", "Sent"),
                            ("LINKED", "Linked"),
                            ("UNKNOWN", "Unknown"),
                            ("CLOSED_SETTLED", "Closed Settled"),
                            ("CLOSED_VOID", "Closed Void"),
                            ("CLOSED_REFUSED", "Closed Refused"),
                            ("CLOSED_RELEASED", "Closed Released"),
                        ],
                        default="OPEN",
                        max_length=24,
                    ),
                ),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("updated_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("dispatch_claimed_at", models.DateTimeField(null=True)),
                ("sent_at", models.DateTimeField(null=True)),
                ("linked_at", models.DateTimeField(null=True)),
                ("closed_at", models.DateTimeField(null=True)),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="accounts.organization",
                    ),
                ),
                (
                    "workspace",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="accounts.workspace",
                    ),
                ),
                (
                    "receipt",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="usage.managedsettlementreceipt",
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["state", "created_at"], name="mr_state_created_idx"
                    ),
                    models.Index(
                        fields=["organization", "gateway_request_id"],
                        name="mr_org_request_idx",
                    ),
                ],
            },
        ),
    ]
