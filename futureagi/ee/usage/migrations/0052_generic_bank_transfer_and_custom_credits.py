# Generated manually for zero-downtime generic bank transfer and custom credit fields.

from decimal import Decimal

import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("usage", "0051_customcontractinvoice_conflicting_invoice_number"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[],
            state_operations=[
                migrations.RenameField(
                    model_name="organizationbillingcontract",
                    old_name="mercury_account_note",
                    new_name="bank_account_note",
                ),
                migrations.AlterField(
                    model_name="organizationbillingcontract",
                    name="bank_account_note",
                    field=models.CharField(
                        blank=True,
                        db_column="mercury_account_note",
                        default="",
                        help_text="Internal reference label for bank transfer reconciliation (non-secret).",
                        max_length=255,
                        verbose_name="Bank Account Note",
                    ),
                ),
                migrations.RenameField(
                    model_name="customcontractinvoice",
                    old_name="mercury_transfer_reference",
                    new_name="bank_transfer_reference",
                ),
                migrations.AlterField(
                    model_name="customcontractinvoice",
                    name="bank_transfer_reference",
                    field=models.CharField(
                        blank=True,
                        db_column="mercury_transfer_reference",
                        default="",
                        help_text="Bank ACH / wire transfer reference ID or memo once received.",
                        max_length=128,
                        verbose_name="Bank Transfer Reference",
                    ),
                ),
            ],
        ),
        migrations.AddField(
            model_name="organizationbillingcontract",
            name="included_wallet_commit_usd",
            field=models.DecimalField(
                blank=True,
                decimal_places=2,
                help_text=(
                    "Optional wallet commit credits (USD) granted into ManagedCreditAccount "
                    "Bucket.COMMIT when a custom contract invoice is marked paid."
                ),
                max_digits=12,
                null=True,
                validators=[django.core.validators.MinValueValidator(Decimal("0.00"))],
            ),
        ),
        migrations.AddField(
            model_name="customcontractinvoice",
            name="audit_log",
            field=models.JSONField(
                blank=True,
                default=None,
                help_text="Append-only status and payment confirmation audit trail.",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="scopedcreditgrant",
            name="grant_cadence",
            field=models.CharField(
                choices=[
                    ("monthly", "Monthly (every 1 month)"),
                    ("quarterly", "Quarterly (every 3 months)"),
                    ("semi_annual", "Semi-Annual (every 6 months)"),
                    ("annual", "Annual (every 12 months)"),
                    ("one_time", "One-Time / Upfront"),
                ],
                db_default="monthly",
                default="monthly",
                help_text=(
                    "Refill cadence: monthly, quarterly, semi_annual, annual, or "
                    "one_time (granted once upfront after contract payment confirmation)."
                ),
                max_length=24,
            ),
        ),
        migrations.AlterField(
            model_name="scopedcreditgrant",
            name="monthly_amount_usd",
            field=models.DecimalField(
                decimal_places=2,
                help_text="Grant amount in USD per refill cycle (or upfront total for one_time).",
                max_digits=12,
                validators=[django.core.validators.MinValueValidator(Decimal("0.00"))],
            ),
        ),
        migrations.AlterField(
            model_name="organizationsubscription",
            name="billing_method",
            field=models.CharField(
                choices=[
                    ("card", "Credit Card"),
                    ("invoice_30", "Invoice Net-30"),
                    ("invoice_60", "Invoice Net-60"),
                    ("wire", "Wire Transfer"),
                    ("bank_transfer", "Bank Transfer"),
                    ("mercury_bank_transfer", "Bank Transfer (Legacy)"),
                    ("aws_marketplace", "AWS Marketplace"),
                    ("gcp_marketplace", "GCP Marketplace"),
                ],
                default="card",
                help_text="How this organization pays (card, invoice, wire, bank transfer, marketplace).",
                max_length=32,
            ),
        ),
        migrations.AlterField(
            model_name="organizationbillingcontract",
            name="payment_rail",
            field=models.CharField(
                choices=[
                    ("stripe_card", "Stripe Card"),
                    ("stripe_invoice", "Stripe Invoice"),
                    ("bank_transfer", "Bank Transfer"),
                    ("mercury_bank_transfer", "Bank Transfer (Legacy)"),
                    ("aws_marketplace", "AWS Marketplace"),
                    ("gcp_marketplace", "GCP Marketplace"),
                    ("comped", "Comped / Startup Program"),
                ],
                db_index=True,
                default="stripe_invoice",
                max_length=32,
            ),
        ),
        migrations.AlterField(
            model_name="customcontractinvoice",
            name="payment_rail",
            field=models.CharField(
                choices=[
                    ("stripe_invoice", "Stripe Invoice"),
                    ("bank_transfer", "Bank Transfer"),
                    ("mercury_bank_transfer", "Bank Transfer (Legacy)"),
                    ("stripe_card", "Stripe Card"),
                    ("aws_marketplace", "AWS Marketplace"),
                    ("gcp_marketplace", "GCP Marketplace"),
                ],
                db_index=True,
                default="stripe_invoice",
                max_length=32,
            ),
        ),
    ]
