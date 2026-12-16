import hashlib
from functools import partial

from django import forms
from django.contrib import admin, messages
from django.db import transaction
from django.utils import timezone

from agentcc.models import (
    AgentccAPIKey,
    AgentccBlocklist,
    AgentccCustomPropertySchema,
    AgentccGuardrailFeedback,
    AgentccGuardrailPolicy,
    AgentccManagedUpstreamKey,
    AgentccMCPCredential,
    AgentccMCPOAuthClient,
    AgentccProject,
    AgentccRequestLog,
    AgentccRoutingPolicy,
    AgentccSession,
    AgentccWebhook,
    AgentccWebhookEvent,
    ManagedToolPriceRate,
)
from agentcc.services import auth_bridge
from agentcc.services.credential_manager import ENCRYPTED_PREFIX, encrypt_token
from agentcc.services.webhook_credential_updates import update_webhook
from agentcc.services.webhook_delivery import shown_delivery_error

PLATFORM_OAUTH_CALLBACK_BASE = "https://api.futureagi.com/agentcc/connect/callback"


@admin.register(AgentccProject)
class AgentccProjectAdmin(admin.ModelAdmin):
    list_display = ("name", "organization", "created_at")
    search_fields = ("name",)
    readonly_fields = ("created_at", "updated_at")


@admin.register(AgentccAPIKey)
class AgentccAPIKeyAdmin(admin.ModelAdmin):
    list_display = ("name", "owner", "status", "key_prefix", "created_at")
    list_filter = ("status",)
    search_fields = ("name", "owner", "key_prefix")
    readonly_fields = ("user", "organization", "workspace", "created_at", "updated_at")

    def has_add_permission(self, request):
        # Keys are issued only through the creating person's session flow.
        return False

    def save_model(self, request, obj, form, change):
        previous_gateway_key_id = None
        if change and obj.pk:
            previous_gateway_key_id = (
                AgentccAPIKey._base_manager.filter(pk=obj.pk)
                .values_list("gateway_key_id", flat=True)
                .first()
            )
        super().save_model(request, obj, form, change)
        if previous_gateway_key_id and previous_gateway_key_id != obj.gateway_key_id:
            transaction.on_commit(
                partial(
                    auth_bridge.notify_gateway_key_change,
                    key_pk=obj.pk,
                    gateway_key_id=previous_gateway_key_id,
                )
            )
        if obj.gateway_key_id:
            transaction.on_commit(
                partial(
                    auth_bridge.notify_gateway_key_change,
                    key_pk=obj.pk,
                    gateway_key_id=obj.gateway_key_id,
                )
            )

    def delete_model(self, request, obj):
        key_pk = obj.pk
        gateway_key_id = obj.gateway_key_id
        super().delete_model(request, obj)
        if gateway_key_id:
            transaction.on_commit(
                partial(
                    auth_bridge.notify_gateway_key_change,
                    key_pk=key_pk,
                    gateway_key_id=gateway_key_id,
                )
            )

    def delete_queryset(self, request, queryset):
        targets = [
            (key_pk, gateway_key_id)
            for key_pk, gateway_key_id in queryset.values_list("pk", "gateway_key_id")
            if gateway_key_id
        ]
        super().delete_queryset(request, queryset)
        for key_pk, gateway_key_id in targets:
            transaction.on_commit(
                partial(
                    auth_bridge.notify_gateway_key_change,
                    key_pk=key_pk,
                    gateway_key_id=gateway_key_id,
                )
            )


@admin.register(AgentccRequestLog)
class AgentccRequestLogAdmin(admin.ModelAdmin):
    list_display = (
        "request_id",
        "model",
        "provider",
        "status_code",
        "latency_ms",
        "started_at",
    )
    list_filter = ("is_error", "is_stream", "provider")
    search_fields = ("request_id", "model", "provider")
    readonly_fields = ("created_at", "updated_at")


