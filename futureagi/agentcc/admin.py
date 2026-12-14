from functools import partial

from django.contrib import admin
from django.db import transaction
from django.utils import timezone

from agentcc.models import (
    AgentccAPIKey,
    AgentccBlocklist,
    AgentccCustomPropertySchema,
    AgentccGuardrailFeedback,
    AgentccGuardrailPolicy,
    AgentccProject,
    AgentccRequestLog,
    AgentccRoutingPolicy,
    AgentccSession,
    AgentccWebhook,
    AgentccWebhookEvent,
)
from agentcc.services import auth_bridge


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
    readonly_fields = ("created_at", "updated_at")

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

    def _soft_delete_key(self, obj: AgentccAPIKey) -> None:
        """Revoke and soft-delete ``obj`` locally; the gateway hears after commit.

        The row is kept (REVOKED, deleted) so the key stays out of gateway
        bulk sync even when the gateway cannot be reached right now.
        """
        obj.status = AgentccAPIKey.REVOKED
        obj.deleted = True
        if obj.deleted_at is None:
            obj.deleted_at = timezone.now()
        obj.save(update_fields=["status", "deleted", "deleted_at", "updated_at"])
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
    readonly_fields = ("created_at", "updated_at")


@admin.register(AgentccWebhookEvent)
class AgentccWebhookEventAdmin(admin.ModelAdmin):
    list_display = ("event_type", "webhook", "status", "attempts", "created_at")
    list_filter = ("status", "event_type")
    search_fields = ("event_type",)
    readonly_fields = ("created_at", "updated_at")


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
