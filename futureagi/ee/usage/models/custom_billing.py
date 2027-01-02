"""Flexible Enterprise / Custom Billing Contracts, Direct Bank Transfer
Invoicing, and Category-Scoped Credit Grants (e.g. Startup Plan).

Design invariants:
- ``OrganizationBillingContract`` is 1-to-1 with ``Organization`` and supports
  1/3/6/12-month or custom-month cadences, Stripe OR Direct Bank Transfer
  rails, explicit custom limit overrides, and self-serve add-on / plan-change flags.
- ``internal_notes`` and ``bank_account_note`` are strictly for internal sales/ops
  and MUST NEVER be serialized into customer-facing API responses.
- ``ScopedCreditGrant`` scopes credits strictly to canonical product
  categories (``CREDIT_SCOPE_CHOICES``). Usage outside those categories is never
  blocked; it simply receives ``applied_usd = 0`` so normal billing proceeds.
- ``ScopedCreditLedgerEntry`` is an immutable append-only audit log keyed by
  ``idempotency_key``.
"""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.user import User
from tfc.utils.base_model import BaseModel

# ── Canonical Enums & Scopes ────────────────────────────────────────────────


class ContractPlanKeyChoices(models.TextChoices):
    DEVELOPER = "developer", "Developer"
    TEAM = "team", "Team"
    BUSINESS = "business", "Business"
    STARTUP = "startup", "Startup"
    ENTERPRISE = "enterprise", "Enterprise"
    CUSTOM = "custom", "Custom"


class ContractStatusChoices(models.TextChoices):
    ACTIVE = "active", "Active"
    PENDING_PAYMENT = "pending_payment", "Pending Payment"
    PAUSED = "paused", "Paused"
    EXPIRED = "expired", "Expired"
    CANCELED = "canceled", "Canceled"


class ContractBillingCadenceChoices(models.TextChoices):
    MONTHLY = "monthly", "Monthly (1 month)"
    QUARTERLY = "quarterly", "Quarterly (3 months)"
    SEMI_ANNUAL = "semi_annual", "Semi-Annual (6 months)"
    ANNUAL = "annual", "Annual (12 months)"
    CUSTOM_MONTHS = "custom_months", "Custom Months"
    ONE_TIME = "one_time", "One-Time"


CADENCE_TO_MONTHS: dict[str, int] = {
    ContractBillingCadenceChoices.MONTHLY: 1,
    ContractBillingCadenceChoices.QUARTERLY: 3,
    ContractBillingCadenceChoices.SEMI_ANNUAL: 6,
    ContractBillingCadenceChoices.ANNUAL: 12,
}


class ContractPaymentRailChoices(models.TextChoices):
    STRIPE_CARD = "stripe_card", "Stripe Card"
    STRIPE_INVOICE = "stripe_invoice", "Stripe Invoice"
    BANK_TRANSFER = "bank_transfer", "Bank Transfer"
    MERCURY_BANK_TRANSFER = "mercury_bank_transfer", "Bank Transfer (Legacy)"
    AWS_MARKETPLACE = "aws_marketplace", "AWS Marketplace"
    GCP_MARKETPLACE = "gcp_marketplace", "GCP Marketplace"
    COMPED = "comped", "Comped / Startup Program"


class ContractInvoicePaymentRailChoices(models.TextChoices):
    STRIPE_INVOICE = "stripe_invoice", "Stripe Invoice"
    BANK_TRANSFER = "bank_transfer", "Bank Transfer"
    MERCURY_BANK_TRANSFER = "mercury_bank_transfer", "Bank Transfer (Legacy)"
    STRIPE_CARD = "stripe_card", "Stripe Card"
    AWS_MARKETPLACE = "aws_marketplace", "AWS Marketplace"
    GCP_MARKETPLACE = "gcp_marketplace", "GCP Marketplace"


BANK_TRANSFER_PAYMENT_RAILS: frozenset[str] = frozenset(
    {
        ContractPaymentRailChoices.BANK_TRANSFER,
        ContractPaymentRailChoices.MERCURY_BANK_TRANSFER,
    }
)


