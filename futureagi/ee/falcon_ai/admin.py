import hashlib
import json

from django import forms
from django.contrib import admin, messages
from django.db import router, transaction
from django.http import HttpResponseRedirect

from ee.falcon_ai.models import (
    Conversation,
    FalconFile,
    FalconMemory,
    FalconUsage,
    MCPConnector,
    Message,
    Skill,
)
from ee.falcon_ai.snapshot_results import scrub_message_tool_calls


@admin.register(Conversation)
class ConversationAdmin(admin.ModelAdmin):
    list_display = ("id", "title", "user", "organization", "workspace", "created_at")
    list_filter = ("organization", "created_at")
    search_fields = ("title", "user__email")
    readonly_fields = ("id", "created_at", "updated_at")


@admin.register(Message)
class MessageAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "conversation",
        "role",
        "feedback",
        "token_count",
        "created_at",
    )
    list_filter = ("role", "feedback", "created_at")
    search_fields = ("content",)
    # Never bind the stored result JSON to a form, including on submitted POSTs.
    fields = (
        "deleted",
        "deleted_at",
        "conversation",
        "role",
        "content",
        "thoughts",
        "display_tool_calls",
        "completion_card",
        "files",
        "feedback",
        "token_count",
        "input_tokens",
        "output_tokens",
        "model_used",
        "latency_ms",
        "id",
        "created_at",
        "updated_at",
    )
    readonly_fields = ("id", "created_at", "updated_at", "display_tool_calls")

    @admin.display(description=Message._meta.get_field("tool_calls").verbose_name)
    def display_tool_calls(self, obj):
        # Return ordinary text: Django escapes it at the read-only HTML boundary.
        return json.dumps(scrub_message_tool_calls(obj.tool_calls if obj else []))


@admin.register(FalconUsage)
class FalconUsageAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "conversation",
        "user",
        "model_used",
        "input_tokens",
        "output_tokens",
        "tool_calls_count",
        "created_at",
    )
    list_filter = ("model_used", "created_at")
    readonly_fields = ("id", "created_at")


@admin.register(Skill)
class SkillAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "name",
        "slug",
        "is_builtin",
        "is_active",
        "organization",
        "created_at",
    )
    list_filter = ("is_builtin", "is_active", "organization")
    search_fields = ("name", "slug", "description")
    readonly_fields = ("id", "created_at", "updated_at")
    prepopulated_fields = {"slug": ("name",)}


@admin.register(FalconMemory)
class FalconMemoryAdmin(admin.ModelAdmin):
    list_display = ("id", "key", "value_preview", "source", "workspace", "created_at")
    list_filter = ("source", "workspace", "created_at")
    search_fields = ("key", "value")
    readonly_fields = ("id", "created_at", "updated_at")

    def value_preview(self, obj):
        return obj.value[:80] if obj.value else ""

    value_preview.short_description = "Value"


@admin.register(FalconFile)
class FalconFileAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "name",
        "size",
        "content_type",
        "user",
        "organization",
        "created_at",
    )
    list_filter = ("content_type", "created_at")
    search_fields = ("name", "storage_key")
    readonly_fields = ("id", "created_at")


CONNECTOR_PAGE_STALE = (
    "This connector changed after the page was loaded. Reload and try again."
)
PAGE_VERSION_FIELD = "page_version"


def connector_page_version(connector) -> str:
    """A short digest of the connector as stored: when it was last saved and
    the server it points at. Any save through the API or the sign-in and
    discovery flows moves ``updated_at``, so the digest changes with it."""
    updated_at = connector.updated_at.isoformat() if connector.updated_at else ""
    joined = "\n".join([updated_at, connector.server_url, connector.transport])
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


