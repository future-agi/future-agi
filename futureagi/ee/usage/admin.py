from decimal import Decimal
from typing import TYPE_CHECKING

import structlog
from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.template.response import TemplateResponse
from django.urls import path
from django.utils import timezone

from .admin_managed_credits import (  # noqa: F401 - registers ManagedCreditAccountAdmin
    CreditGrantForm,
    CustomContractInvoiceActionForm,
    ManagedCreditAccountAdmin,
    ManagedCreditEntryAdmin,
    parse_optional_utc_datetime,
)
from .models.custom_billing import (
    CREDIT_SCOPE_CHOICES,
    ContractInvoiceStatusChoices,
    ContractStatusChoices,
    CustomContractInvoice,
    OrganizationBillingContract,
    ScopedCreditGrant,
    ScopedCreditGrantCadenceChoices,
    ScopedCreditLedgerEntry,
    validate_eligible_categories,
)
from .models.retention_policy import OrganizationRetentionPolicy
from .models.usage import (
    APICallLog,
    APICallType,
    CreditBalance,
    Invoice,
    InvoiceLineItem,
    OrganizationBilling,
    OrganizationSubscription,
    PlanEntitlement,
    PlanPricing,
    Pricing,
    RateLimit,
    ResourceLimits,
    ResourceType,
    StripeProductMap,
    SubscriptionTier,
    UsageBudget,
    UsageEventLog,
    UsageSummary,
)

logger = structlog.get_logger(__name__)


if TYPE_CHECKING:
    _FinanceMixinBase = admin.ModelAdmin
else:
    _FinanceMixinBase = object


class _FinanceActionPermissionMixin(_FinanceMixinBase):
    """Gate money/credit/contract Django admin actions behind change permission
    plus explicit finance authority (superuser or ``usage.approve_payment``).

    View-only staff NEVER see these actions in the changelist dropdown and
    cannot invoke them directly.
    """

    finance_actions: tuple[str, ...] = ()

    def _has_finance_action_permission(self, request) -> bool:
        user = getattr(request, "user", None)
        if (
            not user
            or not getattr(user, "is_authenticated", False)
            or not getattr(user, "is_active", False)
        ):
            return False
        if not self.has_change_permission(request):
            return False
        return bool(
            getattr(user, "is_superuser", False)
            or user.has_perm("usage.approve_payment")
        )

    def _assert_finance_action_permission(self, request, action_name: str) -> None:
        if not self._has_finance_action_permission(request):
            user = getattr(request, "user", None)
            logger.warning(
                "admin_finance_action_denied",
                action=action_name,
                user_id=str(getattr(user, "pk", "")),
                user_email=getattr(user, "email", ""),
            )
            raise PermissionDenied(
                "Finance approval permission (superuser or usage.approve_payment) "
                "and model change permission are required to run this billing action."
            )

    def get_actions(self, request):
        actions = super().get_actions(request)
        if not self._has_finance_action_permission(request):
            for name in self.finance_actions:
                actions.pop(name, None)
        return actions


@admin.register(SubscriptionTier)
class SubscriptionTierAdmin(admin.ModelAdmin):
    list_display = ("name", "description", "stripe_price_id", "wallet_refill_amount")
    list_filter = ("name",)
    search_fields = ("name", "description")
    readonly_fields = ("created_at", "updated_at")


@admin.register(OrganizationSubscription)
class OrganizationSubscriptionAdmin(_FinanceActionPermissionMixin, admin.ModelAdmin):
    list_display = (
        "organization",
        "organization_id",
        "subscription_tier",
        "status",
        "wallet_balance",
        "next_renewal_date",
        "subscription_price",
    )
    list_filter = (
        "status",
        "subscription_tier",
        "auto_recharge_enabled",
        "organization_id",
    )
    search_fields = ("organization__name", "organization__display_name")
    # Nobody can tell later why an amount typed in here is there, and no invoice reads
    # it. ``action_issue_credit_grant`` is the way to give a credit.
    readonly_fields = ("wallet_balance", "created_at", "updated_at")
    actions = ("action_issue_credit_grant", "action_grant_startup_plan")
    finance_actions = ("action_issue_credit_grant", "action_grant_startup_plan")

    def get_actions(self, request):
        actions = super().get_actions(request)
        from .services.scoped_credits import scoped_credit_netting_available

        if not scoped_credit_netting_available():
            actions.pop("action_grant_startup_plan", None)
        return actions

    @admin.action(
        description="Issue a credit grant (reason and end date)",
        permissions=("change",),
    )
    def action_issue_credit_grant(self, request, queryset):
        """Asks for amount, reason and end on a page of its own, then gives the credit."""
        self._assert_finance_action_permission(request, "action_issue_credit_grant")
        from .services.staff_credits import CreditNotIssued, issue_credit

        form = CreditGrantForm(request.POST if "issue" in request.POST else None)
        if not form.is_valid():
            return TemplateResponse(
                request,
                "admin/usage/issue_credit_grant.html",
                {
                    **self.admin_site.each_context(request),
                    "title": "Issue a credit grant",
                    "opts": self.model._meta,
                    "form": form,
                    "subscriptions": queryset.select_related("organization"),
                    "action_checkbox_name": admin.helpers.ACTION_CHECKBOX_NAME,
                },
            )
        said = form.cleaned_data
        issued = 0
        for sub in queryset.select_related("organization"):
            try:
                credit = issue_credit(
                    sub,
                    amount_usd=said["amount_usd"],
                    reason=said["reason"],
                    expires_at=said["expires_at"],
                    request_id=str(said["request_id"]),
                    actor=request.user,
                )
            except CreditNotIssued as exc:
                self.message_user(
                    request, f"{sub.organization.name}: {exc}", level=messages.ERROR
                )
                continue
            if credit.is_new:
                self.log_change(request, sub, credit.record)
                issued += 1
            if credit.is_other:
                self.message_user(
                    request,
                    f"{sub.organization.name}: nothing new was given. This request has "
                    f"given before: {credit.record}. Open this page anew for another "
                    f"credit.",
                    messages.WARNING,
                )
                continue
            self.message_user(
                request, f"{sub.organization.name}: {credit.record}", messages.SUCCESS
            )
        logger.info(
            "admin_billing_action",
            action="action_issue_credit_grant",
            actor_id=str(request.user.pk),
            amount_usd=str(said["amount_usd"]),
            expires_at=said["expires_at"].isoformat(),
            request_id=str(said["request_id"]),
            count=issued,
        )
        return None

    @admin.action(
        description="Grant Startup Plan (monthly credits)",
        permissions=("change",),
    )
    def action_grant_startup_plan(self, request, queryset):
        self._assert_finance_action_permission(request, "action_grant_startup_plan")
        from .services.scoped_credits import (
            apply_startup_plan_preset,
            scoped_credit_netting_available,
            startup_credit_label,
        )

        if not scoped_credit_netting_available():
            self.message_user(
                request,
                "Startup Plan grants are only available on Cloud deployments with scoped-credit netting enabled.",
                level=messages.ERROR,
            )
            return

        enrolled = 0
        organizations = []
        paid_sub_orgs: list[str] = []
        for sub in queryset.select_related("organization"):
            res = apply_startup_plan_preset(sub.organization, actor=request.user)
            if res.get("applied", True):
                enrolled += 1
                organizations.append(sub.organization)
            else:
                paid_sub_orgs.append(
                    f"{sub.organization.name} ({res.get('active_stripe_subscription_id', '')})"
                )
        logger.info(
            "admin_billing_action",
            action="action_grant_startup_plan",
            actor_id=str(getattr(request.user, "pk", "")),
            actor_email=getattr(request.user, "email", ""),
            count=enrolled,
            skipped_paid_subscriptions=len(paid_sub_orgs),
        )
        self.message_user(
            request,
            f"Granted Startup Plan ({startup_credit_label()}) to {enrolled} organization(s).",
            level=messages.SUCCESS,
        )
        _say_what_does_not_count(self, request, organizations)
        if paid_sub_orgs:
            self.message_user(
                request,
                "Skipped organization(s) with an active paid Stripe subscription "
                "(not canceled, plan unchanged); cancel or migrate the paid "
                f"subscription first: {', '.join(paid_sub_orgs)}",
                level=messages.WARNING,
            )

    def organization_id(self, obj):
        return obj.organization.id if obj.organization else "-"

    organization_id.short_description = "Organization ID"
    organization_id.admin_order_field = "organization__id"

    fieldsets = (
        (
            "Organization Info",
            {"fields": ("organization", "subscription_tier", "status")},
        ),
        (
            "Subscription Details",
            {
                "fields": (
                    "subscription_price",
                    "next_renewal_date",
                    "subscription_future_tier",
                    "subscription_future_start_date",
                    "subscription_future_price",
                )
            },
        ),
        (
            "Wallet Management",
            {
                "fields": (
                    "wallet_balance",
                    "wallet_refill_amount",
                    "auto_recharge_enabled",
                    "auto_recharge_amount",
                    "auto_recharge_threshold",
                )
            },
        ),
        (
            "Stripe Integration",
            {
                "fields": (
                    "stripe_customer_id_test",
                    "stripe_customer_id_live",
                    "payment_method_id",
                    "custom_subscription_id",
                )
            },
        ),
        (
            "Development",
            {"fields": ("last_refill_date", "last_refill_amount")},
        ),
        (
            "Timestamps",
            {"fields": ("created_at", "updated_at"), "classes": ("collapse",)},
        ),
    )