def is_bank_transfer_rail(rail: str | None) -> bool:
    """Return True for canonical bank_transfer and legacy mercury_bank_transfer rails."""
    return str(rail or "").strip().lower() in BANK_TRANSFER_PAYMENT_RAILS


class ScopedCreditGrantCadenceChoices(models.TextChoices):
    MONTHLY = "monthly", "Monthly (every 1 month)"
    QUARTERLY = "quarterly", "Quarterly (every 3 months)"
    SEMI_ANNUAL = "semi_annual", "Semi-Annual (every 6 months)"
    ANNUAL = "annual", "Annual (every 12 months)"
    ONE_TIME = "one_time", "One-Time / Upfront"


GRANT_CADENCE_TO_MONTHS: dict[str, int] = {
    ScopedCreditGrantCadenceChoices.MONTHLY: 1,
    ScopedCreditGrantCadenceChoices.QUARTERLY: 3,
    ScopedCreditGrantCadenceChoices.SEMI_ANNUAL: 6,
    ScopedCreditGrantCadenceChoices.ANNUAL: 12,
}


class ContractInvoiceStatusChoices(models.TextChoices):
    DRAFT = "draft", "Draft"
    SENT = "sent", "Sent"
    PENDING_TRANSFER = "pending_transfer", "Pending Bank Transfer"
    PAID = "paid", "Paid"
    OVERDUE = "overdue", "Overdue"
    VOID = "void", "Void"


CREDIT_SCOPE_CHOICES: tuple[tuple[str, str], ...] = (
    ("observe", "Observe — Tracing, Logs & Retention"),
    ("evaluate", "Evaluate — Evals & LLM Judges"),
    ("protect", "Protect — Guardrails"),
    ("simulate", "Simulate — RL Environments"),
    ("memory", "Living Memory"),
    ("sandboxes", "Sandboxes & GPUs"),
    ("gateway_mcp", "AI Gateway & Managed MCP"),
    ("deployments", "Hosted Deployments"),
    ("oss_bundle", "OSS Model Bundle — ZDR Open-Weight Models"),
    ("all_models_bundle", "All-Models Bundle — Frontier + OSS Models"),
    ("all", "All Platform Products"),
)

CREDIT_SCOPE_LABELS: dict[str, str] = dict(CREDIT_SCOPE_CHOICES)
VALID_CREDIT_SCOPES: frozenset[str] = frozenset(CREDIT_SCOPE_LABELS.keys())
BUNDLE_CREDIT_SCOPES: frozenset[str] = frozenset({"oss_bundle", "all_models_bundle"})
CREDIT_SCOPE_ALIASES: dict[str, str] = {
    "mcp": "gateway_mcp",
    "tools": "gateway_mcp",
    "gateway": "gateway_mcp",
}


def normalize_credit_scope(category: str) -> str:
    """Normalize a credit scope key, mapping canonical aliases (e.g. 'mcp' -> 'gateway_mcp')."""
    key = str(category or "").strip().lower()
    return CREDIT_SCOPE_ALIASES.get(key, key)


class ScopedCreditEntryTypeChoices(models.TextChoices):
    GRANT = "grant", "Grant"
    REFILL = "refill", "Monthly Refill"
    CONSUME = "consume", "Consume"
    EXPIRE = "expire", "Expire"
    ADJUST = "adjust", "Adjustment"


def validate_eligible_categories(categories: Iterable[str]) -> list[str]:
    """Validate and normalize a list of scoped credit categories."""
    if not isinstance(categories, (list, tuple, set)):
        raise ValidationError(
            "eligible_categories must be a list of product scope keys."
        )
    normalized: list[str] = []
    seen: set[str] = set()
    invalid: list[str] = []
    for raw in categories:
        key = normalize_credit_scope(raw)
        if key not in VALID_CREDIT_SCOPES:
            invalid.append(str(raw))
            continue
        if key not in seen:
            seen.add(key)
            normalized.append(key)
    if invalid:
        raise ValidationError(
            f"Invalid credit scope categories: {', '.join(invalid)}. "
            f"Allowed values: {', '.join(sorted(VALID_CREDIT_SCOPES))}."
        )
    if not normalized:
        raise ValidationError("At least one eligible category must be selected.")
    return normalized