@admin.register(AgentccGuardrailPolicy)
class AgentccGuardrailPolicyAdmin(admin.ModelAdmin):
    list_display = ("name", "scope", "mode", "is_active", "priority", "created_at")
    list_filter = ("scope", "mode", "is_active")
    search_fields = ("name", "description")
    readonly_fields = ("created_at", "updated_at")


@admin.register(AgentccBlocklist)
class AgentccBlocklistAdmin(admin.ModelAdmin):
    list_display = ("name", "is_active", "created_at")
    list_filter = ("is_active",)
    search_fields = ("name", "description")
    readonly_fields = ("created_at", "updated_at")


@admin.register(AgentccGuardrailFeedback)
class AgentccGuardrailFeedbackAdmin(admin.ModelAdmin):
    list_display = ("check_name", "feedback", "created_by", "created_at")
    list_filter = ("feedback", "check_name")
    search_fields = ("check_name", "comment")
    readonly_fields = ("created_at", "updated_at")


@admin.register(AgentccSession)
class AgentccSessionAdmin(admin.ModelAdmin):
    list_display = ("session_id", "name", "status", "created_at")
    list_filter = ("status",)
    search_fields = ("session_id", "name")
    readonly_fields = ("created_at", "updated_at")


@admin.register(AgentccWebhook)
class AgentccWebhookAdmin(admin.ModelAdmin):
    list_display = ("name", "url", "is_active", "created_at")
    list_filter = ("is_active",)
    search_fields = ("name", "url")
    fields = (
        "id",
        "organization",
        "name",
        "url",
        "events",
        "is_active",
        "description",
        "created_at",
        "updated_at",
    )
    readonly_fields = ("id", "organization", "url", "created_at", "updated_at")

    def has_add_permission(self, request):
        # Credentials and destination changes use the authorized API boundary.
        return False

    def save_model(self, request, obj, form, change):
        if not change:
            return
        # Never let a stale admin instance save context, storage or internal state.
        update_webhook(
            obj,
            {
                name: form.cleaned_data[name]
                for name in ("name", "events", "is_active", "description")
                if name in form.changed_data
            },
        )


@admin.register(AgentccWebhookEvent)
class AgentccWebhookEventAdmin(admin.ModelAdmin):
    list_display = ("event_type", "webhook", "status", "attempts", "created_at")
    list_filter = ("status", "event_type")
    search_fields = ("event_type",)
    fields = (
        "deleted",
        "deleted_at",
        "organization",
        "webhook",
        "event_type",
        "payload",
        "status",
        "attempts",
        "max_attempts",
        "last_attempt_at",
        "last_response_code",
        "display_last_error",
        "next_retry_at",
        "created_at",
        "updated_at",
    )
    readonly_fields = ("created_at", "updated_at", "display_last_error")

    @admin.display(
        description=AgentccWebhookEvent._meta.get_field("last_error").verbose_name
    )
    def display_last_error(self, obj):
        return shown_delivery_error(obj.last_error)


@admin.register(AgentccCustomPropertySchema)
class AgentccCustomPropertySchemaAdmin(admin.ModelAdmin):
    list_display = ("name", "property_type", "required", "created_at")
    list_filter = ("property_type", "required")
    search_fields = ("name", "description")
    readonly_fields = ("created_at", "updated_at")


@admin.register(AgentccRoutingPolicy)
class AgentccRoutingPolicyAdmin(admin.ModelAdmin):
    list_display = ("name", "version", "is_active", "created_at")
    list_filter = ("is_active",)
    search_fields = ("name", "description")
    readonly_fields = ("created_at", "updated_at")


# --- Platform OAuth Apps & Managed Vendor Keys Admin Console ------------------


class _PlatformOAuthCredentialAdminForm(forms.ModelForm):
    plaintext_secret = forms.CharField(
        required=False,
        widget=forms.PasswordInput(render_value=False),
        help_text=(
            "Write-only client secret or token. Encrypted via CredentialManager "
            "before saving and never displayed again."
        ),
    )

    class Meta:
        model = AgentccMCPCredential
        exclude = ("encrypted_secret", "encrypted_refresh")

    def save(self, commit=True):
        instance = super().save(commit=False)
        raw_secret = self.cleaned_data.get("plaintext_secret")
        if raw_secret:
            instance.encrypted_secret = encrypt_token(raw_secret)
        if commit:
            instance.save()
        return instance


