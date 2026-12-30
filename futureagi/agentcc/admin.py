import copy
import hashlib
import uuid
from collections.abc import Iterable
from functools import partial
from typing import Any

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.actions import delete_selected
from django.contrib.admin.models import LogEntry
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import QuerySet
from django.http import HttpRequest
from django.utils import timezone

from agentcc.models import (
    AgentccAPIKey,
    AgentccBlocklist,
    AgentccCustomPropertySchema,
    AgentccEEAgentKey,
    AgentccEEServiceCredential,
    AgentccEEVirtualServer,
    AgentccGuardrailFeedback,
    AgentccGuardrailPolicy,
    AgentccManagedUpstreamKey,
    AgentccMCPCredential,
    AgentccMCPOAuthClient,
    AgentccOrgConfig,
    AgentccProject,
    AgentccRequestLog,
    AgentccRoutingPolicy,
    AgentccSession,
    AgentccWebhook,
    AgentccWebhookEvent,
    ManagedToolPriceRate,
)
from agentcc.serializers.org_config import (
    MissingEvalId,
    prepare_global_policy_eval_ids,
    prepare_key_policy_eval_ids,
)
from agentcc.services import auth_bridge, deployment_grants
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
    # The database sets the versions (migration 0057).
    readonly_fields = (
        "user",
        "organization",
        "workspace",
        "created_at",
        "updated_at",
        "sync_version",
        "gateway_notified_version",
    )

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
        with transaction.atomic():
            # A grant's row before its key's row: the lock order of deployment_grants.
            deployment_grants.lock_grant_of(obj)
            super().save_model(request, obj, form, change)
            if obj.deleted or obj.status != AgentccAPIKey.ACTIVE:
                deployment_grants.key_revoked(obj)
            else:
                deployment_grants.key_expiry_changed(obj)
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

    def _soft_delete_key(self, obj: AgentccAPIKey) -> None:
        """Revoke and soft-delete ``obj`` locally, and end the deployment grants
        made from it; the gateway hears after commit.

        The row is kept (REVOKED, deleted) so the key stays out of gateway
        bulk sync even when the gateway cannot be reached right now.
        """
        obj.status = AgentccAPIKey.REVOKED
        obj.deleted = True
        if obj.deleted_at is None:
            obj.deleted_at = timezone.now()
        # One transaction per key: a bulk delete never holds one key's locks while
        # it takes the next key's, which could break the grants' lock order.
        with transaction.atomic():
            deployment_grants.lock_grant_of(obj)
            obj.save(update_fields=["status", "deleted", "deleted_at", "updated_at"])
            deployment_grants.key_revoked(obj)
        if obj.gateway_key_id:
            transaction.on_commit(
                partial(
                    auth_bridge.notify_gateway_key_change,
                    key_pk=obj.pk,
                    gateway_key_id=obj.gateway_key_id,
                )
            )

    def delete_model(self, request, obj):
        self._soft_delete_key(obj)

    def delete_queryset(self, request, queryset):
        for obj in queryset:
            self._soft_delete_key(obj)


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


def _lock_active_config(org_id: uuid.UUID) -> AgentccOrgConfig | None:
    """Lock the org's active config, as org-config and policy saves do."""
    candidates = AgentccOrgConfig.no_workspace_objects.filter(
        organization_id=org_id, is_active=True, deleted=False
    )
    config = candidates.select_for_update().first()
    # At READ COMMITTED a lock wait can skip a replaced active version without
    # seeing its replacement until the next read.
    while config is None and candidates.exists():
        config = candidates.select_for_update().first()
    return config


def _missing_eval_id(
    written: AgentccGuardrailPolicy,
    before: AgentccGuardrailPolicy | None,
    leaving: Iterable[uuid.UUID] = (),
) -> str | None:
    """Why the write would run a Future AGI check without a template, if it would.

    Admin saves neither sync nor push: the next push runs the write.
    """
    global_ = AgentccGuardrailPolicy.SCOPE_GLOBAL
    orgs = {
        policy.organization_id
        for policy in (before, written)
        if policy is not None and policy.scope == global_
    }
    try:
        prepare_key_policy_eval_ids(written, before)
        for org_id in orgs:
            # The next sync replaces what the active config runs now. Holding
            # its lock until the save or delete commits serializes this check
            # with every other policy and config write.
            config = _lock_active_config(org_id)
            running = config.guardrails if config else {}
            prepare_global_policy_eval_ids(
                org_id, written, running, before=before, leaving=leaving
            )
    except MissingEvalId as exc:
        return f"{exc.field}: {exc.default_detail}"
    return None