# ── Models ──────────────────────────────────────────────────────────────────


class OrganizationBillingContract(BaseModel):
    """Flexible Enterprise / Custom / Startup billing contract for an Organization."""

    organization = models.OneToOneField(
        Organization,
        on_delete=models.CASCADE,
        related_name="billing_contract",
    )
    plan_key = models.CharField(
        max_length=32,
        choices=ContractPlanKeyChoices.choices,
        default=ContractPlanKeyChoices.CUSTOM,
        db_index=True,
    )
    plan_display_name = models.CharField(
        max_length=120,
        help_text="Customer-facing plan title (e.g. 'Startup Plan', 'Enterprise Custom', 'Design Partner').",
    )
    status = models.CharField(
        max_length=24,
        choices=ContractStatusChoices.choices,
        default=ContractStatusChoices.PENDING_PAYMENT,
        db_index=True,
    )
    billing_cadence = models.CharField(
        max_length=24,
        choices=ContractBillingCadenceChoices.choices,
        default=ContractBillingCadenceChoices.MONTHLY,
    )
    billing_cycle_months = models.PositiveSmallIntegerField(
        default=1,
        validators=[MinValueValidator(1)],
        help_text="Auto-synced to 1/3/6/12 for standard cadences; customizable for 'custom_months'.",
    )
    contract_price_usd = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Negotiated price per billing cycle in USD (supports $0 for Startup/comped plans).",
    )
    payment_rail = models.CharField(
        max_length=32,
        choices=ContractPaymentRailChoices.choices,
        default=ContractPaymentRailChoices.STRIPE_INVOICE,
        db_index=True,
    )
    stripe_customer_id = models.CharField(max_length=128, blank=True, default="")
    stripe_subscription_id = models.CharField(max_length=128, blank=True, default="")
    bank_account_note = models.CharField(
        max_length=255,
        blank=True,
        default="",
        db_column="mercury_account_note",
        verbose_name="Bank Account Note",
        help_text="Internal reference label for bank transfer reconciliation (non-secret).",
    )
    included_wallet_commit_usd = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text=(
            "Optional wallet commit credits (USD) granted into ManagedCreditAccount "
            "Bucket.COMMIT when a custom contract invoice is marked paid."
        ),
    )
    wire_instructions = models.TextField(
        blank=True,
        default="",
        help_text="Non-secret wire / ACH payment reference instructions shown on customer invoices.",
    )
    contract_start_date = models.DateField(null=True, blank=True)
    contract_end_date = models.DateField(null=True, blank=True)
    next_invoice_date = models.DateField(null=True, blank=True)

    # Custom limit overrides (NULL = inherit plan default)
    sandbox_concurrency_limit = models.PositiveIntegerField(null=True, blank=True)
    max_gpus_limit = models.PositiveIntegerField(null=True, blank=True)
    observe_retention_days = models.PositiveIntegerField(null=True, blank=True)
    memory_gb_included = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    mcp_calls_included = models.PositiveIntegerField(null=True, blank=True)
    workspaces_limit = models.PositiveIntegerField(null=True, blank=True)
    hard_spend_cap_usd = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    extra_limits = models.JSONField(default=dict, blank=True)

    # Self-serve permissions — default closed (False) so negotiated custom and
    # enterprise contracts do not accidentally reopen self-serve plan changes
    # or add-ons; presets like Startup Plan explicitly opt in.
    allow_self_serve_addons = models.BooleanField(
        default=False,
        help_text="Allow customer to purchase self-serve add-ons (retention, burst packs, GPUs, security pack, credits).",
    )
    allow_plan_change = models.BooleanField(
        default=False,
        help_text="Allow customer to upgrade or switch plans self-serve.",
    )

    # Internal-only sales/ops notes — NEVER exposed in customer-facing APIs
    internal_notes = models.TextField(
        blank=True,
        default="",
        help_text="Internal sales/ops notes. Never exposed in customer-facing API responses.",
    )
    updated_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="updated_billing_contracts",
    )

    class Meta:
        verbose_name = "Organization Billing Contract"
        verbose_name_plural = "Organization Billing Contracts"
        indexes = [
            models.Index(
                fields=["status", "plan_key"], name="idx_orgcontract_status_plan"
            ),
            models.Index(
                fields=["payment_rail", "status"], name="idx_orgcontract_rail_status"
            ),
        ]

    @property
    def mercury_account_note(self) -> str:
        return self.bank_account_note

    @mercury_account_note.setter
    def mercury_account_note(self, value: str) -> None:
        self.bank_account_note = value

    def __str__(self) -> str:
        org_label = getattr(self.organization, "display_name", None) or getattr(
            self.organization, "name", str(self.organization_id)
        )
        return f"{org_label} — {self.plan_display_name} ({self.get_billing_cadence_display()})"

    def clean(self) -> None:
        super().clean()
        if self.billing_cadence in CADENCE_TO_MONTHS:
            self.billing_cycle_months = CADENCE_TO_MONTHS[self.billing_cadence]
        elif self.billing_cadence == ContractBillingCadenceChoices.CUSTOM_MONTHS:
            if not self.billing_cycle_months or self.billing_cycle_months < 1:
                raise ValidationError(
                    {
                        "billing_cycle_months": "Must be at least 1 month for custom_months cadence."
                    }
                )
        if (
            self.contract_start_date
            and self.contract_end_date
            and self.contract_end_date < self.contract_start_date
        ):
            raise ValidationError(
                {
                    "contract_end_date": "Contract end date cannot precede contract start date."
                }
            )
        if self.extra_limits is None:
            self.extra_limits = {}
        elif not isinstance(self.extra_limits, dict):
            raise ValidationError(
                {"extra_limits": "extra_limits must be a JSON object."}
            )

    def save(self, *args, **kwargs):
        if self.billing_cadence in CADENCE_TO_MONTHS:
            self.billing_cycle_months = CADENCE_TO_MONTHS[self.billing_cadence]
        if self.extra_limits is None:
            self.extra_limits = {}
        super().save(*args, **kwargs)

    def effective_custom_limits(self) -> dict:
        """Return all non-null explicit limit overrides merged with extra_limits."""
        limits: dict = {}
        if isinstance(self.extra_limits, dict):
            limits.update(self.extra_limits)
        if self.sandbox_concurrency_limit is not None:
            limits["sandbox_concurrency_limit"] = self.sandbox_concurrency_limit
        if self.max_gpus_limit is not None:
            limits["max_gpus_limit"] = self.max_gpus_limit
        if self.observe_retention_days is not None:
            limits["observe_retention_days"] = self.observe_retention_days
        if self.memory_gb_included is not None:
            limits["memory_gb_included"] = float(self.memory_gb_included)
        if self.mcp_calls_included is not None:
            limits["mcp_calls_included"] = self.mcp_calls_included
        if self.workspaces_limit is not None:
            limits["workspaces_limit"] = self.workspaces_limit
        if self.hard_spend_cap_usd is not None:
            limits["hard_spend_cap_usd"] = float(self.hard_spend_cap_usd)
        return limits