@admin.register(APICallType)
class APICallTypeAdmin(admin.ModelAdmin):
    list_display = ("name", "description", "id")
    search_fields = ("name", "description", "id")
    readonly_fields = ("created_at", "updated_at")

    # Deleting an API call type cascades into usage history rows.
    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions


@admin.register(Pricing)
class PricingAdmin(admin.ModelAdmin):
    list_display = (
        "api_call_type",
        "organization",
        "organization_id",
        "price_per_call",
    )
    list_filter = ("api_call_type", "organization")
    search_fields = ("api_call_type__name", "organization__name")
    readonly_fields = ("created_at", "updated_at")

    def organization_id(self, obj):
        return obj.organization.id if obj.organization else "-"

    organization_id.short_description = "Organization ID"
    organization_id.admin_order_field = "organization__id"


@admin.register(ResourceType)
class ResourceTypeAdmin(admin.ModelAdmin):
    list_display = ("name", "description", "id")
    search_fields = ("name", "description", "id")
    readonly_fields = ("created_at", "updated_at")


@admin.register(ResourceLimits)
class ResourceLimitsAdmin(admin.ModelAdmin):
    list_display = (
        "subscription_tier",
        "resource_type",
        "organization",
        "organization_id",
        "has_access",
        "limit",
    )
    list_filter = (
        "subscription_tier",
        "resource_type",
        "has_access",
        "organization",
        "organization_id",
    )
    search_fields = (
        "subscription_tier__name",
        "resource_type__name",
        "organization__name",
    )
    readonly_fields = ("created_at", "updated_at")

    def organization_id(self, obj):
        return obj.organization.id if obj.organization else "-"

    organization_id.short_description = "Organization ID"
    organization_id.admin_order_field = "organization__id"


@admin.register(RateLimit)
class RateLimitAdmin(admin.ModelAdmin):
    list_display = (
        "api_call_type",
        "subscription_tier",
        "organization",
        "organization_id",
        "minute_limit",
        "hour_limit",
        "day_limit",
        "month_limit",
    )
    list_filter = ("api_call_type", "subscription_tier", "organization")
    search_fields = (
        "api_call_type__name",
        "subscription_tier__name",
        "organization__name",
    )
    readonly_fields = ("created_at", "updated_at")

    def organization_id(self, obj):
        return obj.organization.id if obj.organization else "-"

    organization_id.short_description = "Organization ID"
    organization_id.admin_order_field = "organization__id"

    fieldsets = (
        (
            "Rate Limit Configuration",
            {"fields": ("api_call_type", "subscription_tier", "organization")},
        ),
        (
            "Limits",
            {"fields": ("minute_limit", "hour_limit", "day_limit", "month_limit")},
        ),
        (
            "Timestamps",
            {"fields": ("created_at", "updated_at"), "classes": ("collapse",)},
        ),
    )


@admin.register(OrganizationBilling)
class OrganizationBillingAdmin(admin.ModelAdmin):
    list_display = (
        "organization",
        "organization_id",
        "billing_contact_name",
        "billing_contact_email",
        "company",
        "city",
        "country",
    )
    list_filter = ("country", "state")
    search_fields = (
        "organization__name",
        "organization__display_name",
        "billing_contact_name",
        "billing_contact_email",
        "company",
    )
    readonly_fields = ("created_at", "updated_at")

    def organization_id(self, obj):
        return obj.organization.id if obj.organization else "-"

    organization_id.short_description = "Organization ID"
    organization_id.admin_order_field = "organization__id"

    fieldsets = (
        ("Organization", {"fields": ("organization",)}),
        (
            "Contact Information",
            {"fields": ("billing_contact_name", "billing_contact_email", "company")},
        ),
        (
            "Address",
            {
                "fields": (
                    "billing_address1",
                    "billing_address2",
                    "city",
                    "state",
                    "country",
                    "postal_code",
                )
            },
        ),
        ("Tax Information", {"fields": ("tax_id",)}),
        (
            "Timestamps",
            {"fields": ("created_at", "updated_at"), "classes": ("collapse",)},
        ),
    )


@admin.register(APICallLog)
class APICallLogAdmin(admin.ModelAdmin):
    list_display = (
        "log_id",
        "organization",
        "organization_id",
        "user",
        "api_call_type",
        "cost",
        "deducted_cost",
        "status",
        "created_at",
    )
    list_filter = ("status", "api_call_type", "organization", "created_at")
    search_fields = (
        "organization__name",
        "organization__display_name",
        "user__email",
        "api_call_type__name",
        "reference_id",
    )
    readonly_fields = ("log_id", "created_at", "updated_at")

    def organization_id(self, obj):
        return obj.organization.id if obj.organization else "-"

    organization_id.short_description = "Organization ID"
    organization_id.admin_order_field = "organization__id"

    fieldsets = (
        (
            "Basic Information",
            {"fields": ("log_id", "organization", "user", "api_call_type")},
        ),
        ("Cost & Status", {"fields": ("cost", "deducted_cost", "status")}),
        (
            "Reference & Configuration",
            {"fields": ("refund_parent_id", "reference_id", "config")},
        ),
        ("Token Information", {"fields": ("input_token_count",)}),
        ("Source Information", {"fields": ("source", "source_id")}),
        (
            "Timestamps",
            {"fields": ("created_at", "updated_at"), "classes": ("collapse",)},
        ),
    )
    date_hierarchy = "created_at"

    # Usage log rows are historical billing records and cannot be deleted via admin.
    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions


# ── NEW BILLING MODELS (Phase 1-6a) ────────────────────────────────────────


class FeatureCategoryFilter(admin.SimpleListFilter):
    title = "Feature Category"
    parameter_name = "feature_category"

    def lookups(self, request, model_admin):
        return [
            ("resource_limits", "Resource Limits"),
            ("boolean_features", "Boolean Features"),
            ("free_allowances", "Free Allowances"),
            ("rate_limits", "Rate Limits"),
            ("retention", "Retention"),
            ("gateway", "Gateway Limits"),
        ]

    def queryset(self, request, queryset):
        from django.db.models import Q

        val = self.value()
        if val == "boolean_features":
            return queryset.filter(feature__startswith="has_")
        if val == "free_allowances":
            return queryset.filter(feature__startswith="free_")
        if val == "retention":
            return queryset.filter(feature__startswith="retention_")
        if val == "rate_limits":
            return queryset.filter(feature__contains="_rate_")
        if val == "gateway":
            return queryset.filter(
                Q(feature__startswith="gateway_") | Q(feature="max_concurrency")
            )
        if val == "resource_limits":
            return queryset.exclude(
                Q(feature__startswith="has_")
                | Q(feature__startswith="free_")
                | Q(feature__startswith="retention_")
                | Q(feature__contains="_rate_")
                | Q(feature__startswith="gateway_")
                | Q(feature="max_concurrency")
            )
        return queryset