class MCPConnectorAdminForm(forms.ModelForm):
    """Carries the version of the connector the page was loaded with, so a
    page loaded before another edit cannot save over that edit."""

    page_version = forms.CharField(widget=forms.HiddenInput, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._adding = self.instance._state.adding
        # On a change this is the row as read for this request: the page is
        # rendered from it on GET, and on POST it is the row as stored now.
        self._stored_version = (
            None if self._adding else connector_page_version(self.instance)
        )
        if not self._adding:
            self.fields[PAGE_VERSION_FIELD].required = True
            self.fields[PAGE_VERSION_FIELD].initial = self._stored_version

    def clean(self):
        super().clean()
        if self._adding:
            return self.cleaned_data
        if self.cleaned_data.get(PAGE_VERSION_FIELD) != self._stored_version:
            raise forms.ValidationError(CONNECTOR_PAGE_STALE)
        return self.cleaned_data


@admin.register(MCPConnector)
class MCPConnectorAdmin(admin.ModelAdmin):
    # Refuses a page loaded before another edit of the connector.
    form = MCPConnectorAdminForm
    exclude = (
        "auth_header_value",
        "oauth_client_secret",
        "oauth_access_token",
        "oauth_refresh_token",
        "oauth_code_verifier",
        "oauth_state",
    )
    list_display = (
        "id",
        "name",
        "server_url",
        "transport",
        "auth_type",
        "is_active",
        "is_verified",
        "workspace",
        "created_at",
    )
    list_filter = ("transport", "auth_type", "is_active", "is_verified", "created_at")
    search_fields = ("name", "server_url")
    readonly_fields = (
        "id",
        "created_at",
        "updated_at",
        "credential_generation",
        "server_url",
        "transport",
        "auth_type",
        "auth_header_name",
        "auth_header_value",
        "oauth_client_id",
        "oauth_client_secret",
        "oauth_server_metadata",
        "oauth_access_token",
        "oauth_refresh_token",
        "oauth_token_expires_at",
        "oauth_code_verifier",
        "oauth_state",
        "is_verified",
    )
    # Readonly credential columns are NOT rendered either (including ciphertext).
    # The page version is a hidden field: the page must post it back.
    fields = (
        "id",
        "name",
        "is_active",
        "server_url",
        "is_verified",
        "created_at",
        "updated_at",
        PAGE_VERSION_FIELD,
    )

    def has_add_permission(self, request):
        return False

    def save_model(self, request, obj, form, change):
        from django.core.exceptions import PermissionDenied

        from ee.falcon_ai.oauth_registration import save_connector

        if not change:
            raise PermissionDenied("Connector creation requires the connector API")
        # The edit was made for the server the page showed: a repoint landing
        # after the form check is not saved over. Other credential writes in
        # between are fine, as only name and is_active are written.
        target = (obj.server_url, obj.transport)
        alias = router.db_for_write(MCPConnector)
        with transaction.atomic(using=alias):
            locked = (
                MCPConnector._base_manager.using(alias)
                .select_for_update()
                .filter(pk=obj.pk)
                .first()
            )
            if locked is not None and (locked.server_url, locked.transport) != target:
                obj._page_stale = True
                self.message_user(request, CONNECTOR_PAGE_STALE, level=messages.ERROR)
                return
            save_connector(
                obj,
                {
                    name: getattr(obj, name)
                    for name in ("name", "is_active")
                    if name in form.changed_data
                },
                fresh_metadata=True,
            )

    def log_change(self, request, obj, message):
        # Nothing was saved: no "changed" entry in the admin history.
        if getattr(obj, "_page_stale", False):
            return None
        return super().log_change(request, obj, message)

    def response_change(self, request, obj):
        # Nothing was saved: back to the change page with the error only.
        if getattr(obj, "_page_stale", False):
            return HttpResponseRedirect(request.path)
        return super().response_change(request, obj)

    def delete_queryset(self, request, queryset):
        from ee.falcon_ai.disconnect import disconnect_mcp

        for connector in queryset.iterator():
            disconnect_mcp(connector)