class CustomContractInvoice(BaseModel):
    """Invoice for a custom contract (supports both Stripe Invoices & Bank Transfers)."""

    contract = models.ForeignKey(
        OrganizationBillingContract,
        on_delete=models.CASCADE,
        related_name="invoices",
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="custom_contract_invoices",
    )
    invoice_number = models.CharField(max_length=64, unique=True)
    conflicting_invoice_number = models.CharField(
        max_length=64, null=True, blank=True, default=None
    )
    po_number = models.CharField(max_length=64, blank=True, default="")
    amount_usd = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    billing_cadence = models.CharField(
        max_length=24,
        choices=ContractBillingCadenceChoices.choices,
        default=ContractBillingCadenceChoices.MONTHLY,
    )
    period_start = models.DateField(null=True, blank=True)
    period_end = models.DateField(null=True, blank=True)
    due_date = models.DateField(null=True, blank=True)
    payment_rail = models.CharField(
        max_length=32,
        choices=ContractInvoicePaymentRailChoices.choices,
        default=ContractInvoicePaymentRailChoices.STRIPE_INVOICE,
        db_index=True,
    )
    stripe_invoice_id = models.CharField(max_length=128, blank=True, default="")
    bank_transfer_reference = models.CharField(
        max_length=128,
        blank=True,
        default="",
        db_column="mercury_transfer_reference",
        verbose_name="Bank Transfer Reference",
        help_text="Bank ACH / wire transfer reference ID or memo once received.",
    )
    status = models.CharField(
        max_length=24,
        choices=ContractInvoiceStatusChoices.choices,
        default=ContractInvoiceStatusChoices.DRAFT,
        db_index=True,
    )
    paid_at = models.DateTimeField(null=True, blank=True)
    recorded_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="recorded_contract_invoices",
    )
    notes = models.TextField(blank=True, default="")
    audit_log = models.JSONField(
        null=True,
        blank=True,
        default=None,
        help_text="Append-only status and payment confirmation audit trail.",
    )

    class Meta:
        verbose_name = "Custom Contract Invoice"
        verbose_name_plural = "Custom Contract Invoices"
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["organization", "status"],
                name="idx_contractinv_org_status",
            ),
            models.Index(
                fields=["payment_rail", "status"],
                name="idx_contractinv_rail_status",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        if self.contract_id:
            contract_org_id = self.contract.organization_id
            if not self.organization_id:
                self.organization_id = contract_org_id
            elif self.organization_id != contract_org_id:
                raise ValidationError(
                    {
                        "organization": "Invoice organization must match the parent contract's organization."
                    }
                )

    def save(self, *args, **kwargs):
        if self.contract_id:
            contract_org_id = self.contract.organization_id
            if not self.organization_id:
                self.organization_id = contract_org_id
            elif self.organization_id != contract_org_id:
                raise ValidationError(
                    {
                        "organization": "Invoice organization must match the parent contract's organization."
                    }
                )
        super().save(*args, **kwargs)

    @property
    def mercury_transfer_reference(self) -> str:
        return self.bank_transfer_reference

    @mercury_transfer_reference.setter
    def mercury_transfer_reference(self, value: str) -> None:
        self.bank_transfer_reference = value

    def __str__(self) -> str:
        return f"{self.invoice_number} (${self.amount_usd} · {self.status})"


class ScopedCreditGrant(BaseModel):
    """Category-scoped monthly credit grant (e.g. Startup Plan $1,000/mo on Observe + Evaluate)."""

    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="scoped_credit_grants",
    )
    contract = models.ForeignKey(
        OrganizationBillingContract,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="credit_grants",
    )
    name = models.CharField(max_length=120)
    eligible_categories = models.JSONField(
        default=list,
        help_text="Canonical product scopes where this grant may be applied.",
    )
    grant_cadence = models.CharField(
        max_length=24,
        choices=ScopedCreditGrantCadenceChoices.choices,
        default=ScopedCreditGrantCadenceChoices.MONTHLY,
        db_default=ScopedCreditGrantCadenceChoices.MONTHLY,
        help_text=(
            "Refill cadence: monthly, quarterly, semi_annual, annual, or "
            "one_time (granted once upfront after contract payment confirmation)."
        ),
    )
    monthly_amount_usd = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.00"))],
        help_text="Grant amount in USD per refill cycle (or upfront total for one_time).",
    )
    remaining_balance_usd = models.DecimalField(
        max_digits=16,
        decimal_places=6,
        default=Decimal("0.00"),
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    rollover_unused = models.BooleanField(
        default=False,
        help_text="If False, monthly refill resets remaining balance to monthly_amount_usd; if True, adds to it.",
    )
    total_months = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text="Optional cap on total monthly refills (e.g. 12 for 1-year Startup Plan).",
    )
    months_granted = models.PositiveSmallIntegerField(default=0)
    starts_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    next_refill_at = models.DateTimeField(null=True, blank=True)
    last_refilled_at = models.DateTimeField(null=True, blank=True)
    active = models.BooleanField(default=True, db_index=True)
    created_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_scoped_credit_grants",
    )

    class Meta:
        verbose_name = "Scoped Credit Grant"
        verbose_name_plural = "Scoped Credit Grants"
        ordering = ["expires_at", "created_at"]
        indexes = [
            models.Index(
                fields=["organization", "active"],
                name="idx_scopedgrant_org_active",
            ),
        ]

    def __str__(self) -> str:
        scopes = ", ".join(self.eligible_categories or [])
        return f"{self.name} (${self.remaining_balance_usd}/${self.monthly_amount_usd} · {scopes})"

    def clean(self) -> None:
        super().clean()
        self.eligible_categories = validate_eligible_categories(
            self.eligible_categories
        )

    def save(self, *args, **kwargs):
        if self.contract_id and not self.organization_id and self.contract is not None:
            self.organization_id = self.contract.organization_id
        self.eligible_categories = validate_eligible_categories(
            self.eligible_categories
        )
        super().save(*args, **kwargs)

    def applies_to(self, category: str) -> bool:
        key = normalize_credit_scope(category)
        if key not in VALID_CREDIT_SCOPES:
            return False
        cats = [normalize_credit_scope(c) for c in (self.eligible_categories or [])]
        # Bundle credit scopes are strictly isolated: generic platform "all" grants
        # never bleed into oss_bundle / all_models_bundle, and bundle grants only
        # cover their explicitly declared bundle scope(s).
        if key in BUNDLE_CREDIT_SCOPES:
            return key in cats
        return "all" in cats or key in cats

    def is_active_at(self, now=None) -> bool:
        now = now or timezone.now()
        if not self.active:
            return False
        if self.starts_at and now < self.starts_at:
            return False
        if self.expires_at and now >= self.expires_at:
            return False
        return True


