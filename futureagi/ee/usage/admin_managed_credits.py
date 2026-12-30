"""Django Admin registrations for ManagedCreditAccount / ManagedCreditEntry
and finance ActionForms for manual contract invoice & wallet credit controls.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, time
from decimal import Decimal, InvalidOperation

import structlog
from django import forms
from django.contrib import admin, messages
from django.contrib.admin.helpers import ActionForm
from django.core.exceptions import PermissionDenied
from django.utils.dateparse import parse_date, parse_datetime

from .models.managed_credits import ManagedCreditAccount, ManagedCreditEntry

logger = structlog.get_logger(__name__)

_MICROS_PER_USD = Decimal("1000000")
_FINANCE_ACTION_PERMISSION = "usage.approve_payment"


def _format_micros_usd(micros: int | None) -> str:
    val = Decimal(int(micros or 0)) / _MICROS_PER_USD
    return f"${val:,.2f}"


def parse_optional_utc_datetime(raw: str | None, *, field_name: str) -> datetime | None:
    """Parse an optional ISO-8601 date or datetime string into a UTC-aware datetime."""
    text = str(raw or "").strip()
    if not text:
        return None
    dt = parse_datetime(text)
    if dt is not None:
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    d = parse_date(text)
    if d is not None:
        return datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=UTC)
    raise ValueError(
        f"Invalid {field_name} '{text}'. Use ISO-8601 format (e.g. 2027-01-15 or 2027-01-15T14:30:00Z)."
    )


class CustomContractInvoiceActionForm(ActionForm):
    """Optional inline parameters for manual bank-transfer invoice finance actions."""

    paid_at = forms.CharField(
        required=False,
        label="Paid At (UTC ISO)",
        widget=forms.TextInput(
            attrs={"placeholder": "YYYY-MM-DD or ISO-8601", "size": "20"}
        ),
    )
    transfer_reference = forms.CharField(
        required=False,
        max_length=128,
        label="Bank Transfer Ref",
        widget=forms.TextInput(attrs={"placeholder": "Wire / ACH ref", "size": "18"}),
    )
    action_note = forms.CharField(
        required=False,
        max_length=500,
        label="Note / Reason",
        widget=forms.TextInput(
            attrs={"placeholder": "Payment / revert / void note", "size": "24"}
        ),
    )


class ManagedCreditGrantActionForm(ActionForm):
    """Parameters for granting ManagedCreditAccount wallet credits from Django Admin."""

    grant_amount_usd = forms.CharField(
        required=False,
        label="Grant USD",
        widget=forms.TextInput(attrs={"placeholder": "e.g. 5000.00", "size": "12"}),
    )
    grant_bucket = forms.ChoiceField(
        required=False,
        label="Bucket",
        choices=(
            ("commit", "Commit (Contract)"),
            ("promo", "Promo"),
            ("topup", "Top-Up (Purchased)"),
        ),
        initial="commit",
    )
    grant_expires_at = forms.CharField(
        required=False,
        label="Expires At (UTC ISO)",
        widget=forms.TextInput(
            attrs={"placeholder": "Optional YYYY-MM-DD", "size": "18"}
        ),
    )
    grant_note = forms.CharField(
        required=False,
        max_length=500,
        label="Note",
        widget=forms.TextInput(
            attrs={"placeholder": "Reason / contract ref", "size": "24"}
        ),
    )


class CreditGrantForm(forms.Form):
    """A credit for one or more organizations. All of it is asked for."""

    amount_usd = forms.DecimalField(
        label="Amount (USD)",
        min_value=Decimal("0.01"),
        max_value=Decimal("100000"),
        decimal_places=2,
    )
    reason = forms.CharField(
        max_length=200,
        help_text="The customer can read it beside the credit.",
        widget=forms.TextInput(attrs={"size": "60"}),
    )
    expires_at = forms.DateField(
        label="Last day",
        help_text="The credit holds until the end of this day, UTC.",
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    # Sent twice, for example by a double click, it is one credit.
    request_id = forms.UUIDField(initial=uuid.uuid4, widget=forms.HiddenInput)

    def clean_reason(self) -> str:
        reason = " ".join(self.cleaned_data["reason"].split())
        if len(reason) < 5:
            raise forms.ValidationError("Say in some words what the credit is for.")
        return reason

    def clean_expires_at(self) -> datetime:
        day = self.cleaned_data["expires_at"]
        if day <= datetime.now(UTC).date():
            raise forms.ValidationError("The last day has to be in the future.")
        return datetime.combine(day, time(23, 59, 59), tzinfo=UTC)


def _has_finance_permission(request) -> bool:
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if not getattr(user, "is_active", False):
        return False
    return bool(
        getattr(user, "is_superuser", False)
        or user.has_perm(_FINANCE_ACTION_PERMISSION)
    )


@admin.register(ManagedCreditAccount)
class ManagedCreditAccountAdmin(admin.ModelAdmin):
    """Read-only view of Pricing V2 ManagedCreditAccount wallet balances with
    audited finance grant action (commit / promo / topup).
    """

    action_form = ManagedCreditGrantActionForm
    list_display = (
        "organization",
        "available_balance_display",
        "promo_balance_display",
        "commit_balance_display",
        "purchased_balance_display",
        "debt_display",
        "version",
        "gateway_acked_version",
        "gateway_push_state",
        "updated_at",
    )
    list_filter = ("gateway_push_state", "billing_path", "autoreload_enabled")
    search_fields = ("organization__name", "organization__id")
    readonly_fields = (
        "organization",
        "available_balance_display",
        "promo_balance_display",
        "commit_balance_display",
        "purchased_balance_display",
        "debt_display",
        "granted_total_micros",
        "settled_spend_micros",
        "platform_spend_micros",
        "promo_total_micros",
        "commit_total_micros",
        "purchased_total_micros",
        "promo_balance_micros",
        "commit_balance_micros",
        "purchased_balance_micros",
        "debt_micros",
        "entry_seq",
        "version",
        "gateway_acked_version",
        "gateway_push_state",
        "gateway_push_state_at",
        "billing_path",
        "funding",
        "billing_channel",
        "cutover_at",
        "last_credit_micros",
        "last_reconciled_at",
        "last_drift_micros",
        "last_upstream_drift_micros",
        "updated_at",
    )
    actions = ("action_grant_wallet_credits",)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        if not (
            _has_finance_permission(request) and self.has_change_permission(request)
        ):
            actions.pop("action_grant_wallet_credits", None)
        return actions

    @admin.display(description="Available Balance")
    def available_balance_display(self, obj: ManagedCreditAccount) -> str:
        avail = (
            obj.promo_balance_micros
            + obj.commit_balance_micros
            + obj.purchased_balance_micros
            - obj.debt_micros
        )
        return _format_micros_usd(avail)

    @admin.display(description="Promo Balance")
    def promo_balance_display(self, obj: ManagedCreditAccount) -> str:
        return _format_micros_usd(obj.promo_balance_micros)

    @admin.display(description="Commit Balance")
    def commit_balance_display(self, obj: ManagedCreditAccount) -> str:
        return _format_micros_usd(obj.commit_balance_micros)

    @admin.display(description="Top-Up (Purchased)")
    def purchased_balance_display(self, obj: ManagedCreditAccount) -> str:
        return _format_micros_usd(obj.purchased_balance_micros)

    @admin.display(description="Debt")
    def debt_display(self, obj: ManagedCreditAccount) -> str:
        return _format_micros_usd(obj.debt_micros)

    @admin.action(
        description="Grant wallet credits (commit / promo / topup)",
        permissions=("change",),
    )
    def action_grant_wallet_credits(self, request, queryset):
        if not (
            _has_finance_permission(request) and self.has_change_permission(request)
        ):
            raise PermissionDenied(
                "Finance approval permission (usage.approve_payment or superuser) is required."
            )

        raw_amount = str(request.POST.get("grant_amount_usd") or "").strip()
        bucket_name = str(request.POST.get("grant_bucket") or "commit").strip().lower()
        raw_expires = str(request.POST.get("grant_expires_at") or "").strip()
        note = str(request.POST.get("grant_note") or "").strip()

        if bucket_name not in ("promo", "commit", "topup"):
            self.message_user(
                request,
                f"Invalid bucket '{bucket_name}'. Choose promo, commit, or topup.",
                level=messages.ERROR,
            )
            return
        try:
            amount_usd = Decimal(raw_amount)
            if amount_usd <= Decimal("0"):
                raise InvalidOperation("Amount must be positive.")
        except (InvalidOperation, ValueError):
            self.message_user(
                request,
                "Enter a positive USD amount in 'Grant USD' before running this action.",
                level=messages.ERROR,
            )
            return
        try:
            expires_at = parse_optional_utc_datetime(
                raw_expires, field_name="grant_expires_at"
            )
        except ValueError as exc:
            self.message_user(request, str(exc), level=messages.ERROR)
            return
        if bucket_name == "topup" and expires_at is not None:
            self.message_user(
                request,
                "Top-up (purchased) credits cannot have an expires_at timestamp.",
                level=messages.ERROR,
            )
            return
        if not note:
            note = f"Django Admin {bucket_name} credit grant"

        from .services import managed_credits
        from .services.funding import Bucket

        amount_micros = int((amount_usd * _MICROS_PER_USD).to_integral_value())
        granted = 0
        failed = 0
        for account in queryset.select_related("organization"):
            org = account.organization
            idem_key = f"admin-{bucket_name}-{uuid.uuid4().hex[:16]}"
            try:
                if bucket_name == "topup":
                    managed_credits.adjust(
                        org,
                        amount_micros,
                        idempotency_key=idem_key,
                        reason=note,
                        actor=request.user,
                        bucket=Bucket.PURCHASED,
                    )
                else:
                    managed_credits.grant(
                        org,
                        amount_micros,
                        idempotency_key=idem_key,
                        actor=request.user,
                        note=note,
                        bucket=Bucket(bucket_name),
                        expires_at=expires_at,
                        staff_authorized=True,
                    )
                granted += 1
            except managed_credits.ManagedCreditError as exc:
                failed += 1
                self.message_user(
                    request,
                    f"{org.name}: refused — {exc}",
                    level=messages.ERROR,
                )

        logger.info(
            "admin_billing_action",
            action="action_grant_wallet_credits",
            actor_id=str(getattr(request.user, "pk", "")),
            actor_email=getattr(request.user, "email", ""),
            bucket=bucket_name,
            amount_usd=str(amount_usd),
            expires_at=expires_at.isoformat() if expires_at else None,
            granted=granted,
            failed=failed,
        )
        if granted:
            self.message_user(
                request,
                f"Granted ${amount_usd:,.2f} ({bucket_name}) to {granted} wallet account(s).",
                level=messages.SUCCESS,
            )


@admin.register(ManagedCreditEntry)
class ManagedCreditEntryAdmin(admin.ModelAdmin):
    """Immutable append-only audit log of ManagedCreditAccount ledger entries."""

    list_display = (
        "occurred_at",
        "organization",
        "kind",
        "amount_usd_display",
        "funded_promo_micros",
        "funded_commit_micros",
        "funded_purchased_micros",
        "funded_debt_micros",
        "expires_at",
        "idempotency_key",
    )
    list_filter = ("kind",)
    search_fields = ("organization__name", "idempotency_key", "request_id", "note")
    readonly_fields = tuple(f.name for f in ManagedCreditEntry._meta.fields)

    @admin.display(description="Amount (USD)")
    def amount_usd_display(self, obj: ManagedCreditEntry) -> str:
        return _format_micros_usd(obj.amount_micros)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