RETENTION_FEATURE_PREFIX = "retention_"
RETENTION_ENFORCEMENT_MODULE = "ee.cloud.tasks.retention"
RETENTION_UNENFORCED_MESSAGE = (
    "Retention windows are not enforced in this build: automatic retention "
    "deletion needs the private ee.cloud package (ee-billing-v2 mounted at "
    "futureagi/ee/cloud). Saving a retention_* entitlement here would not "
    "delete any data."
)


def retention_enforcement_available() -> bool:
    """Whether this build ships the worker that deletes data past retention."""
    from tfc.ee_loader import has_ee

    return has_ee(RETENTION_ENFORCEMENT_MODULE)


# Rows that are notes of the billing service and no right of anybody: the steps of a plan
# move, with a customer's "no" and what was charged, and what was asked of Stripe.
BILLING_NOTE_PREFIXES = ("plan_move:", "new_products_item:")


class PlanEntitlementAdminForm(forms.ModelForm):
    class Meta:
        model = PlanEntitlement
        fields = "__all__"

    def clean(self):
        cleaned = super().clean() or self.cleaned_data
        feature = (cleaned.get("feature") or "").strip()
        if feature.startswith(BILLING_NOTE_PREFIXES):
            raise forms.ValidationError("This is a note of the billing service.")
        if (
            feature.startswith(RETENTION_FEATURE_PREFIX)
            and not retention_enforcement_available()
        ):
            raise forms.ValidationError(RETENTION_UNENFORCED_MESSAGE)
        return cleaned


class OrganizationRetentionPolicyAdminForm(forms.ModelForm):
    """Refuse retention policy saves in admin when the cloud deletion worker is absent."""

    class Meta:
        model = OrganizationRetentionPolicy
        fields = "__all__"
        help_texts = {
            "retention_days": (
                "On Cloud, days for gateway logs that are shorter than the plan or the "
                "contract delete nothing: the row is there for the log storage mode. "
                "To shorten the time of gateway logs, set retention_days.gateway_logs "
                "in the contract's extra limits, or, without a contract, add a plan "
                "entitlement retention_gateway_logs_days (plan: custom)."
            )
        }

    def clean(self):
        cleaned = super().clean() or self.cleaned_data
        if not retention_enforcement_available():
            raise forms.ValidationError(RETENTION_UNENFORCED_MESSAGE)
        return cleaned


@admin.register(PlanEntitlement)
class PlanEntitlementAdmin(admin.ModelAdmin):
    form = PlanEntitlementAdminForm
    list_display = (
        "feature",
        "plan",
        "value_int",
        "value_bool",
        "entitlement_type",
        "created_at",
    )
    list_filter = ("plan", FeatureCategoryFilter, "organization")
    search_fields = ("feature", "organization__name", "organization__display_name")
    readonly_fields = ("created_at", "updated_at")
    list_per_page = 50

    fieldsets = (
        (
            "Entitlement",
            {
                "fields": ("feature", "plan"),
            },
        ),
        (
            "Value",
            {
                "fields": ("value_int", "value_bool"),
                "description": (
                    "Set value_int for numeric limits (-1 = unlimited). "
                    "Set value_bool for feature toggles. Only one should be non-null."
                ),
            },
        ),
        (
            "Override",
            {
                "fields": ("organization",),
                "description": "Leave blank for plan default. Select an org to create a per-org override.",
            },
        ),
        (
            "Timestamps",
            {
                "fields": ("created_at", "updated_at"),
                "classes": ("collapse",),
            },
        ),
    )

    def get_queryset(self, request):
        # This one is no override: it says whether the organization was there before
        # Pricing V2. Without it a new one would be taken for one of those.
        rows = (
            super().get_queryset(request).exclude(feature="existed_before_pricing_v2")
        )
        for prefix in BILLING_NOTE_PREFIXES:
            rows = rows.exclude(feature__startswith=prefix)
        return rows

    @admin.display(description="Type", ordering="organization")
    def entitlement_type(self, obj):
        if obj.organization:
            return f"Override: {obj.organization.name}"
        return "Plan Default"

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if obj.organization_id:
            try:
                from ee.usage.services.entitlements import Entitlements

                Entitlements.invalidate_cache(str(obj.organization_id), obj.feature)
            except ImportError:
                pass

    def delete_model(self, request, obj):
        org_id = str(obj.organization_id) if obj.organization_id else None
        feature = obj.feature
        super().delete_model(request, obj)
        if org_id:
            try:
                from ee.usage.services.entitlements import Entitlements

                Entitlements.invalidate_cache(org_id, feature)
            except ImportError:
                pass

    def delete_queryset(self, request, queryset):
        for obj in queryset.filter(organization_id__isnull=False):
            try:
                from ee.usage.services.entitlements import Entitlements

                Entitlements.invalidate_cache(str(obj.organization_id), obj.feature)
            except ImportError:
                pass
        super().delete_queryset(request, queryset)


@admin.register(PlanPricing)
class PlanPricingAdmin(admin.ModelAdmin):
    list_display = (
        "dimension",
        "tier_start",
        "tier_end",
        "price_per_unit",
        "display_unit",
        "organization",
    )
    list_filter = ("dimension", "organization")
    search_fields = ("dimension", "organization__name")
    readonly_fields = ("created_at", "updated_at")
    ordering = ("dimension", "tier_start")


@admin.register(CreditBalance)
class CreditBalanceAdmin(admin.ModelAdmin):
    """LEGACY (Pre-Pricing V2 only): Pricing V2 organizations use
    ManagedCreditAccount (wallet) and ScopedCreditGrant instead of CreditBalance.
    """

    legacy_notice = (
        "LEGACY (Pre-Pricing V2 only): Pricing V2 ignores CreditBalance. "
        "Use Managed Credit Accounts (wallet commit/promo/topup) or Scoped Credit Grants."
    )
    list_display = (
        "organization",
        "credit_type",
        "original_amount",
        "remaining_amount",
        "expires_at",
        "legacy_status_label",
        "created_at",
    )
    list_filter = ("credit_type", "organization")
    search_fields = ("organization__name", "description")
    readonly_fields = ("created_at", "updated_at")

    @admin.display(description="Billing System")
    def legacy_status_label(self, obj):
        return "LEGACY (Pre-V2 Only)"

    def changelist_view(self, request, extra_context=None):
        self.message_user(request, self.legacy_notice, level=messages.WARNING)
        return super().changelist_view(request, extra_context=extra_context)

    def change_view(self, request, object_id, form_url="", extra_context=None):
        self.message_user(request, self.legacy_notice, level=messages.WARNING)
        return super().change_view(
            request, object_id, form_url=form_url, extra_context=extra_context
        )


@admin.register(UsageSummary)
class UsageSummaryAdmin(admin.ModelAdmin):
    list_display = (
        "organization",
        "dimension",
        "period",
        "total_usage",
        "total_usage_raw",
        "last_flushed_at",
    )
    list_filter = ("dimension", "period")
    search_fields = ("organization__name",)
    readonly_fields = ("created_at", "updated_at")

    def get_readonly_fields(self, request, obj=None):
        fields = list(super().get_readonly_fields(request, obj))
        from ee.usage.services.retention_policy import (
            _retention_deletion_worker_available,
        )

        if not _retention_deletion_worker_available():
            for fname in ("retention_days", "pending_days", "pending_effective_at"):
                if fname not in fields:
                    fields.append(fname)
        return tuple(fields)

    def has_add_permission(self, request):
        from ee.usage.services.retention_policy import (
            _retention_deletion_worker_available,
        )

        if not _retention_deletion_worker_available():
            return False
        return super().has_add_permission(request)


@admin.register(UsageEventLog)
class UsageEventLogAdmin(admin.ModelAdmin):
    list_display = (
        "event_id",
        "organization",
        "event_type",
        "dimension",
        "amount_raw",
        "period",
        "timestamp",
        "status",
    )
    list_filter = ("event_type", "dimension", "status", "period")
    search_fields = ("organization__name", "event_type")
    readonly_fields = ("event_id", "created_at")
    date_hierarchy = "timestamp"
    list_per_page = 100


@admin.register(Invoice)
class InvoiceAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "organization",
        "period_start",
        "period_end",
        "plan",
        "total",
        "status",
        "created_at",
    )
    list_filter = ("status", "plan")
    search_fields = ("organization__name", "stripe_invoice_id")
    readonly_fields = ("id", "created_at", "updated_at")
    date_hierarchy = "period_start"