class ScopedCreditLedgerEntry(BaseModel):
    """Immutable append-only audit ledger for ScopedCreditGrant movements."""

    grant = models.ForeignKey(
        ScopedCreditGrant,
        on_delete=models.CASCADE,
        related_name="ledger_entries",
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="scoped_credit_ledger_entries",
    )
    entry_type = models.CharField(
        max_length=16,
        choices=ScopedCreditEntryTypeChoices.choices,
        db_index=True,
    )
    category = models.CharField(max_length=32, blank=True, default="")
    amount_usd = models.DecimalField(max_digits=16, decimal_places=6)
    balance_after_usd = models.DecimalField(max_digits=16, decimal_places=6)
    idempotency_key = models.CharField(max_length=160, unique=True)
    reference_id = models.CharField(max_length=128, blank=True, default="")
    metadata = models.JSONField(default=dict, blank=True)
    actor = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="scoped_credit_ledger_entries",
    )

    class Meta:
        verbose_name = "Scoped Credit Ledger Entry"
        verbose_name_plural = "Scoped Credit Ledger Entries"
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["organization", "entry_type", "created_at"],
                name="idx_scopedledger_org_type",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.entry_type} {self.amount_usd} ({self.category or 'grant'}) -> {self.balance_after_usd}"

    def save(self, *args, **kwargs):
        if self.pk and ScopedCreditLedgerEntry.objects.filter(pk=self.pk).exists():
            raise ValueError(
                "ScopedCreditLedgerEntry rows are immutable and cannot be updated."
            )
        if self.grant_id and not self.organization_id:
            self.organization_id = self.grant.organization_id
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError(
            "ScopedCreditLedgerEntry rows are immutable and cannot be deleted."
        )