@admin.register(AgentccMCPOAuthClient)
class AgentccMCPOAuthClientAdmin(admin.ModelAdmin):
    list_display = (
        "client_id",
        "kind",
        "application_type",
        "exact_redirect_uri",
        "registration_status",
        "created_at",
    )
    list_filter = ("kind", "application_type")
    search_fields = ("client_id",)
    readonly_fields = (
        "exact_redirect_uri",
        "registration_status",
        "last_fetched_at",
        "created_at",
    )

    @admin.display(description="Redirect URI")
    def exact_redirect_uri(self, obj):
        uris = obj.redirect_uris or []
        if isinstance(uris, list) and uris:
            return uris[0]
        slug = (obj.client_id or "").strip().split("/")[-1] or "<app>"
        return f"{PLATFORM_OAUTH_CALLBACK_BASE}/{slug}"

    @admin.display(description="Status")
    def registration_status(self, obj):
        has_id = bool(obj.client_id and obj.client_id.strip())
        has_uri = bool(obj.redirect_uris)
        return "Configured" if (has_id and has_uri) else "Needs Registration"


@admin.register(AgentccMCPCredential)
class AgentccMCPCredentialAdmin(admin.ModelAdmin):
    form = _PlatformOAuthCredentialAdminForm
    list_display = (
        "server_id",
        "organization",
        "kind",
        "scope",
        "status",
        "exact_redirect_uri",
        "registration_status",
        "masked_secret",
        "created_at",
    )
    list_filter = ("kind", "scope", "status")
    search_fields = ("server_id", "oauth_client_id", "label")
    readonly_fields = (
        "id",
        "exact_redirect_uri",
        "registration_status",
        "masked_secret",
        "version",
        "created_at",
        "rotated_at",
        "last_used_at",
    )

    @admin.display(description="Redirect URI")
    def exact_redirect_uri(self, obj):
        app_slug = (obj.server_id or "<app>").strip()
        return f"{PLATFORM_OAUTH_CALLBACK_BASE}/{app_slug}"

    @admin.display(description="Registration Status")
    def registration_status(self, obj):
        has_secret = bool(
            isinstance(obj.encrypted_secret, str)
            and obj.encrypted_secret.startswith(ENCRYPTED_PREFIX)
        )
        if obj.status == AgentccMCPCredential.Status.ACTIVE and has_secret:
            if (
                obj.kind != AgentccMCPCredential.Kind.OAUTH_CLIENT
                or obj.oauth_client_id
            ):
                return "Configured"
        return "Needs Registration"

    @admin.display(description="Secret")
    def masked_secret(self, obj):
        if isinstance(obj.encrypted_secret, str) and obj.encrypted_secret.startswith(
            ENCRYPTED_PREFIX
        ):
            return "•••••••• (encrypted)"
        return "Not configured"


class _ManagedVendorKeyAdminForm(forms.ModelForm):
    plaintext_api_key = forms.CharField(
        required=False,
        widget=forms.PasswordInput(render_value=False),
        help_text=(
            "Write-only Future AGI master vendor API key (e.g. Parallel Search, "
            "Exa, Tavily, Firecrawl, Perplexity, Brave Search). Encrypted at rest "
            "via CredentialManager and never shown again."
        ),
    )

    class Meta:
        model = AgentccManagedUpstreamKey
        exclude = ("encrypted_key",)

    def save(self, commit=True):
        instance = super().save(commit=False)
        raw_key = self.cleaned_data.get("plaintext_api_key")
        if raw_key:
            instance.encrypted_key = encrypt_token(raw_key)
            if not instance.key_hash:
                instance.key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[
                    :16
                ]
        if commit:
            instance.save()
        return instance


