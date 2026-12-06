import hashlib

from django import forms
from django.contrib import admin, messages
from django.db import transaction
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
    readonly_fields = ("id", "created_at", "updated_at")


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
        cleaned_data = super().clean()
        if self._adding:
            return cleaned_data
        if cleaned_data.get(PAGE_VERSION_FIELD) != self._stored_version:
            raise forms.ValidationError(CONNECTOR_PAGE_STALE)
        return cleaned_data


@admin.register(MCPConnector)
class MCPConnectorAdmin(admin.ModelAdmin):
    form = MCPConnectorAdminForm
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
    # Verification and the discovered and enabled tools are set by discovery
    # against the connector's server only, never typed in here.
    readonly_fields = (
        "id",
        "created_at",
        "updated_at",
        "is_verified",
        "discovered_tools",
        "enabled_tool_names",
        "last_discovery_at",
    )
    # Credentials and the OAuth registration are only ever set by the sign-in
    # flow and the connector API: left out of the form, so they are neither
    # typed in nor shown here.
    exclude = (
        "auth_header_value",
        "oauth_access_token",
        "oauth_refresh_token",
        "oauth_token_expires_at",
        "oauth_client_id",
        "oauth_client_secret",
        "oauth_server_metadata",
        "oauth_code_verifier",
        "oauth_state",
    )

    def save_model(self, request, obj, form, change):
        if not change:
            super().save_model(request, obj, form, change)
            return
        # Only the fields this form changed are written, onto the row as it is
        # now (locked), and only if that row is still the one the page was
        # loaded with: an edit made elsewhere since then (a repoint through
        # the API, a sign-in) is never written back over. The form refuses
        # most such pages; the check here covers an edit landing after it.
        # A new server never inherits the old server's credentials or tools.
        changed = [
            name
            for name in (form.changed_data or ())
            if name != PAGE_VERSION_FIELD and name not in self.exclude
        ]
        if not changed:
            return
        with transaction.atomic():
            locked = MCPConnector.no_workspace_objects.select_for_update().get(
                pk=obj.pk
            )
            page_version = form.cleaned_data.get(PAGE_VERSION_FIELD)
            if page_version != connector_page_version(locked):
                obj._page_stale = True
                self.message_user(request, CONNECTOR_PAGE_STALE, level=messages.ERROR)
                return
            target = (locked.server_url, locked.transport)
            for name in changed:
                setattr(locked, name, getattr(obj, name))
            fields = list(changed)
            if (locked.server_url, locked.transport) != target:
                fields += locked.clear_credentials()
                fields += locked.reset_verification()
            locked.save(update_fields=[*dict.fromkeys(fields), "updated_at"])

    def log_change(self, request, obj, message):
        # Nothing was saved: no "changed" entry in the admin history.
        if getattr(obj, "_page_stale", False):
            return None
        return super().log_change(request, obj, message)

    def response_change(self, request, obj):
        # Nothing was saved: back to the change page with the error only,
        # not the usual "changed successfully".
        if getattr(obj, "_page_stale", False):
            return HttpResponseRedirect(request.path)
        return super().response_change(request, obj)