@admin.register(InvoiceLineItem)
class InvoiceLineItemAdmin(admin.ModelAdmin):
    list_display = (
        "invoice",
        "line_type",
        "dimension",
        "description",
        "quantity",
        "amount",
    )
    list_filter = ("line_type", "dimension")
    readonly_fields = ("created_at", "updated_at")


def _settle_budget_pauses(model_admin, request, changed) -> None:
    """End each pause that no limit holds any more, once the change is stored.

    ``changed`` maps ``(organization id, scope)`` to whether a limit was changed
    or removed there, and not only a notice. Nothing pauses without ``ee.cloud``.
    """
    from django.db import transaction

    try:
        from ee.cloud.billing.budget_enforcement import settle_budget_flags
    except ModuleNotFoundError as exc:
        if not exc.name or not (
            exc.name == "ee.cloud" or exc.name.startswith("ee.cloud.")
        ):
            raise
        return

    def settle():
        for (org_id, scope), limit_changed in changed.items():
            try:
                settle_budget_flags(org_id, scope, limit_changed=limit_changed)
            except Exception:
                logger.exception("budget_flags_settle_failed", org_id=org_id)
                model_admin.message_user(
                    request,
                    f"The change is saved, but a pause of {scope} for organization "
                    f"{org_id} may still be on. Save a budget of that kind to end it.",
                    level=messages.ERROR,
                )

    transaction.on_commit(settle)


@admin.register(UsageBudget)
class UsageBudgetAdmin(admin.ModelAdmin):
    list_display = (
        "organization",
        "name",
        "scope",
        "threshold_value",
        "action",
        "is_active",
        "last_triggered_at",
    )
    list_filter = ("action", "is_active", "scope")
    search_fields = ("organization__name", "name")
    readonly_fields = (
        "created_at",
        "updated_at",
        "last_triggered_at",
        "last_triggered_period",
    )

    def delete_queryset(self, request, queryset):
        # The rows go for good, so the regular check finds nothing to start from.
        removed: dict[tuple[str, str], bool] = {}
        for org_id, scope, action in queryset.values_list(
            "organization_id", "scope", "action"
        ):
            key = (str(org_id), scope)
            removed[key] = removed.get(key, False) or action == "pause"
        super().delete_queryset(request, queryset)
        _settle_budget_pauses(self, request, removed)


@admin.register(StripeProductMap)
class StripeProductMapAdmin(admin.ModelAdmin):
    list_display = ("key", "stripe_product_id", "stripe_price_id", "is_active")
    list_filter = ("is_active",)
    list_editable = ("stripe_price_id", "is_active")
    search_fields = ("key", "stripe_product_id", "stripe_price_id")


# ── Custom Pricing Admin Page ──────────────────────────────────────────────


class ScopedCreditGrantAdminForm(forms.ModelForm):
    """Multi-checkbox form for eligible_categories so ops never hand-types JSON."""

    eligible_categories = forms.MultipleChoiceField(
        choices=CREDIT_SCOPE_CHOICES,
        widget=forms.CheckboxSelectMultiple,
        required=True,
        help_text="Select which product categories this monthly credit grant may cover.",
    )

    class Meta:
        model = ScopedCreditGrant
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "grant_cadence" in self.fields:
            self.fields["grant_cadence"].required = False
            if not self.initial.get("grant_cadence"):
                self.initial["grant_cadence"] = ScopedCreditGrantCadenceChoices.MONTHLY
        if self.instance and self.instance.pk:
            self.initial["eligible_categories"] = list(
                self.instance.eligible_categories or []
            )
        elif not self.is_bound and not self.initial.get("eligible_categories"):
            self.initial["eligible_categories"] = ["observe", "evaluate"]

    def clean_grant_cadence(self):
        return (
            self.cleaned_data.get("grant_cadence")
            or ScopedCreditGrantCadenceChoices.MONTHLY
        )

    def clean_eligible_categories(self):
        return validate_eligible_categories(
            self.cleaned_data.get("eligible_categories") or []
        )


class ScopedCreditGrantInline(admin.StackedInline):
    model = ScopedCreditGrant
    form = ScopedCreditGrantAdminForm
    extra = 0
    fields = (
        "name",
        "eligible_categories",
        (
            "grant_cadence",
            "monthly_amount_usd",
            "remaining_balance_usd",
            "rollover_unused",
        ),
        ("total_months", "months_granted", "active"),
        ("starts_at", "expires_at", "next_refill_at", "last_refilled_at"),
    )
    readonly_fields = ("remaining_balance_usd", "months_granted", "last_refilled_at")


class CustomContractInvoiceInline(admin.TabularInline):
    model = CustomContractInvoice
    extra = 0
    fields = (
        "invoice_number",
        "po_number",
        "amount_usd",
        "billing_cadence",
        "payment_rail",
        "status",
        "due_date",
        "bank_transfer_reference",
        "stripe_invoice_id",
        "paid_at",
    )
    readonly_fields = ("status", "paid_at")


class ScopedCreditLedgerEntryInline(admin.TabularInline):
    model = ScopedCreditLedgerEntry
    extra = 0
    can_delete = False
    fields = (
        "created_at",
        "entry_type",
        "category",
        "amount_usd",
        "balance_after_usd",
        "idempotency_key",
        "reference_id",
        "actor",
    )
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


def _sync_contract_entitlements_bulk(orgs_or_contracts) -> dict[str, int]:
    """Sync V2 contract entitlements/retention overrides after bulk contract changes.

    Calls ``ee.cloud.billing.entitlements_v2.sync_contract_entitlements_bulk``
    when the cloud overlay is installed; on self-hosted/OSS builds without
    ``ee.cloud``, falls back to invalidating local entitlement caches.
    """
    items = list(orgs_or_contracts)
    if not items:
        return {"synced": 0, "errors": 0, "org_count": 0}
    try:
        from ee.cloud.billing.entitlements_v2 import sync_contract_entitlements_bulk
    except ModuleNotFoundError as exc:
        if not exc.name or not (
            exc.name == "ee.cloud" or exc.name.startswith("ee.cloud.")
        ):
            raise
        sync_contract_entitlements_bulk = None

    if callable(sync_contract_entitlements_bulk):
        raw_stats = sync_contract_entitlements_bulk(items) or {}
        return {
            "synced": int(raw_stats.get("synced", 0)),
            "errors": int(raw_stats.get("errors", 0)),
            "org_count": int(raw_stats.get("org_count", 0)),
        }

    from .services.entitlements import Entitlements

    seen: set[str] = set()
    for item in items:
        org_id = (
            item.strip()
            if isinstance(item, str)
            else str(
                getattr(item, "organization_id", None)
                or getattr(item, "id", getattr(item, "pk", ""))
                or ""
            ).strip()
        )
        if org_id and org_id not in seen:
            seen.add(org_id)
            Entitlements.invalidate_cache(org_id)
    return {"synced": len(seen), "errors": 0, "org_count": len(seen)}


def _bulk_update_contracts_status(
    queryset,
    *,
    status: str,
    updated_by,
    updated_at,
) -> int:
    """Update contract statuses in bulk AND sync V2 entitlements / retention TTLs.

    Django's ``queryset.update()`` bypasses ``post_save`` signals, so Cloud
    deployments delegate to ``bulk_update_contracts_and_sync`` while
    self-hosted/OSS builds update and invalidate local entitlement caches.
    """
    try:
        from ee.cloud.billing.entitlements_v2 import bulk_update_contracts_and_sync
    except ModuleNotFoundError as exc:
        if not exc.name or not (
            exc.name == "ee.cloud" or exc.name.startswith("ee.cloud.")
        ):
            raise
        bulk_update_contracts_and_sync = None

    if callable(bulk_update_contracts_and_sync):
        stats = bulk_update_contracts_and_sync(
            queryset,
            status=status,
            updated_by=updated_by,
            updated_at=updated_at,
        )
        return int(stats.get("updated", 0))

    org_ids = list(queryset.values_list("organization_id", flat=True).distinct())
    updated = int(
        queryset.update(
            status=status,
            updated_by=updated_by,
            updated_at=updated_at,
        )
        or 0
    )
    if org_ids:
        from .services.entitlements import Entitlements

        for org_id in org_ids:
            if org_id:
                Entitlements.invalidate_cache(str(org_id))
    return updated