class AgentccGuardrailPolicyForm(forms.ModelForm):
    class Meta:
        model = AgentccGuardrailPolicy
        fields = "__all__"

    def clean(self) -> dict[str, Any]:
        data = super().clean()
        if data is None:
            data = self.cleaned_data
        if data.get("organization") is None or any(
            field in self.errors for field in ("name", "priority", "checks")
        ):
            return data
        # ``self.instance`` still holds the row as saved; preview the edit on
        # a copy.
        before = None if self.instance._state.adding else self.instance
        if before is not None:
            # Lock the row before the config, the order policy saves use.
            AgentccGuardrailPolicy.no_workspace_objects.select_for_update().filter(
                pk=before.pk
            ).exists()
        after = copy.copy(self.instance)
        after.organization_id = data["organization"].pk
        for field in (
            "name",
            "scope",
            "checks",
            "mode",
            "is_active",
            "priority",
            "applied_keys",
            "runs_on_gateway",
            "deleted",
        ):
            if field in data:
                setattr(after, field, data[field])
        message = _missing_eval_id(after, before)
        if message is not None:
            code = MissingEvalId.default_code
            self.add_error(None, ValidationError(message, code=code))
        return data


_DELETE_REFUSED = "_agentcc_guardrail_delete_refused"
_DELETE_VERDICT = "_agentcc_guardrail_delete_verdict"


