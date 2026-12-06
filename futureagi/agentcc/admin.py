import copy
from typing import Any

from django import forms
from django.contrib import admin
from django.core.exceptions import ValidationError

from agentcc.models import (
    AgentccAPIKey,
    AgentccBlocklist,
    AgentccCustomPropertySchema,
    AgentccGuardrailFeedback,
    AgentccGuardrailPolicy,
    AgentccOrgConfig,
    AgentccProject,
    AgentccRequestLog,
    AgentccRoutingPolicy,
    AgentccSession,
    AgentccWebhook,
    AgentccWebhookEvent,
)
from agentcc.serializers.org_config import (
    MissingEvalId,
    prepare_global_policy_eval_ids,
    prepare_key_policy_eval_ids,
)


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
        # a copy. Admin saves neither sync nor push: the next push runs it.
        before = None if self.instance._state.adding else self.instance
        after = copy.copy(self.instance)
        after.organization_id = data["organization"].pk
        for field in (
            "name",
            "scope",
            "checks",
            "is_active",
            "priority",
            "applied_keys",
            "runs_on_gateway",
            "deleted",
        ):
            if field in data:
                setattr(after, field, data[field])
        global_ = AgentccGuardrailPolicy.SCOPE_GLOBAL
        orgs = {
            policy.organization_id
            for policy in (before, after)
            if policy is not None and policy.scope == global_
        }
        try:
            prepare_key_policy_eval_ids(after, before)
            for org_id in orgs:
                # The next sync replaces what the active config runs now.
                config = AgentccOrgConfig.no_workspace_objects.filter(
                    organization_id=org_id, is_active=True, deleted=False
                ).first()
                running = config.guardrails if config else {}
                prepare_global_policy_eval_ids(org_id, after, running, before=before)
        except MissingEvalId as exc:
            message = f"{exc.field}: {exc.default_detail}"
            self.add_error(None, ValidationError(message, code=exc.default_code))
        return data


@admin.register(AgentccGuardrailPolicy)
class AgentccGuardrailPolicyAdmin(admin.ModelAdmin):
    form = AgentccGuardrailPolicyForm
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