COUNT_CONTRACT = "This contract is right: count it and invoice it from now on"
TAKE_BACK_CONTRACT = "Do not count this contract yet (while nothing was invoiced)"
# Saving one of these reads like a decision about the contract. It is none.
_BILLING_FIELDS = frozenset(
    {
        "plan_key",
        "billing_cadence",
        "billing_cycle_months",
        "contract_price_usd",
        "contract_start_date",
        "contract_end_date",
        "next_invoice_date",
    }
)


def _contracts_from_before():
    """The part of the Cloud billing package that knows which contracts from before
    Pricing V2 count; None where it is not installed."""
    try:
        from ee.cloud.billing import existing_companies
    except ImportError as exc:
        if not exc.name or not (
            exc.name == "ee.cloud" or exc.name.startswith("ee.cloud.")
        ):
            raise
        return None
    return existing_companies if hasattr(existing_companies, "count_contract") else None


def _say_what_does_not_count(model_admin, request, organizations) -> None:
    """After staff has saved something about contracts from before Pricing V2 that
    nobody has said to count."""
    companies = _contracts_from_before()
    if companies is None:
        return
    waiting = [
        str(organization.name)
        for organization in organizations
        if companies.contract_is_undecided(str(organization.pk))
    ]
    if waiting:
        model_admin.message_user(
            request,
            f"Saved, but this contract does not count yet: {', '.join(waiting)}. It was "
            "there before Pricing V2, so it changes nothing for the organization and is "
            "not invoiced. When it is right, select it in the list of contracts and "
            f"choose “{COUNT_CONTRACT}”.",
            level=messages.WARNING,
        )