@admin.register(AgentccManagedUpstreamKey)
class AgentccManagedUpstreamKeyAdmin(admin.ModelAdmin):
    form = _ManagedVendorKeyAdminForm
    list_display = (
        "provider_id",
        "organization",
        "label",
        "status",
        "readiness_indicator",
        "masked_key",
        "limit_usd",
        "rotated_at",
        "created_at",
    )
    list_filter = ("status", "provider_id")
    search_fields = ("provider_id", "label", "key_hash")
    readonly_fields = (
        "id",
        "key_hash",
        "readiness_indicator",
        "masked_key",
        "created_at",
        "rotated_at",
    )

    @admin.display(description="Readiness")
    def readiness_indicator(self, obj):
        encrypted = bool(
            isinstance(obj.encrypted_key, str)
            and obj.encrypted_key.startswith(ENCRYPTED_PREFIX)
        )
        if obj.status == AgentccManagedUpstreamKey.Status.ACTIVE and encrypted:
            return "Ready (Managed)"
        return "Needs Key"

    @admin.display(description="API Key")
    def masked_key(self, obj):
        if isinstance(obj.encrypted_key, str) and obj.encrypted_key.startswith(
            ENCRYPTED_PREFIX
        ):
            return "•••••••• (encrypted)"
        return "Not configured"


@admin.register(ManagedToolPriceRate)
class ManagedToolPriceRateAdmin(admin.ModelAdmin):
    list_display = (
        "app_id",
        "tool_name",
        "unit",
        "upstream_usd_per_unit",
        "markup_bps",
        "billed_usd_per_unit_display",
        "free_on_failure",
        "last_verified_at",
        "is_active",
        "is_custom_override",
    )
    list_filter = ("is_active", "free_on_failure", "is_custom_override", "unit")
    search_fields = ("app_id", "tool_name", "vendor_pricing_url", "notes")
    readonly_fields = (
        "id",
        "billed_usd_per_unit_display",
        "created_at",
        "updated_at",
    )
    actions = (
        "action_mark_verified",
        "action_set_markup_0_bps",
        "action_set_markup_1000_bps",
        "action_set_markup_2000_bps",
        "action_set_markup_2500_bps",
    )

    @admin.display(description="Billed USD / Unit")
    def billed_usd_per_unit_display(self, obj):
        return f"${obj.billed_usd_per_unit:.6f}"

    def save_model(self, request, obj, form, change):
        if change and form.changed_data:
            pricing_fields = {
                "upstream_usd_per_unit",
                "markup_bps",
                "free_on_failure",
                "max_usd_per_call",
                "unit",
            }
            if pricing_fields.intersection(form.changed_data):
                obj.is_custom_override = True
        super().save_model(request, obj, form, change)

    @admin.action(description="Mark selected rates verified now")
    def action_mark_verified(self, request, queryset):
        now = timezone.now()
        updated = queryset.update(last_verified_at=now, updated_at=now)
        self.message_user(
            request,
            f"Marked {updated} managed tool price rate(s) verified.",
            level=messages.SUCCESS,
        )

    def _bulk_set_markup(self, request, queryset, bps: int):
        now = timezone.now()
        updated = queryset.update(
            markup_bps=bps, is_custom_override=True, updated_at=now
        )
        self.message_user(
            request,
            f"Updated markup to {bps} bps ({bps / 100:.2f}%) for {updated} rate(s).",
            level=messages.SUCCESS,
        )

    @admin.action(description="Set markup to 0 bps (0% pass-through)")
    def action_set_markup_0_bps(self, request, queryset):
        self._bulk_set_markup(request, queryset, 0)

    @admin.action(description="Set markup to 1000 bps (10%)")
    def action_set_markup_1000_bps(self, request, queryset):
        self._bulk_set_markup(request, queryset, 1000)

    @admin.action(description="Set markup to 2000 bps (20% default)")
    def action_set_markup_2000_bps(self, request, queryset):
        self._bulk_set_markup(request, queryset, 2000)

    @admin.action(description="Set markup to 2500 bps (25%)")
    def action_set_markup_2500_bps(self, request, queryset):
        self._bulk_set_markup(request, queryset, 2500)