def _delete_refusal(policies: Iterable[AgentccGuardrailPolicy]) -> str | None:
    """Why deleting ``policies`` together would expose a template-less check."""
    policies = list(policies)
    # Lock the rows before the configs, the order policy saves use.
    list(
        AgentccGuardrailPolicy.no_workspace_objects.select_for_update()
        .filter(pk__in=[policy.pk for policy in policies])
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    leaving: dict[uuid.UUID, list[AgentccGuardrailPolicy]] = {}
    for policy in policies:
        # Deleting a key or project policy only stops its checks.
        if policy.scope == AgentccGuardrailPolicy.SCOPE_GLOBAL:
            leaving.setdefault(policy.organization_id, []).append(policy)
    for batch in leaving.values():
        # Validate what runs once the whole batch is gone: two policies that
        # shadow the same check may each go alone but not together, and a
        # check the batch exposes is fine when its own policy goes too.
        gone = copy.copy(batch[0])
        gone.deleted = True
        message = _missing_eval_id(
            gone, batch[0], leaving=[policy.pk for policy in batch]
        )
        if message is not None:
            names = ", ".join(sorted(policy.name for policy in batch))
            return (
                f"Nothing was deleted: deleting {names} would run another "
                f"policy's Future AGI check without a Protect Template. {message}"
            )
    return None


def _atomic_delete_selected(
    modeladmin: admin.ModelAdmin,
    request: HttpRequest,
    queryset: QuerySet[AgentccGuardrailPolicy],
) -> Any:
    with transaction.atomic():
        return delete_selected(modeladmin, request, queryset)


@admin.register(AgentccGuardrailPolicy)
class AgentccGuardrailPolicyAdmin(admin.ModelAdmin):
    form = AgentccGuardrailPolicyForm
    list_display = ("name", "scope", "mode", "is_active", "priority", "created_at")
    list_filter = ("scope", "mode", "is_active")
    search_fields = ("name", "description")
    readonly_fields = ("created_at", "updated_at")

    def _refusal(
        self, request: HttpRequest, policies: Iterable[AgentccGuardrailPolicy]
    ) -> str | None:
        """Why deleting ``policies`` is refused, decided once per request.

        The stock delete views log a deletion before they delete, so the log
        hook decides and the delete hooks reuse its verdict.
        """
        policies = list(policies)
        batch = frozenset(policy.pk for policy in policies)
        stored: tuple[frozenset[uuid.UUID], str | None] | None
        stored = getattr(request, _DELETE_VERDICT, None)
        if stored is not None and stored[0] == batch:
            verdict: str | None = stored[1]
            return verdict
        message = _delete_refusal(policies)
        setattr(request, _DELETE_VERDICT, (batch, message))
        return message

    def get_actions(self, request: HttpRequest) -> dict[str, Any]:
        actions = super().get_actions(request)
        entry = actions.get("delete_selected")
        if entry is not None:
            _, name, description = entry
            # The stock action logs, then deletes, outside a transaction. Run
            # it in one so the locks taken while deciding hold until it ends.
            actions["delete_selected"] = (_atomic_delete_selected, name, description)
        return actions

    def _refused(self, request: HttpRequest, message: str) -> None:
        setattr(request, _DELETE_REFUSED, True)
        self.message_user(request, message, level=messages.ERROR)

    def log_deletions(
        self, request: HttpRequest, queryset: QuerySet[AgentccGuardrailPolicy]
    ) -> list[LogEntry] | LogEntry:
        # A refused delete deletes nothing, so it is not logged. The delete
        # view passes a list here, not a queryset.
        if self._refusal(request, queryset) is not None:
            return []
        return super().log_deletions(request, queryset)

    def delete_model(self, request: HttpRequest, obj: AgentccGuardrailPolicy) -> None:
        # ModelForm.clean does not run on delete.
        message = self._refusal(request, [obj])
        if message is not None:
            self._refused(request, message)
            return
        super().delete_model(request, obj)

    def delete_queryset(
        self, request: HttpRequest, queryset: QuerySet[AgentccGuardrailPolicy]
    ) -> None:
        # Refuse the whole batch when any part of it would expose a check.
        message = self._refusal(request, queryset)
        if message is not None:
            self._refused(request, message)
            return
        super().delete_queryset(request, queryset)

    def message_user(
        self,
        request: HttpRequest,
        message: Any,
        level: int | str = messages.INFO,
        extra_tags: str = "",
        fail_silently: bool = False,
    ) -> None:
        # The stock delete views report success once the hooks above return.
        if level == messages.SUCCESS and getattr(request, _DELETE_REFUSED, False):
            return
        super().message_user(request, message, level, extra_tags, fail_silently)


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


@admin.register(AgentccEEServiceCredential)
class AgentccEEServiceCredentialAdmin(admin.ModelAdmin):
    list_display = (
        "api_key",
        "organization",
        "status",
        "created_by",
        "created_at",
        "expires_at",
        "last_used_at",
    )
    list_filter = ("status",)
    search_fields = ("api_key", "organization__name")
    exclude = ("secret_hash",)
    readonly_fields = (
        "id",
        "api_key",
        "created_at",
        "rotated_at",
        "revoked_at",
        "last_used_at",
    )


@admin.register(AgentccEEAgentKey)
class AgentccEEAgentKeyAdmin(admin.ModelAdmin):
    list_display = (
        "api_key",
        "organization",
        "workspace",
        "adopted_by",
        "parked_reason",
        "rotation_revoke_pending",
        "created_at",
    )
    list_filter = ("rotation_revoke_pending", "parked_reason")
    search_fields = (
        "api_key__gateway_key_id",
        "api_key__name",
        "organization__name",
        "workspace__name",
    )
    readonly_fields = (
        "id",
        "mint_idempotency_key",
        "consent_at",
        "rotated_from",
        "rotation_overlap_until",
        "rotation_revoke_attempts",
        "parked_at",
        "created_at",
    )


@admin.register(AgentccEEVirtualServer)
class AgentccEEVirtualServerAdmin(admin.ModelAdmin):
    list_display = (
        "vs_id",
        "slug",
        "mode",
        "connection_id",
        "organization",
        "workspace",
        "detached_at",
        "created_at",
    )
    list_filter = ("mode",)
    search_fields = ("vs_id", "slug", "connection_id", "organization__name")
    readonly_fields = ("id", "created_at", "updated_at", "detached_at")


# --- Platform OAuth Apps & Managed Tool Pricing Admin Console -----------------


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

    @admin.action(description="Set markup to 0 bps (default, pass-through)")
    def action_set_markup_0_bps(self, request, queryset):
        self._bulk_set_markup(request, queryset, 0)

    @admin.action(description="Set markup to 1000 bps (10%)")
    def action_set_markup_1000_bps(self, request, queryset):
        self._bulk_set_markup(request, queryset, 1000)

    @admin.action(description="Set markup to 2000 bps (20%)")
    def action_set_markup_2000_bps(self, request, queryset):
        self._bulk_set_markup(request, queryset, 2000)

    @admin.action(description="Set markup to 2500 bps (25%)")
    def action_set_markup_2500_bps(self, request, queryset):
        self._bulk_set_markup(request, queryset, 2500)


class _ManagedVendorKeyAdminForm(forms.ModelForm):
    plaintext_api_key = forms.CharField(
        required=False,
        widget=forms.PasswordInput(render_value=False),
        label="API key (write-only)",
        help_text=(
            "Paste a new upstream API key to encrypt and store. Stored encrypted "
            "via CredentialManager and never shown again."
        ),
    )

    class Meta:
        model = AgentccManagedUpstreamKey
        exclude = ("encrypted_key", "key_hash")

    def clean(self):
        cleaned_data = super().clean() or {}
        raw_key = cleaned_data.get("plaintext_api_key")
        if raw_key:
            self.instance.encrypted_key = encrypt_token(raw_key)
            if not self.instance.key_hash:
                self.instance.key_hash = hashlib.sha256(
                    raw_key.encode("utf-8")
                ).hexdigest()[:16]
        elif not self.instance.encrypted_key:
            self.add_error(
                "plaintext_api_key",
                "An upstream API key is required when creating a managed key.",
            )
        return cleaned_data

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