@admin.register(OrganizationBillingContract)
class OrganizationBillingContractAdmin(_FinanceActionPermissionMixin, admin.ModelAdmin):
    list_display = (
        "organization",
        "plan_display_name",
        "plan_key",
        "billing_cadence",
        "contract_price_usd",
        "payment_rail",
        "status",
        "counts_for_billing",
        "active_scoped_credits_usd",
        "next_invoice_date",
    )
    list_filter = (
        "plan_key",
        "billing_cadence",
        "payment_rail",
        "status",
        "allow_self_serve_addons",
        "allow_plan_change",
    )
    search_fields = (
        "organization__name",
        "plan_display_name",
        "stripe_subscription_id",
    )
    readonly_fields = (
        "status",
        "counts_for_billing",
        "created_at",
        "updated_at",
        "updated_by",
    )
    inlines = (ScopedCreditGrantInline, CustomContractInvoiceInline)
    actions = (
        "action_apply_startup_preset",
        "action_refill_scoped_credits",
        "action_pause_contracts",
        "action_activate_contracts",
        "action_count_contracts",
        "action_take_back_contracts",
    )
    finance_actions = (
        "action_apply_startup_preset",
        "action_refill_scoped_credits",
        "action_pause_contracts",
        "action_activate_contracts",
        "action_count_contracts",
        "action_take_back_contracts",
    )

    fieldsets = (
        (
            "Plan & Customer Display",
            {
                "fields": (
                    "organization",
                    "plan_key",
                    "plan_display_name",
                    "status",
                    "counts_for_billing",
                )
            },
        ),
        (
            "Pricing & Cadence (1 / 3 / 6 / 12 mo)",
            {
                "fields": (
                    "billing_cadence",
                    "billing_cycle_months",
                    "contract_price_usd",
                    "contract_start_date",
                    "contract_end_date",
                    "next_invoice_date",
                )
            },
        ),
        (
            "Payment Rail (Stripe / Bank Transfer)",
            {
                "fields": (
                    "payment_rail",
                    "stripe_customer_id",
                    "stripe_subscription_id",
                    "bank_account_note",
                    "wire_instructions",
                    "included_wallet_commit_usd",
                )
            },
        ),
        (
            "Custom Limits & Self-Serve Permissions",
            {
                "fields": (
                    "sandbox_concurrency_limit",
                    "max_gpus_limit",
                    "observe_retention_days",
                    "memory_gb_included",
                    "mcp_calls_included",
                    "workspaces_limit",
                    "hard_spend_cap_usd",
                    "extra_limits",
                    "allow_self_serve_addons",
                    "allow_plan_change",
                )
            },
        ),
        (
            "Internal Notes & Audit",
            {
                "fields": (
                    "internal_notes",
                    "updated_by",
                    "created_at",
                    "updated_at",
                )
            },
        ),
    )

    @admin.display(description="Counts for billing")
    def counts_for_billing(self, obj):
        companies = _contracts_from_before()
        if companies is None or obj is None or not obj.organization_id:
            return "-"
        org_id = str(obj.organization_id)
        if companies.contract_is_undecided(org_id):
            return "Not yet: it was there before Pricing V2"
        since = companies.contract_counts_since(org_id)
        return f"Yes, since {since:%d %b %Y}" if since else "Yes"

    @admin.display(description="Active Scoped Credits ($)")
    def active_scoped_credits_usd(self, obj):
        now = timezone.now()
        total = sum(
            (
                g.remaining_balance_usd
                for g in obj.credit_grants.filter(active=True)
                if g.is_active_at(now)
            ),
            Decimal("0.00"),
        )
        return f"${total:,.2f}"

    def save_model(self, request, obj, form, change):
        obj.updated_by = request.user
        if not change:
            # New contracts created via Django admin always start pending payment
            # and must be explicitly activated via audited finance action or invoice.
            obj.status = ContractStatusChoices.PENDING_PAYMENT
        elif not self._has_finance_action_permission(request) and obj.pk:
            existing_status = (
                OrganizationBillingContract.objects.filter(pk=obj.pk)
                .values_list("status", flat=True)
                .first()
            )
            if existing_status is not None:
                obj.status = existing_status
        super().save_model(request, obj, form, change)
        if change and _BILLING_FIELDS & set(getattr(form, "changed_data", ())):
            _say_what_does_not_count(self, request, [obj.organization])
        if change and "hard_spend_cap_usd" in getattr(form, "changed_data", ()):
            _settle_budget_pauses(
                self, request, {(str(obj.organization_id), "total_spend"): True}
            )

    def delete_queryset(self, request, queryset):
        org_ids = list(queryset.values_list("organization_id", flat=True))
        super().delete_queryset(request, queryset)
        _settle_budget_pauses(
            self, request, {(str(org_id), "total_spend"): True for org_id in org_ids}
        )

    def save_formset(self, request, form, formset, change):
        from django.db import transaction

        can_approve = self._has_finance_action_permission(request)
        changed_by_pk: dict[int, list[str]] = {}
        for subform in getattr(formset, "forms", ()):
            if getattr(subform, "instance", None) is not None and subform.instance.pk:
                changed_by_pk[subform.instance.pk] = list(
                    getattr(subform, "changed_data", ())
                )
        instances = formset.save(commit=False)
        for inst in instances:
            if hasattr(inst, "organization_id") and not inst.organization_id:
                inst.organization = form.instance.organization
            if isinstance(inst, ScopedCreditGrant):
                if not inst.created_by_id:
                    inst.created_by = request.user
                if inst.pk:
                    concrete_names = {
                        f.name
                        for f in ScopedCreditGrant._meta.concrete_fields
                        if f.name not in ("id", "remaining_balance_usd")
                    }
                    fields_to_update = [
                        f for f in changed_by_pk.get(inst.pk, []) if f in concrete_names
                    ]
                    with transaction.atomic():
                        locked = ScopedCreditGrant.objects.select_for_update().get(
                            pk=inst.pk
                        )
                        for fname in fields_to_update:
                            setattr(locked, fname, getattr(inst, fname))
                        if fields_to_update:
                            locked.save(update_fields=[*fields_to_update, "updated_at"])
                        inst.remaining_balance_usd = locked.remaining_balance_usd
                    continue
            if isinstance(inst, CustomContractInvoice):
                inst.organization = form.instance.organization
                if not inst.recorded_by_id:
                    inst.recorded_by = request.user
                if not can_approve:
                    if inst.pk:
                        existing_status = (
                            CustomContractInvoice.objects.filter(pk=inst.pk)
                            .values_list("status", flat=True)
                            .first()
                        )
                        if existing_status is not None:
                            inst.status = existing_status
                    else:
                        inst.status = ContractInvoiceStatusChoices.DRAFT
            inst.save()
        for deleted_obj in formset.deleted_objects:
            deleted_obj.delete()
        formset.save_m2m()

    def get_actions(self, request):
        actions = super().get_actions(request)
        from .services.scoped_credits import scoped_credit_netting_available

        if not scoped_credit_netting_available():
            actions.pop("action_apply_startup_preset", None)
        if _contracts_from_before() is None:
            actions.pop("action_count_contracts", None)
            actions.pop("action_take_back_contracts", None)
        return actions

    @admin.action(
        description="Apply Startup Plan (monthly credits)",
        permissions=("change",),
    )
    def action_apply_startup_preset(self, request, queryset):
        self._assert_finance_action_permission(request, "action_apply_startup_preset")
        from .services.scoped_credits import (
            apply_startup_plan_preset,
            scoped_credit_netting_available,
            startup_credit_label,
        )

        if not scoped_credit_netting_available():
            self.message_user(
                request,
                "Startup Plan grants are only available on Cloud deployments with scoped-credit netting enabled.",
                level=messages.ERROR,
            )
            return

        count = 0
        updated_contracts = []
        skipped_paid: list[str] = []
        for contract in queryset.select_related("organization"):
            res = apply_startup_plan_preset(contract.organization, actor=request.user)
            if not res.get("applied", True):
                skipped_paid.append(
                    f"{contract.organization.name} ({res.get('active_stripe_subscription_id', '')})"
                )
                continue
            updated_contracts.append(contract)
            count += 1
        _sync_contract_entitlements_bulk(updated_contracts)
        logger.info(
            "admin_billing_action",
            action="action_apply_startup_preset",
            actor_id=str(getattr(request.user, "pk", "")),
            actor_email=getattr(request.user, "email", ""),
            count=count,
        )
        self.message_user(
            request,
            f"Applied Startup Plan preset ({startup_credit_label()}) to {count} contract(s).",
            level=messages.SUCCESS,
        )
        _say_what_does_not_count(
            self, request, [contract.organization for contract in updated_contracts]
        )
        if skipped_paid:
            self.message_user(
                request,
                "Skipped organization(s) with an active paid Stripe subscription "
                "(not canceled, plan unchanged): " + ", ".join(skipped_paid),
                level=messages.WARNING,
            )

    @admin.action(
        description="Refill due monthly scoped credits now",
        permissions=("change",),
    )
    def action_refill_scoped_credits(self, request, queryset):
        self._assert_finance_action_permission(request, "action_refill_scoped_credits")
        from .services.scoped_credits import refill_monthly_scoped_credits

        refilled = 0
        skipped = 0
        for contract in queryset.prefetch_related("credit_grants"):
            for grant in contract.credit_grants.filter(active=True):
                res = refill_monthly_scoped_credits(grant, actor=request.user)
                if res.get("refilled"):
                    refilled += 1
                else:
                    skipped += 1
        logger.info(
            "admin_billing_action",
            action="action_refill_scoped_credits",
            actor_id=str(getattr(request.user, "pk", "")),
            actor_email=getattr(request.user, "email", ""),
            refilled=refilled,
            skipped=skipped,
        )
        self.message_user(
            request,
            f"Scoped credit refill complete: {refilled} refilled, {skipped} skipped.",
            level=messages.SUCCESS,
        )

    @admin.action(
        description="Pause selected billing contracts",
        permissions=("change",),
    )
    def action_pause_contracts(self, request, queryset):
        self._assert_finance_action_permission(request, "action_pause_contracts")
        updated = _bulk_update_contracts_status(
            queryset,
            status=ContractStatusChoices.PAUSED,
            updated_by=request.user,
            updated_at=timezone.now(),
        )
        logger.info(
            "admin_billing_action",
            action="action_pause_contracts",
            actor_id=str(getattr(request.user, "pk", "")),
            actor_email=getattr(request.user, "email", ""),
            count=updated,
        )
        self.message_user(
            request,
            f"Paused {updated} billing contract(s).",
            level=messages.SUCCESS,
        )

    @admin.action(
        description="Activate selected billing contracts",
        permissions=("change",),
    )
    def action_activate_contracts(self, request, queryset):
        self._assert_finance_action_permission(request, "action_activate_contracts")
        updated = _bulk_update_contracts_status(
            queryset,
            status=ContractStatusChoices.ACTIVE,
            updated_by=request.user,
            updated_at=timezone.now(),
        )
        logger.info(
            "admin_billing_action",
            action="action_activate_contracts",
            actor_id=str(getattr(request.user, "pk", "")),
            actor_email=getattr(request.user, "email", ""),
            count=updated,
        )
        self.message_user(
            request,
            f"Activated {updated} billing contract(s).",
            level=messages.SUCCESS,
        )
        _say_what_does_not_count(
            self,
            request,
            [
                contract.organization
                for contract in queryset.select_related("organization")
            ],
        )

    @admin.action(description=COUNT_CONTRACT, permissions=("change",))
    def action_count_contracts(self, request, queryset):
        self._assert_finance_action_permission(request, "action_count_contracts")
        companies = _contracts_from_before()
        counted, before, with_fee = [], [], []
        for contract in queryset.select_related("organization"):
            org_id, name = str(contract.organization_id), contract.organization.name
            if not companies.count_contract(org_id, by=str(request.user.pk)):
                before.append(name)
                continue
            self.log_change(request, contract, "It counts and is invoiced from now on.")
            counted.append(name)
            if OrganizationSubscription.objects.filter(
                organization_id=org_id,
                deleted=False,
                plan__in=("boost", "scale", "enterprise"),
            ).exists():
                with_fee.append(name)
        if counted:
            self.message_user(
                request,
                f"Counts and is invoiced from now on: {', '.join(counted)}. As long as "
                "nothing was invoiced you can take it back.",
                level=messages.SUCCESS,
            )
        if with_fee:
            self.message_user(
                request,
                f"Still on an older plan with a monthly price: {', '.join(with_fee)}. The "
                "monthly invoice of that plan goes on, and the contract is not invoiced "
                "beside it. Move the organization off that plan first.",
                level=messages.WARNING,
            )
        if before:
            self.message_user(
                request,
                f"Nothing to do, the contract counts already: {', '.join(before)}.",
                level=messages.INFO,
            )

    @admin.action(description=TAKE_BACK_CONTRACT, permissions=("change",))
    def action_take_back_contracts(self, request, queryset):
        self._assert_finance_action_permission(request, "action_take_back_contracts")
        companies = _contracts_from_before()
        for contract in queryset.select_related("organization"):
            why_not = companies.take_back_contract(
                str(contract.organization_id), by=str(request.user.pk)
            )
            if why_not:
                self.message_user(
                    request,
                    f"{contract.organization.name} stays as it is. {why_not}",
                    level=messages.ERROR,
                )
                continue
            self.log_change(request, contract, "Taken back: it does not count yet.")
            self.message_user(
                request,
                f"{contract.organization.name}: the contract does not count any more, as "
                "before the update.",
                level=messages.SUCCESS,
            )


