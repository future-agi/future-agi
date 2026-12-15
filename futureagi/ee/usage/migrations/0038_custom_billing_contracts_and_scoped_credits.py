"""Add flexible Enterprise / Custom Billing Contracts, Direct Mercury Bank
Transfer Invoicing, and Category-Scoped Monthly Credit Grants (Startup Plan).
"""

from decimal import Decimal

import django.core.validators
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("usage", "0037_managed_credit_entry_org_kind_created_idx"),
    ]

    operations = [
        migrations.AlterField(
            model_name="organizationsubscription",
            name="plan",
            field=models.CharField(
                choices=[
                    ("free", "Free"),
                    ("payg", "Pay-as-you-go"),
                    ("boost", "Boost"),
                    ("scale", "Scale"),
                    ("startup", "Startup"),
                    ("enterprise", "Enterprise"),
                    ("custom", "Custom"),
                ],
                db_index=True,
                default="free",
                help_text="Current billing plan. Source of truth for entitlements.",
                max_length=20,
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
                    ("mercury_bank_transfer", "Direct Bank Transfer (Mercury)"),
                    ("aws_marketplace", "AWS Marketplace"),
                    ("gcp_marketplace", "GCP Marketplace"),
                ],
                default="card",
                help_text="How this organization pays (card, invoice, wire, Mercury bank transfer, marketplace).",
                max_length=32,
            ),
        ),
        migrations.AlterField(
            model_name="organizationsubscription",
            name="billing_interval",
            field=models.CharField(
                choices=[
                    ("monthly", "Monthly"),
                    ("quarterly", "Quarterly (3 months)"),
                    ("semi_annual", "Semi-Annual (6 months)"),
                    ("annual", "Annual"),
                    ("custom", "Custom"),
                ],
                default="monthly",
                help_text="Billing cycle for subscriptions (monthly, quarterly, semi-annual, annual, custom).",
                max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name="planentitlement",
            name="plan",
            field=models.CharField(
                choices=[
                    ("free", "Free"),
                    ("payg", "Pay-as-you-go"),
                    ("boost", "Boost"),
                    ("scale", "Scale"),
                    ("startup", "Startup"),
                    ("enterprise", "Enterprise"),
                    ("custom", "Custom"),
                ],
                help_text="Which plan this value applies to.",
                max_length=20,
            ),
        ),
        migrations.CreateModel(
            name="OrganizationBillingContract",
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
                    "plan_key",
                    models.CharField(
                        choices=[
                            ("developer", "Developer"),
                            ("team", "Team"),
                            ("business", "Business"),
                            ("startup", "Startup"),
                            ("enterprise", "Enterprise"),
                            ("custom", "Custom"),
                        ],
                        db_index=True,
                        default="custom",
                        max_length=32,
                    ),
                ),
                (
                    "plan_display_name",
                    models.CharField(
                        help_text="Customer-facing plan title (e.g. 'Startup Plan', 'Enterprise Custom', 'Design Partner').",
                        max_length=120,
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("active", "Active"),
                            ("pending_payment", "Pending Payment"),
                            ("paused", "Paused"),
                            ("expired", "Expired"),
                            ("canceled", "Canceled"),
                        ],
                        db_index=True,
                        default="active",
                        max_length=24,
                    ),
                ),
                (
                    "billing_cadence",
                    models.CharField(
                        choices=[
                            ("monthly", "Monthly (1 month)"),
                            ("quarterly", "Quarterly (3 months)"),
                            ("semi_annual", "Semi-Annual (6 months)"),
                            ("annual", "Annual (12 months)"),
                            ("custom_months", "Custom Months"),
                            ("one_time", "One-Time"),
                        ],
                        default="monthly",
                        max_length=24,
                    ),
                ),
                (
                    "billing_cycle_months",
                    models.PositiveSmallIntegerField(
                        default=1,
                        help_text="Auto-synced to 1/3/6/12 for standard cadences; customizable for 'custom_months'.",
                        validators=[django.core.validators.MinValueValidator(1)],
                    ),
                ),
                (
                    "contract_price_usd",
                    models.DecimalField(
                        decimal_places=2,
                        default=Decimal("0.00"),
                        help_text="Negotiated price per billing cycle in USD (supports $0 for Startup/comped plans).",
                        max_digits=12,
                        validators=[
                            django.core.validators.MinValueValidator(Decimal("0.00"))
                        ],
                    ),
                ),
                (
                    "payment_rail",
                    models.CharField(
                        choices=[
                            ("stripe_card", "Stripe Card"),
                            ("stripe_invoice", "Stripe Invoice"),
                            ("mercury_bank_transfer", "Direct Bank Transfer (Mercury)"),
                            ("aws_marketplace", "AWS Marketplace"),
                            ("gcp_marketplace", "GCP Marketplace"),
                            ("comped", "Comped / Startup Program"),
                        ],
                        db_index=True,
                        default="stripe_invoice",
                        max_length=32,
                    ),
                ),
                (
                    "stripe_customer_id",
                    models.CharField(blank=True, default="", max_length=128),
                ),
                (
                    "stripe_subscription_id",
                    models.CharField(blank=True, default="", max_length=128),
                ),
                (
                    "mercury_account_note",
                    models.CharField(
                        blank=True,
                        default="",
                        help_text="Short reference label for Mercury bank transfer reconciliation (non-secret).",
                        max_length=255,
                    ),
                ),
                (
                    "wire_instructions",
                    models.TextField(
                        blank=True,
                        default="",
                        help_text="Non-secret wire / ACH payment reference instructions shown on customer invoices.",
                    ),
                ),
                ("contract_start_date", models.DateField(blank=True, null=True)),
                ("contract_end_date", models.DateField(blank=True, null=True)),
                ("next_invoice_date", models.DateField(blank=True, null=True)),
                (
                    "sandbox_concurrency_limit",
                    models.PositiveIntegerField(blank=True, null=True),
                ),
                ("max_gpus_limit", models.PositiveIntegerField(blank=True, null=True)),
                (
                    "observe_retention_days",
                    models.PositiveIntegerField(blank=True, null=True),
                ),
                (
                    "memory_gb_included",
                    models.DecimalField(
                        blank=True,
                        decimal_places=2,
                        max_digits=10,
                        null=True,
                        validators=[
                            django.core.validators.MinValueValidator(Decimal("0.00"))
                        ],
                    ),
                ),
                (
                    "mcp_calls_included",
                    models.PositiveIntegerField(blank=True, null=True),
                ),
                (
                    "workspaces_limit",
                    models.PositiveIntegerField(blank=True, null=True),
                ),
                (
                    "hard_spend_cap_usd",
                    models.DecimalField(
                        blank=True,
                        decimal_places=2,
                        max_digits=12,
                        null=True,
                        validators=[
                            django.core.validators.MinValueValidator(Decimal("0.00"))
                        ],
                    ),
                ),
                ("extra_limits", models.JSONField(blank=True, default=dict)),
                (
                    "allow_self_serve_addons",
                    models.BooleanField(
                        default=True,
                        help_text="Allow customer to purchase self-serve add-ons (retention, burst packs, GPUs, security pack, credits).",
                    ),
                ),
                (
                    "allow_plan_change",
                    models.BooleanField(
                        default=True,
                        help_text="Allow customer to upgrade or switch plans self-serve.",
                    ),
                ),
                (
                    "internal_notes",
                    models.TextField(
                        blank=True,
                        default="",
                        help_text="Internal sales/ops notes. Never exposed in customer-facing API responses.",
                    ),
                ),
                (
                    "organization",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="billing_contract",
                        to="accounts.organization",
                    ),
                ),
                (
                    "updated_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="updated_billing_contracts",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "verbose_name": "Organization Billing Contract",
                "verbose_name_plural": "Organization Billing Contracts",
                "indexes": [
                    models.Index(
                        fields=["status", "plan_key"],
                        name="idx_orgcontract_status_plan",
                    ),
                    models.Index(
                        fields=["payment_rail", "status"],
                        name="idx_orgcontract_rail_status",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="CustomContractInvoice",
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
                ("invoice_number", models.CharField(max_length=64, unique=True)),
                ("po_number", models.CharField(blank=True, default="", max_length=64)),
                (
                    "amount_usd",
                    models.DecimalField(
                        decimal_places=2,
                        max_digits=12,
                        validators=[
                            django.core.validators.MinValueValidator(Decimal("0.00"))
                        ],
                    ),
                ),
                (
                    "billing_cadence",
                    models.CharField(
                        choices=[
                            ("monthly", "Monthly (1 month)"),
                            ("quarterly", "Quarterly (3 months)"),
                            ("semi_annual", "Semi-Annual (6 months)"),
                            ("annual", "Annual (12 months)"),
                            ("custom_months", "Custom Months"),
                            ("one_time", "One-Time"),
                        ],
                        default="monthly",
                        max_length=24,
                    ),
                ),
                ("period_start", models.DateField(blank=True, null=True)),
                ("period_end", models.DateField(blank=True, null=True)),
                ("due_date", models.DateField(blank=True, null=True)),
                (
                    "payment_rail",
                    models.CharField(
                        choices=[
                            ("stripe_invoice", "Stripe Invoice"),
                            ("mercury_bank_transfer", "Direct Bank Transfer (Mercury)"),
                            ("stripe_card", "Stripe Card"),
                            ("aws_marketplace", "AWS Marketplace"),
                            ("gcp_marketplace", "GCP Marketplace"),
                        ],
                        db_index=True,
                        default="stripe_invoice",
                        max_length=32,
                    ),
                ),
                (
                    "stripe_invoice_id",
                    models.CharField(blank=True, default="", max_length=128),
                ),
                (
                    "mercury_transfer_reference",
                    models.CharField(
                        blank=True,
                        default="",
                        help_text="Mercury ACH/Wire transfer reference ID or memo once received.",
                        max_length=128,
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("draft", "Draft"),
                            ("sent", "Sent"),
                            ("pending_transfer", "Pending Bank Transfer"),
                            ("paid", "Paid"),
                            ("overdue", "Overdue"),
                            ("void", "Void"),
                        ],
                        db_index=True,
                        default="draft",
                        max_length=24,
                    ),
                ),
                ("paid_at", models.DateTimeField(blank=True, null=True)),
                ("notes", models.TextField(blank=True, default="")),
                (
                    "contract",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="invoices",
                        to="usage.organizationbillingcontract",
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="custom_contract_invoices",
                        to="accounts.organization",
                    ),
                ),
                (
                    "recorded_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="recorded_contract_invoices",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "verbose_name": "Custom Contract Invoice",
                "verbose_name_plural": "Custom Contract Invoices",
                "ordering": ["-created_at"],
                "indexes": [
                    models.Index(
                        fields=["organization", "status"],
                        name="idx_contractinv_org_status",
                    ),
                    models.Index(
                        fields=["payment_rail", "status"],
                        name="idx_contractinv_rail_status",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="ScopedCreditGrant",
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
                ("name", models.CharField(max_length=120)),
                (
                    "eligible_categories",
                    models.JSONField(
                        default=list,
                        help_text="Canonical product scopes where this grant may be applied.",
                    ),
                ),
                (
                    "monthly_amount_usd",
                    models.DecimalField(
                        decimal_places=2,
                        max_digits=12,
                        validators=[
                            django.core.validators.MinValueValidator(Decimal("0.00"))
                        ],
                    ),
                ),
                (
                    "remaining_balance_usd",
                    models.DecimalField(
                        decimal_places=2,
                        default=Decimal("0.00"),
                        max_digits=12,
                        validators=[
                            django.core.validators.MinValueValidator(Decimal("0.00"))
                        ],
                    ),
                ),
                (
                    "rollover_unused",
                    models.BooleanField(
                        default=False,
                        help_text="If False, monthly refill resets remaining balance to monthly_amount_usd; if True, adds to it.",
                    ),
                ),
                (
                    "total_months",
                    models.PositiveSmallIntegerField(
                        blank=True,
                        help_text="Optional cap on total monthly refills (e.g. 12 for 1-year Startup Plan).",
                        null=True,
                    ),
                ),
                ("months_granted", models.PositiveSmallIntegerField(default=0)),
                ("starts_at", models.DateTimeField(blank=True, null=True)),
                ("expires_at", models.DateTimeField(blank=True, null=True)),
                ("next_refill_at", models.DateTimeField(blank=True, null=True)),
                ("last_refilled_at", models.DateTimeField(blank=True, null=True)),
                ("active", models.BooleanField(db_index=True, default=True)),
                (
                    "contract",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="credit_grants",
                        to="usage.organizationbillingcontract",
                    ),
                ),
                (
                    "created_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="created_scoped_credit_grants",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="scoped_credit_grants",
                        to="accounts.organization",
                    ),
                ),
            ],
            options={
                "verbose_name": "Scoped Credit Grant",
                "verbose_name_plural": "Scoped Credit Grants",
                "ordering": ["expires_at", "created_at"],
                "indexes": [
                    models.Index(
                        fields=["organization", "active"],
                        name="idx_scopedgrant_org_active",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="ScopedCreditLedgerEntry",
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
                    "entry_type",
                    models.CharField(
                        choices=[
                            ("grant", "Grant"),
                            ("refill", "Monthly Refill"),
                            ("consume", "Consume"),
                            ("expire", "Expire"),
                            ("adjust", "Adjustment"),
                        ],
                        db_index=True,
                        max_length=16,
                    ),
                ),
                ("category", models.CharField(blank=True, default="", max_length=32)),
                ("amount_usd", models.DecimalField(decimal_places=4, max_digits=12)),
                (
                    "balance_after_usd",
                    models.DecimalField(decimal_places=4, max_digits=12),
                ),
                ("idempotency_key", models.CharField(max_length=160, unique=True)),
                (
                    "reference_id",
                    models.CharField(blank=True, default="", max_length=128),
                ),
                ("metadata", models.JSONField(blank=True, default=dict)),
                (
                    "actor",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="scoped_credit_ledger_entries",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "grant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="ledger_entries",
                        to="usage.scopedcreditgrant",
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="scoped_credit_ledger_entries",
                        to="accounts.organization",
                    ),
                ),
            ],
            options={
                "verbose_name": "Scoped Credit Ledger Entry",
                "verbose_name_plural": "Scoped Credit Ledger Entries",
                "ordering": ["-created_at"],
                "indexes": [
                    models.Index(
                        fields=["organization", "entry_type", "created_at"],
                        name="idx_scopedledger_org_type",
                    ),
                ],
            },
        ),
    ]