@admin.register(ScopedCreditGrant)
class ScopedCreditGrantAdmin(_FinanceActionPermissionMixin, admin.ModelAdmin):
    form = ScopedCreditGrantAdminForm
    list_display = (
        "organization",
        "name",
        "eligible_categories_display",
        "grant_cadence",
        "monthly_amount_usd",
        "remaining_balance_usd",
        "rollover_unused",
        "months_granted",
        "total_months",
        "active",
        "next_refill_at",
    )
    list_filter = ("active", "grant_cadence", "rollover_unused")
    search_fields = ("organization__name", "name")
    readonly_fields = (
        "months_granted",
        "last_refilled_at",
        "created_by",
        "created_at",
        "updated_at",
    )
    inlines = (ScopedCreditLedgerEntryInline,)
    actions = ("action_refill_monthly_credits",)
    finance_actions = ("action_refill_monthly_credits",)

    @admin.display(description="Eligible Categories")
    def eligible_categories_display(self, obj):
        return ", ".join(obj.eligible_categories or [])

    def get_readonly_fields(self, request, obj=None):
        readonly = tuple(super().get_readonly_fields(request, obj))
        if obj is not None and "remaining_balance_usd" not in readonly:
            return readonly + ("remaining_balance_usd",)
        return readonly

    def save_model(self, request, obj, form, change):
        from django.db import transaction

        if not obj.created_by_id:
            obj.created_by = request.user
        if change and obj.pk:
            concrete_names = {
                f.name
                for f in ScopedCreditGrant._meta.concrete_fields
                if f.name not in ("id", "remaining_balance_usd")
            }
            changed_fields = [
                f for f in getattr(form, "changed_data", ()) if f in concrete_names
            ]
            with transaction.atomic():
                locked = ScopedCreditGrant.objects.select_for_update().get(pk=obj.pk)
                for fname in changed_fields:
                    setattr(locked, fname, getattr(obj, fname))
                if changed_fields:
                    locked.save(update_fields=[*changed_fields, "updated_at"])
                obj.remaining_balance_usd = locked.remaining_balance_usd
            return
        super().save_model(request, obj, form, change)

    @admin.action(
        description="Refill monthly credits now",
        permissions=("change",),
    )
    def action_refill_monthly_credits(self, request, queryset):
        self._assert_finance_action_permission(request, "action_refill_monthly_credits")
        from .services.scoped_credits import refill_monthly_scoped_credits

        refilled = 0
        skipped = 0
        for grant in queryset:
            res = refill_monthly_scoped_credits(grant, actor=request.user)
            if res.get("refilled"):
                refilled += 1
            else:
                skipped += 1
        logger.info(
            "admin_billing_action",
            action="action_refill_monthly_credits",
            actor_id=str(getattr(request.user, "pk", "")),
            actor_email=getattr(request.user, "email", ""),
            refilled=refilled,
            skipped=skipped,
        )
        self.message_user(
            request,
            f"Refilled {refilled} grant(s); {skipped} skipped.",
            level=messages.SUCCESS,
        )


@admin.register(CustomContractInvoice)
class CustomContractInvoiceAdmin(_FinanceActionPermissionMixin, admin.ModelAdmin):
    action_form = CustomContractInvoiceActionForm
    list_display = (
        "invoice_number",
        "organization",
        "contract",
        "amount_usd",
        "billing_cadence",
        "payment_rail",
        "status",
        "po_number",
        "bank_transfer_reference",
        "due_date",
        "paid_at",
    )
    list_filter = ("payment_rail", "status", "billing_cadence")
    search_fields = (
        "invoice_number",
        "po_number",
        "bank_transfer_reference",
        "stripe_invoice_id",
        "organization__name",
    )
    readonly_fields = (
        "status",
        "paid_at",
        "recorded_by",
        "audit_log",
        "created_at",
        "updated_at",
    )
    actions = (
        "action_mark_sent_pending_transfer",
        "action_mark_paid_and_activate",
        "action_revert_to_unpaid",
        "action_void_invoice",
    )
    finance_actions = (
        "action_mark_sent_pending_transfer",
        "action_mark_paid_and_activate",
        "action_revert_to_unpaid",
        "action_void_invoice",
    )

    def save_model(self, request, obj, form, change):
        if obj.contract_id and not obj.organization_id:
            obj.organization = obj.contract.organization
        if not obj.recorded_by_id:
            obj.recorded_by = request.user
        if not self._has_finance_action_permission(request):
            if change and obj.pk:
                existing_status = (
                    CustomContractInvoice.objects.filter(pk=obj.pk)
                    .values_list("status", flat=True)
                    .first()
                )
                if existing_status is not None:
                    obj.status = existing_status
            else:
                obj.status = ContractInvoiceStatusChoices.DRAFT
        super().save_model(request, obj, form, change)

    @admin.action(
        description="Mark Sent / Pending Bank Transfer & Send Wire Instructions Email",
        permissions=("change",),
    )
    def action_mark_sent_pending_transfer(self, request, queryset):
        self._assert_finance_action_permission(
            request, "action_mark_sent_pending_transfer"
        )
        from .services.scoped_credits import mark_contract_invoice_sent

        note = str(request.POST.get("action_note") or "").strip()
        transitioned = 0
        emailed = 0
        skipped = 0
        for inv in queryset.select_related("contract", "organization"):
            try:
                res = mark_contract_invoice_sent(
                    inv, note=note, actor=request.user, send_email=True
                )
                transitioned += 1
                if res.get("notification_sent"):
                    emailed += 1
            except ValueError as exc:
                skipped += 1
                self.message_user(
                    request,
                    f"{inv.invoice_number}: skipped — {exc}",
                    level=messages.WARNING,
                )
        logger.info(
            "admin_billing_action",
            action="action_mark_sent_pending_transfer",
            actor_id=str(getattr(request.user, "pk", "")),
            actor_email=getattr(request.user, "email", ""),
            count=transitioned,
            emailed=emailed,
            skipped=skipped,
        )
        if transitioned:
            self.message_user(
                request,
                f"Moved {transitioned} draft invoice(s) to Pending Bank Transfer / Sent ({emailed} email(s) sent; {skipped} skipped).",
                level=messages.SUCCESS,
            )

    @admin.action(
        description="Mark Bank Transfer / Invoice Paid & Activate",
        permissions=("change",),
    )
    def action_mark_paid_and_activate(self, request, queryset):
        self._assert_finance_action_permission(request, "action_mark_paid_and_activate")
        from .services.scoped_credits import mark_contract_invoice_paid

        raw_paid_at = str(request.POST.get("paid_at") or "").strip()
        transfer_ref = str(
            request.POST.get("transfer_reference")
            or request.POST.get("bank_transfer_reference")
            or ""
        ).strip()
        payment_note = str(
            request.POST.get("action_note") or request.POST.get("payment_note") or ""
        ).strip()
        try:
            custom_paid_at = parse_optional_utc_datetime(
                raw_paid_at, field_name="paid_at"
            )
        except ValueError as exc:
            self.message_user(request, str(exc), level=messages.ERROR)
            return

        marked = 0
        skipped = 0
        activated_contracts = []
        for inv in queryset.select_related("contract", "organization"):
            try:
                res = mark_contract_invoice_paid(
                    inv,
                    transfer_reference=transfer_ref,
                    paid_at=custom_paid_at,
                    payment_note=payment_note,
                    actor=request.user,
                )
                aside = Decimal(res.get("scoped_credits_still_put_aside_usd") or 0)
                if aside > 0:
                    self.message_user(
                        request,
                        f"{inv.invoice_number}: ${aside} of scoped credit from an earlier invoice stays put aside. "
                        "If this invoice replaces that one, give it the same period start and mark it paid again.",
                        level=messages.WARNING,
                    )
                if res.get("contract_activated") and res.get("contract") is not None:
                    activated_contracts.append(res["contract"])
                elif res.get("activation_blocked_reason"):
                    self.message_user(
                        request,
                        f"{inv.invoice_number}: marked Paid, but parent contract was NOT reactivated ({res['activation_blocked_reason']}).",
                        level=messages.WARNING,
                    )
                marked += 1
            except ValueError as exc:
                skipped += 1
                self.message_user(
                    request,
                    f"{inv.invoice_number}: refused — {exc}",
                    level=messages.ERROR,
                )
        _sync_contract_entitlements_bulk(activated_contracts)
        logger.info(
            "admin_billing_action",
            action="action_mark_paid_and_activate",
            actor_id=str(getattr(request.user, "pk", "")),
            actor_email=getattr(request.user, "email", ""),
            count=marked,
            skipped=skipped,
            custom_paid_at=custom_paid_at.isoformat() if custom_paid_at else None,
            has_transfer_reference=bool(transfer_ref),
        )
        if marked:
            self.message_user(
                request,
                f"Marked {marked} invoice(s) Paid, activated {len(activated_contracts)} parent contract(s), and triggered due credits ({skipped} refused).",
                level=messages.SUCCESS,
            )

    def _tell_what_was_spent(self, request, inv, res):
        """Finance settles with the customer what was used before the payment went."""
        taken = res.get("credits_taken_back") or {}
        for name, parts in (
            ("wallet credit", [taken.get("wallet_commit")]),
            ("scoped credit", taken.get("scoped_credits") or []),
        ):
            for part in parts:
                if part and Decimal(part["shortfall_usd"]) > 0:
                    self.message_user(
                        request,
                        f"{inv.invoice_number}: ${part['taken_back_usd']} of {name} was taken back. "
                        f"${part['shortfall_usd']} had been spent already; settle it with the customer.",
                        level=messages.WARNING,
                    )

    @admin.action(
        description="Revert Paid Invoice to Unpaid (Pending Transfer / Overdue)",
        permissions=("change",),
    )
    def action_revert_to_unpaid(self, request, queryset):
        self._assert_finance_action_permission(request, "action_revert_to_unpaid")
        from .services.scoped_credits import revert_contract_invoice_to_unpaid

        reason = str(request.POST.get("action_note") or "").strip()
        reverted = 0
        skipped = 0
        reverted_contracts = []
        for inv in queryset.select_related("contract", "organization"):
            try:
                res = revert_contract_invoice_to_unpaid(
                    inv, reason=reason, actor=request.user
                )
                if res.get("contract_reverted") and res.get("contract") is not None:
                    reverted_contracts.append(res["contract"])
                self._tell_what_was_spent(request, inv, res)
                reverted += 1
            except ValueError as exc:
                skipped += 1
                self.message_user(
                    request,
                    f"{inv.invoice_number}: skipped — {exc}",
                    level=messages.WARNING,
                )
        _sync_contract_entitlements_bulk(reverted_contracts)
        logger.info(
            "admin_billing_action",
            action="action_revert_to_unpaid",
            actor_id=str(getattr(request.user, "pk", "")),
            actor_email=getattr(request.user, "email", ""),
            count=reverted,
            contracts_reverted=len(reverted_contracts),
            skipped=skipped,
            reason=reason,
        )
        if reverted:
            self.message_user(
                request,
                f"Reverted {reverted} paid invoice(s) to unpaid and took their unspent credits back ({len(reverted_contracts)} contract(s) moved to pending_payment; {skipped} skipped).",
                level=messages.SUCCESS,
            )

    @admin.action(
        description="Void Unpaid Contract Invoice",
        permissions=("change",),
    )
    def action_void_invoice(self, request, queryset):
        self._assert_finance_action_permission(request, "action_void_invoice")
        from .services.scoped_credits import void_contract_invoice

        reason = str(request.POST.get("action_note") or "").strip()
        voided = 0
        skipped = 0
        for inv in queryset.select_related("contract", "organization"):
            try:
                res = void_contract_invoice(inv, reason=reason, actor=request.user)
                self._tell_what_was_spent(request, inv, res)
                if res.get("voided") or res.get("credits_taken_back"):
                    voided += 1
                else:
                    skipped += 1
            except ValueError as exc:
                skipped += 1
                self.message_user(
                    request,
                    f"{inv.invoice_number}: refused — {exc}",
                    level=messages.ERROR,
                )
        logger.info(
            "admin_billing_action",
            action="action_void_invoice",
            actor_id=str(getattr(request.user, "pk", "")),
            actor_email=getattr(request.user, "email", ""),
            count=voided,
            skipped=skipped,
            reason=reason,
        )
        if voided:
            self.message_user(
                request,
                f"Voided {voided} invoice(s) ({skipped} skipped/refused).",
                level=messages.SUCCESS,
            )


@admin.register(ScopedCreditLedgerEntry)
class ScopedCreditLedgerEntryAdmin(admin.ModelAdmin):
    list_display = (
        "created_at",
        "organization",
        "grant",
        "entry_type",
        "category",
        "amount_usd",
        "balance_after_usd",
        "idempotency_key",
        "reference_id",
    )
    list_filter = ("entry_type", "category")
    search_fields = ("organization__name", "idempotency_key", "reference_id")
    readonly_fields = (
        "grant",
        "organization",
        "entry_type",
        "category",
        "amount_usd",
        "balance_after_usd",
        "idempotency_key",
        "reference_id",
        "metadata",
        "actor",
        "created_at",
        "updated_at",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


def _build_org_choices(orgs_qs):
    """Build org dropdown choices. Only orgs with a name."""
    from django.db.models import Q

    orgs = list(
        orgs_qs.filter(
            Q(display_name__isnull=False, display_name__gt="")
            | Q(name__isnull=False, name__gt="")
        )
        .order_by("display_name", "name")
        .values("id", "name", "display_name")[:5000]
    )
    return [{"id": str(o["id"]), "label": o["display_name"] or o["name"]} for o in orgs]


def _custom_tools_read_only(request) -> bool | None:
    """Staff get the Custom Tools pages read-only; superusers get full access.

    Returns None when the user may not open the page at all.
    """
    user = request.user
    if not (user.is_active and user.is_staff):
        return None
    return not user.is_superuser


def custom_pricing_view(request):
    """Custom pricing admin page — staff read-only, superuser read/write."""
    read_only = _custom_tools_read_only(request)
    if read_only is None:
        from django.http import HttpResponseForbidden

        return HttpResponseForbidden("Staff access required")

    from accounts.models.organization import Organization

    org_choices = _build_org_choices(Organization.objects.all())

    import json

    from ee.usage.services.config import BillingConfig

    config = BillingConfig.get()
    feature_keys = sorted(config._schema.entitlements.keys())

    context = {
        **admin.site.each_context(request),
        "title": "Custom Pricing Manager",
        "subtitle": "",
        "read_only": read_only,
        "org_choices_json": json.dumps(org_choices),
        "feature_keys_json": json.dumps(feature_keys),
    }
    return TemplateResponse(request, "admin/usage/custom_pricing.html", context)


def generate_invoice_view(request):
    """Generate invoice admin page — staff may preview, superuser may generate."""
    read_only = _custom_tools_read_only(request)
    if read_only is None:
        from django.http import HttpResponseForbidden

        return HttpResponseForbidden("Staff access required")

    import json

    from accounts.models.organization import Organization

    org_choices = _build_org_choices(Organization.objects.all())

    context = {
        **admin.site.each_context(request),
        "title": "Generate Invoice",
        "subtitle": "",
        "read_only": read_only,
        "org_choices_json": json.dumps(org_choices),
    }
    return TemplateResponse(request, "admin/usage/generate_invoice.html", context)


# Register the custom URLs with the default admin site
_original_get_urls = admin.AdminSite.get_urls


def _patched_get_urls(self):
    custom_urls = [
        path(
            "usage/custom-pricing/",
            self.admin_view(custom_pricing_view),
            name="custom-pricing",
        ),
        path(
            "usage/generate-invoice/",
            self.admin_view(generate_invoice_view),
            name="generate-invoice",
        ),
    ]
    return custom_urls + _original_get_urls(self)


admin.AdminSite.get_urls = _patched_get_urls


@admin.register(OrganizationRetentionPolicy)
class OrganizationRetentionPolicyAdmin(admin.ModelAdmin):
    form = OrganizationRetentionPolicyAdminForm
    list_display = (
        "organization",
        "data_type",
        "retention_days",
        "gateway_log_storage_mode",
        "pending_days",
        "pending_effective_at",
        "custom_enterprise_override",
        "set_by",
        "days_saved_at",
        "updated_at",
    )
    list_filter = (
        "data_type",
        "gateway_log_storage_mode",
        "custom_enterprise_override",
    )
    search_fields = ("organization__name",)
    readonly_fields = ("days_saved_at", "created_at", "updated_at")

    def save_model(self, request, obj, form, change):
        # Whoever saves the form means the days in it, also when they are the old ones.
        obj.days_saved_at = timezone.now()
        super().save_model(request, obj, form, change)

    def has_add_permission(self, request):
        from ee.usage.services.retention_policy import (
            _retention_deletion_worker_available,
        )

        if not _retention_deletion_worker_available():
            return False
        return super().has_add_permission(request)

    def has_change_permission(self, request, obj=None):
        from ee.usage.services.retention_policy import (
            _retention_deletion_worker_available,
        )

        if not _retention_deletion_worker_available():
            return False
        return super().has_change_permission(request, obj=obj)

    def has_delete_permission(self, request, obj=None):
        from ee.usage.services.retention_policy import (
            _retention_deletion_worker_available,
        )

        if not _retention_deletion_worker_available():
            return False
        return super().has_delete_permission(request, obj=obj)
