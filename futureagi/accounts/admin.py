import logging
from functools import partial

from django import forms
from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.forms import AdminPasswordChangeForm, UserChangeForm
from django.core.cache import caches
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import URLValidator
from django.db import transaction
from django.db.models import Case, IntegerField, Q, Value, When
from django.http import HttpResponseNotAllowed, HttpResponseRedirect, JsonResponse
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join

from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.blocked_email_domain import BlockedEmailDomain
from accounts.models.gcp_marketplace import (
    GCPMarketplaceEntitlement,
    GCPMarketplaceUsageCheckpoint,
    GCPUsageReportStatus,
)
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.service_grant import ServiceGrant
from accounts.models.user import DEACTIVATION_SOURCE_STAFF
from accounts.models.waitlist import (
    WaitlistEntry,
    WaitlistRejectionReason,
    WaitlistSettings,
    WaitlistStatus,
)
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.hard_erase_admin import HardEraseAdminMixin
from accounts.services.sos_service import build_sos_handoff_url
from accounts.waitlist import services as waitlist_services
from accounts.waitlist.gate import waitlist_env_enabled
from tfc.constants.email import normalize_email_domain
from tfc.constants.levels import Level

from .models import (
    Organization,
    OrgApiKey,
    User,
)

LAST_USABLE_OWNER_REFUSAL = (
    "Cannot deactivate or delete the last active Owner of an organization "
    "({orgs}): its system API keys would have no usable Owner."
)
SYSTEM_KEY_NO_OWNER_REFUSAL = (
    "Cannot enable a system API key for an organization that has no active Owner."
)


def _organization_has_usable_owner(
    organization, *, exclude_user_ids: set | None = None
) -> bool:
    """Return True when ``organization`` has at least one active Owner account."""
    if organization is None:
        return False
    excluded = exclude_user_ids or set()
    owner_q = Q(level__gte=Level.OWNER) | Q(level__isnull=True, role="Owner")
    if (
        OrganizationMembership.all_objects.filter(
            owner_q,
            organization=organization,
            is_active=True,
            deleted=False,
            user__is_active=True,
        )
        .exclude(user_id__in=excluded)
        .exists()
    ):
        return True

    # Legacy accounts without any membership row in this organization.
    member_user_ids = OrganizationMembership.all_objects.filter(
        organization=organization
    ).values_list("user_id", flat=True)
    return (
        User.objects.filter(
            organization=organization,
            organization_role="Owner",
            is_active=True,
        )
        .exclude(pk__in=member_user_ids)
        .exclude(pk__in=excluded)
        .exists()
    )


def _orgs_losing_last_usable_owner(users) -> list[Organization]:
    """Return organizations that would have no active Owner if ``users`` were deactivated/deleted."""
    user_list = list(users)
    if not user_list:
        return []
    user_ids = {u.pk for u in user_list if u.pk is not None}
    if not user_ids:
        return []
    owner_q = Q(level__gte=Level.OWNER) | Q(level__isnull=True, role="Owner")
    org_ids = set(
        OrganizationMembership.all_objects.filter(
            owner_q,
            user_id__in=user_ids,
            is_active=True,
            deleted=False,
        ).values_list("organization_id", flat=True)
    )
    for u in user_list:
        if u.organization_id and u.organization_role == "Owner":
            org_ids.add(u.organization_id)
    if not org_ids:
        return []
    affected: list[Organization] = []
    for org in Organization.objects.filter(pk__in=org_ids).order_by("name"):
        if not _organization_has_usable_owner(org, exclude_user_ids=user_ids):
            affected.append(org)
    return affected


class CustomUserAdminChangeForm(UserChangeForm):
    """Refuses deactivating an organization's last active Owner."""

    def clean(self):
        cleaned_data = super().clean() or {}
        if (
            self.instance.pk
            and self.instance.is_active
            and cleaned_data.get("is_active") is False
        ):
            orgs = _orgs_losing_last_usable_owner([self.instance])
            if orgs:
                names = ", ".join(org.name for org in orgs)
                raise forms.ValidationError(
                    LAST_USABLE_OWNER_REFUSAL.format(orgs=names)
                )
        return cleaned_data


@admin.register(Organization)
class OrganizationAdmin(HardEraseAdminMixin, admin.ModelAdmin):
    list_display = [
        "name",
        "display_name",
        "is_new",
        "created_at",
        "member_count",
        "workspace_count",
        "ws_enabled",
        "id",
    ]
    list_filter = ["is_new", "created_at", "ws_enabled", "waitlist_gated", "id"]
    search_fields = ["name", "display_name", "id"]
    # Only the waitlist actions change the gate, with an audit row.
    readonly_fields = ["id", "created_at", "waitlist_gated"]
    ordering = ["-created_at"]

    def member_count(self, obj):
        return obj.members.count()

    member_count.short_description = "Members"

    # Organizations are not deleted from the admin: deleting the row clears the
    # original organization of every account that started in it.
    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    def workspace_count(self, obj):
        return obj.workspaces.count()

    workspace_count.short_description = "Workspaces"


@admin.register(User)
class CustomUserAdmin(HardEraseAdminMixin, UserAdmin):
    form = CustomUserAdminChangeForm
    list_display = [
        "email",
        "name",
        "organization",
        "organization_role",
        "is_active",
        "is_staff",
        "created_at",
    ]
    list_filter = [
        "is_active",
        "is_staff",
        "organization_role",
        "created_at",
        "organization",
    ]
    search_fields = ["email", "name"]
    ordering = ["-created_at"]

    fieldsets = (
        (None, {"fields": ("email", "password")}),
        (
            "Personal info",
            {"fields": ("name", "organization", "organization_role", "invited_by")},
        ),
        (
            "Permissions",
            {
                "fields": (
                    "is_active",
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                )
            },
        ),
        ("Important dates", {"fields": ("last_login", "created_at")}),
        ("Additional", {"fields": ("config",)}),
    )

    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": (
                    "email",
                    "name",
                    "password1",
                    "password2",
                    "organization",
                    "organization_role",
                ),
            },
        ),
    )

    readonly_fields = ["id", "created_at", "last_login"]

    def get_queryset(self, request):
        return (
            super().get_queryset(request).select_related("organization", "invited_by")
        )

    # Accounts are turned off, not deleted: untick "active" instead. Deleting a
    # row also deletes everything that cascades from it.
    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    class _PasswordOnlyAdminChangeForm(AdminPasswordChangeForm):
        def save(self, commit=True):
            password = self.cleaned_data["password1"]
            self.user.set_password(password)
            if commit:
                from django.core.cache import cache as default_cache

                from accounts.services.two_factor_challenge import (
                    invalidate_challenges,
                )
                from sockets.membership import revalidate_user_sockets

                with transaction.atomic():
                    User.objects.select_for_update(no_key=True).filter(
                        pk=self.user.pk
                    ).exists()
                    invalidate_challenges(self.user)
                    self.user.save(update_fields=["password"])

                    refresh_ids = list(
                        AuthToken.objects.filter(
                            user=self.user,
                            is_active=True,
                            auth_type=AuthTokenType.REFRESH.value,
                        ).values_list("id", flat=True)
                    )
                    AuthToken.objects.filter(id__in=refresh_ids).update(is_active=False)

                    access_ids = list(
                        AuthToken.objects.filter(
                            user=self.user,
                            is_active=True,
                            auth_type=AuthTokenType.ACCESS.value,
                        ).values_list("id", flat=True)
                    )
                    AuthToken.objects.filter(id__in=access_ids).update(is_active=False)

                    revalidate_user_sockets(self.user.pk)

                try:
                    for refresh_id in refresh_ids:
                        default_cache.delete(f"refresh_token_{refresh_id}")
                    for access_id in access_ids:
                        default_cache.delete(f"access_token_{access_id}")
                except Exception:  # noqa: BLE001 - DB revocation already committed
                    logging.getLogger(__name__).warning(
                        "admin_password_change_cache_evict_failed user_id=%s",
                        self.user.pk,
                        exc_info=True,
                    )
                finally:
                    try:
                        invalidate_challenges(self.user)
                    except Exception:  # noqa: BLE001 - DB revocation already committed
                        logging.getLogger(__name__).warning(
                            "admin_password_change_challenge_invalidate_failed user_id=%s",
                            self.user.pk,
                            exc_info=True,
                        )
            return self.user

    change_password_form = _PasswordOnlyAdminChangeForm

    def delete_model(self, request, obj):
        orgs = _orgs_losing_last_usable_owner([obj])
        if orgs:
            names = ", ".join(org.name for org in orgs)
            raise PermissionDenied(LAST_USABLE_OWNER_REFUSAL.format(orgs=names))
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        orgs = _orgs_losing_last_usable_owner(queryset)
        if orgs:
            names = ", ".join(org.name for org in orgs)
            raise PermissionDenied(LAST_USABLE_OWNER_REFUSAL.format(orgs=names))
        super().delete_queryset(request, queryset)

    def save_model(self, request, obj, form, change):
        if change and not obj.is_active:
            # Unticking "active" on an account that is on records staff as
            # the ones who turned it off, so no organization turns it back on
            # through Reactivate. An account already off keeps its source.
            obj.deactivate_account(DEACTIVATION_SOURCE_STAFF)
        if change and (form is None or "config" not in form.changed_data):
            with transaction.atomic():
                live_config = (
                    User.objects.select_for_update(of=("self",))
                    .filter(pk=obj.pk)
                    .values_list("config", flat=True)
                    .first()
                )
                if live_config is not None:
                    obj.config = live_config
                super().save_model(request, obj, form, change)
            return
        super().save_model(request, obj, form, change)


@admin.register(Workspace)
class WorkspaceAdmin(admin.ModelAdmin):
    list_display = [
        "name",
        "display_name",
        "organization",
        "is_active",
        "is_default",
        "created_by",
        "created_at",
    ]
    list_filter = ["is_active", "is_default", "created_at", "organization"]
    search_fields = ["name", "display_name", "description"]
    readonly_fields = ["id", "created_at"]
    ordering = ["-created_at"]

    fieldsets = (
        (None, {"fields": ("name", "display_name", "description")}),
        ("Organization", {"fields": ("organization", "created_by")}),
        (
            "Status",
            {
                "fields": ("is_active", "is_default"),
                "description": (
                    "Where Omega is connected, switching a workspace off also erases "
                    "its Omega data for good 30 minutes later. Switch it back on "
                    "before then to keep that data."
                ),
            },
        ),
        ("Metadata", {"fields": ("id", "created_at")}),
    )

    def get_queryset(self, request):
        return (
            super().get_queryset(request).select_related("organization", "created_by")
        )

    # Workspaces are deactivated or soft-deleted rather than removed from the
    # admin, so child datasets, evaluations, and usage rows are not cascaded.
    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions


@admin.register(WorkspaceMembership)
class WorkspaceMembershipAdmin(admin.ModelAdmin):
    list_display = [
        "user",
        "workspace",
        "role",
        "is_active",
        "invited_by",
        "created_at",
    ]
    list_filter = ["role", "is_active", "created_at", "workspace__organization"]
    search_fields = ["user__email", "user__name", "workspace__name"]
    readonly_fields = ["id", "created_at"]
    ordering = ["-created_at"]

    fieldsets = (
        (None, {"fields": ("user", "workspace", "role")}),
        ("Status", {"fields": ("is_active", "invited_by")}),
        ("Metadata", {"fields": ("id", "created_at")}),
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("user", "workspace", "invited_by")
        )


@admin.register(OrganizationMembership)
class OrganizationMembershipAdmin(admin.ModelAdmin):
    list_display = [
        "user",
        "organization",
        "role",
        "is_active",
        "invited_by",
        "joined_at",
        "created_at",
    ]
    list_filter = ["role", "is_active", "joined_at", "created_at"]
    search_fields = ["user__email", "user__name", "organization__name"]
    readonly_fields = ["id", "joined_at", "created_at"]
    ordering = ["-created_at"]

    fieldsets = (
        (None, {"fields": ("user", "organization", "role")}),
        ("Status", {"fields": ("is_active", "invited_by")}),
        ("Timestamps", {"fields": ("joined_at", "created_at")}),
        ("Metadata", {"fields": ("id",)}),
    )

    def get_readonly_fields(self, request, obj=None):
        fields = list(super().get_readonly_fields(request, obj))
        if obj is not None:
            for field_name in ("user", "organization"):
                if field_name not in fields:
                    fields.append(field_name)
        return fields

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("user", "organization", "invited_by")
        )

    def save_model(self, request, obj, form, change):
        if change and "is_active" in form.changed_data and not obj.is_active:
            from django.db import transaction

            with transaction.atomic():
                super().save_model(request, obj, form, change)
                deactivated_ws_ids = list(
                    WorkspaceMembership.no_workspace_objects.filter(
                        user_id=obj.user_id,
                        workspace__organization_id=obj.organization_id,
                        is_active=True,
                    ).values_list("workspace_id", flat=True)
                )
                WorkspaceMembership.no_workspace_objects.filter(
                    user_id=obj.user_id,
                    workspace__organization_id=obj.organization_id,
                    is_active=True,
                ).update(is_active=False)
                if deactivated_ws_ids:
                    from accounts.signals.membership_signals import (
                        schedule_virtual_bundle_group_resync,
                    )

                    schedule_virtual_bundle_group_resync(
                        obj.organization_id, workspace_ids=deactivated_ws_ids
                    )
            return
        super().save_model(request, obj, form, change)


DELETED_WHILE_OPEN = (
    "This API key was deleted while the form was open; the changes were not saved."
)


class OrgApiKeyAdminForm(forms.ModelForm):
    """Refuses to submit an edit of a key deleted since the form was opened."""

    class Meta:
        model = OrgApiKey
        exclude = ("secret_key", "secret_key_hash", "secret_key_hint")

    def clean(self):
        cleaned_data = super().clean() or {}
        deleted = OrgApiKey.all_objects.filter(pk=self.instance.pk, deleted=True)
        if self.instance.pk and deleted.exists():
            raise forms.ValidationError(DELETED_WHILE_OPEN)
        key_type = cleaned_data.get("type")
        enabled = cleaned_data.get("enabled")
        organization = cleaned_data.get("organization")
        if (
            key_type == "system"
            and enabled
            and organization is not None
            and not _organization_has_usable_owner(organization)
        ):
            raise forms.ValidationError(SYSTEM_KEY_NO_OWNER_REFUSAL)
        return cleaned_data


@admin.register(OrgApiKey)
class OrgApiKeyAdmin(admin.ModelAdmin):
    list_display = [
        "name",
        "organization",
        "type",
        "enabled",
        "expires_at",
        "user",
        "workspace",
        "created_at",
    ]
    list_filter = ["type", "enabled", "created_at", "organization"]
    search_fields = ["name", "organization__name", "user__email"]
    readonly_fields = ["id", "api_key", "masked_secret_key", "created_at"]
    ordering = ["-created_at"]

    fieldsets = (
        (None, {"fields": ("name", "organization", "type")}),
        ("Access Control", {"fields": ("user", "workspace")}),
        ("Status", {"fields": ("enabled", "expires_at")}),
        ("Keys", {"fields": ("api_key", "masked_secret_key")}),
        ("Metadata", {"fields": ("id", "created_at")}),
    )

    @admin.display(description="Secret key")
    def masked_secret_key(self, obj):
        from model_hub.models.api_key import mask_key

        if getattr(obj, "secret_key_hint", None):
            return obj.secret_key_hint
        if obj.secret_key:
            return mask_key(obj.secret_key)
        return "****"

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("organization", "user", "workspace")
        )

    form = OrgApiKeyAdminForm

    def save_model(self, request, obj, form, change):
        if not change:
            super().save_model(request, obj, form, change)
            return
        # The form loaded the row earlier, so a plain save would write its
        # stale ``deleted`` flag over a delete made in the meantime. Re-read the
        # row under a lock and write only the fields the form changed. The
        # manager reads by key alone (no workspace scope, whose outer join
        # Postgres cannot lock) and skips deleted rows.
        with transaction.atomic():
            current = (
                OrgApiKey.no_workspace_objects.select_for_update()
                .filter(pk=obj.pk)
                .first()
            )
            if current is None:
                request._org_api_key_save_refused = True
                self.message_user(request, DELETED_WHILE_OPEN, messages.ERROR)
                return
            if form is None:
                obj.save()
                return
            changed = [
                name
                for name in form.changed_data
                if name in {field.name for field in OrgApiKey._meta.concrete_fields}
            ]
            if changed:
                obj.save(update_fields=[*changed, "updated_at"])

    def delete_queryset(self, request, queryset):
        from accounts.key_cache import publish_key_revocation

        with transaction.atomic():
            pairs = list(queryset.values_list("api_key", "secret_key"))
            super().delete_queryset(request, queryset)
            for api_key, secret_key in pairs:
                if api_key:
                    transaction.on_commit(
                        partial(publish_key_revocation, api_key, secret_key)
                    )

    def response_change(self, request, obj):
        # A save refused above leaves only its error message: no "changed
        # successfully" after it, and back to the list, as the key is gone.
        if getattr(request, "_org_api_key_save_refused", False):
            return HttpResponseRedirect(
                reverse(
                    f"admin:{self.opts.app_label}_{self.opts.model_name}_changelist"
                )
            )
        return super().response_change(request, obj)


@admin.register(AuthToken)
class AuthTokenAdmin(admin.ModelAdmin):
    list_display = [
        "id",
        "user",
        "auth_type",
        "is_active",
        "last_used_at",
        "created_at",
    ]
    list_filter = ["auth_type", "is_active", "created_at", "last_used_at"]
    search_fields = ["user__email", "user__name"]
    readonly_fields = ["id", "created_at"]
    ordering = ["-created_at"]

    fieldsets = (
        (None, {"fields": ("user", "auth_type")}),
        ("Status", {"fields": ("is_active", "last_used_at")}),
        ("Metadata", {"fields": ("id", "created_at")}),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("user")


# Prefixes of keys named by keyed digests rather than by an email or address,
# with what the first digest of the key stands for. The blocked keys list shows
# these identifiers as short labels; its delete form carries the whole key.
_DIGEST_KEY_NAMES = {
    "login_block_v2:": "address + email",
    "login_attempts_v2:": "address + email",
    "account_block_v2:": "email",
    "account_attempts_v2:": "email",
    "auth-admission:": "address",
}
_HEX_DIGITS = frozenset("0123456789abcdef")


def _short_digest(part):
    """A digest as "digest" and its first twelve characters; any other part of
    an identifier (an admission route group) as it is."""
    bare = part.strip("{}")
    if len(bare) == 64 and set(bare) <= _HEX_DIGITS:
        return f"digest {bare[:12]}..."
    return part


def _readable_identifier(identifier, prefix):
    """The identifier of a listed key as the blocked keys list shows it.

    An email or address shows as it is. A digest identifier shows what its
    first digest stands for and the start of each digest, for example
    "email: digest 3f9a1c2e4b5d..."; an admission window's route group
    follows its address digest.
    """
    name = _DIGEST_KEY_NAMES.get(prefix)
    if name is None:
        return identifier
    parts = " / ".join(_short_digest(part) for part in identifier.split(":"))
    return f"{name}: {parts}"


class BlockedKeysAdmin(admin.ModelAdmin):
    """Custom admin view to manage blocked IPs and users in Redis.

    This is not backed by a Django model — it reads/deletes Redis keys directly.
    """

    KEY_PREFIXES = [
        # IP blocking (authentication.py - login/signup/token endpoints)
        ("blocked_ip_", "Blocked IP (Login/Signup)"),
        ("ip_requests_", "IP Request Log (legacy)"),
        ("sign_in_failures_", "Failed Sign-ins (per IP)"),
        ("signup_requests_", "Sign-up Request Log (per IP)"),
        # IP rate limiting (authentication.py - password reset)
        ("rate_limit_", "Rate Limited IP (Password Reset)"),
        ("rate_limit_requests_", "Rate Limit Request Log (Password Reset)"),
        # Sign-in counts and blocks (views/user.py - failed login), keyed on
        # digests. Listed before "login_attempts_", which also matches
        # "login_attempts_v2:" keys, so each key gets its own label.
        ("login_block_v2:", "Blocked Sign-in (Address + Email)"),
        ("login_attempts_v2:", "Failed Sign-ins (Address + Email)"),
        ("account_block_v2:", "Blocked Account (All Addresses)"),
        ("account_attempts_v2:", "Account Sign-in Attempts (All Addresses)"),
        # Admission windows of the account routes (AuthMonitoringMiddleware in
        # authentication.py), per address and per address and identity.
        ("auth-admission:", "Account Route Admission Window"),
        # User account blocks and counts written before the digest keys above
        ("user_blocked_", "Blocked User Account"),
        ("login_attempts_", "Failed Login Attempts"),
        # Auth monitoring middleware (tfc/middleware/auth_monitoring.py)
        ("failed_auth_", "Failed Auth Attempts (Middleware)"),
        # 2FA challenge rate limiting (services/two_factor_challenge.py)
        ("2fa_challenge:", "2FA Challenge"),
        ("2fa_challenge_attempts:", "2FA Challenge Attempts"),
        ("2fa_rate:", "2FA Rate Limit"),
        # Signup rate limiting (views/signup.py)
        ("activate_account_rate:", "Account Activation Rate Limit"),
    ]

    @staticmethod
    def _identifier_for(raw_key, prefix):
        """Return the identifier if `raw_key` is the cache key for `prefix`.

        Only a key the default cache itself builds for `prefix` + identifier
        matches, e.g. "futureagi:1:blocked_ip_192.168.1.1" for "blocked_ip_".
        Anything else, including keys that merely contain the prefix, gives
        None.
        """
        cache = caches["default"]
        base = str(cache.make_key(prefix))
        if not raw_key.startswith(base):
            return None
        identifier = raw_key[len(base) :]
        if not identifier or str(cache.make_key(prefix + identifier)) != raw_key:
            return None
        return identifier

    def _get_all_blocked_keys(self):
        """Scan Redis for all blocked/rate-limit keys."""
        from django_redis import get_redis_connection

        conn = get_redis_connection("default")
        results = []
        seen_keys = set()
        for prefix, label in self.KEY_PREFIXES:
            # Use SCAN instead of KEYS for safety on large Redis instances
            cursor = 0
            while True:
                cursor, keys = conn.scan(cursor, match=f"*:{prefix}*", count=200)
                for key in keys:
                    key_str = key.decode() if isinstance(key, bytes) else key
                    if key_str in seen_keys:
                        continue
                    # List only keys the delete action will accept.
                    identifier = self._identifier_for(key_str, prefix)
                    if identifier is None:
                        continue
                    seen_keys.add(key_str)
                    ttl = conn.ttl(key)
                    results.append(
                        {
                            "raw_key": key_str,
                            "type": label,
                            "identifier": _readable_identifier(identifier, prefix),
                            "ttl": ttl if ttl > 0 else "No expiry",
                        }
                    )
                if cursor == 0:
                    break
        return results

    def get_urls(self):
        urls = [
            path(
                "",
                self.admin_site.admin_view(self.blocked_keys_view),
                name="accounts_blockedkeyproxy_changelist",
            ),
            path(
                "delete/",
                self.admin_site.admin_view(self.delete_key_view),
                name="accounts_blockedkeyproxy_delete",
            ),
        ]
        return urls

    def blocked_keys_view(self, request):
        from django.middleware.csrf import get_token

        if not self.has_view_permission(request):
            raise PermissionDenied("Blocked keys require superuser access.")

        keys = self._get_all_blocked_keys()
        csrf_token = get_token(request)

        # Build table rows using format_html for XSS safety
        badge_class_map = {
            "Blocked IP (Login/Signup)": "badge-ip",
            "IP Request Log (Login/Signup)": "badge-rate",
            "Rate Limited IP (Password Reset)": "badge-rate",
            "Rate Limit Request Log (Password Reset)": "badge-rate",
            "Blocked Sign-in (Address + Email)": "badge-user",
            "Failed Sign-ins (Address + Email)": "badge-attempts",
            "Blocked Account (All Addresses)": "badge-user",
            "Account Sign-in Attempts (All Addresses)": "badge-attempts",
            "Account Route Admission Window": "badge-rate",
            "Blocked User Account": "badge-user",
            "Failed Login Attempts": "badge-attempts",
            "Failed Auth Attempts (Middleware)": "badge-attempts",
            "2FA Challenge": "badge-user",
            "2FA Rate Limit": "badge-attempts",
            "Account Activation Rate Limit": "badge-rate",
        }
        row_fragments = []
        for entry in keys:
            badge_cls = badge_class_map.get(entry["type"], "badge-ip")
            ttl_display = (
                entry["ttl"] if entry["ttl"] == "No expiry" else f"{entry['ttl']}s"
            )
            row_fragments.append(
                format_html(
                    '<tr><td><span class="badge {}">{}</span></td><td><strong>{}</strong></td><td>{}</td>'
                    '<td><form method="post" action="delete/" style="display:inline" '
                    "onsubmit=\"return confirm('Delete this key?')\">"
                    '<input type="hidden" name="csrfmiddlewaretoken" value="{}">'
                    '<input type="hidden" name="key" value="{}">'
                    '<button type="submit" class="delete-btn" style="cursor:pointer;background:none;border:1px solid #e74c3c;'
                    'color:#e74c3c;font-weight:bold;padding:4px 12px;border-radius:4px;">Delete</button>'
                    "</form></td></tr>",
                    badge_cls,
                    entry["type"],
                    entry["identifier"],
                    ttl_display,
                    csrf_token,
                    entry["raw_key"],
                )
            )

        if not row_fragments:
            rows_html = format_html(
                '<tr><td colspan="4" style="text-align:center;padding:20px;">'
                "No blocked keys found.</td></tr>"
            )
        else:
            rows_html = format_html_join(
                "\n", "{}", ((frag,) for frag in row_fragments)
            )

        content = format_html(
            """
            <style>
                .blocked-keys-table {{ width:100%; border-collapse:collapse; border-radius:4px; overflow:hidden; }}
                .blocked-keys-table th, .blocked-keys-table td {{ padding:10px 16px; border-bottom:1px solid var(--border-color, #333); text-align:left; }}
                .blocked-keys-table th {{ background:var(--darkened-bg, #1a1a2e); color:var(--header-color, #a0a0b0); text-transform:uppercase; font-size:0.75rem; letter-spacing:0.05em; }}
                .blocked-keys-table td {{ color:var(--body-fg, #e0e0e0); }}
                .blocked-keys-table tr:hover td {{ background:var(--darkened-bg, #1a1a2e); }}
                .blocked-keys-table .delete-btn {{ color:#e74c3c; text-decoration:none; font-weight:bold; padding:4px 12px; border:1px solid #e74c3c; border-radius:4px; }}
                .blocked-keys-table .delete-btn:hover {{ background:#e74c3c; color:#fff; }}
                .blocked-keys-table .badge {{ display:inline-block; padding:3px 8px; border-radius:3px; font-size:0.8rem; font-weight:500; }}
                .blocked-keys-table .badge-ip {{ background:#e74c3c33; color:#e74c3c; }}
                .blocked-keys-table .badge-user {{ background:#f39c1233; color:#f39c12; }}
                .blocked-keys-table .badge-rate {{ background:#3498db33; color:#3498db; }}
                .blocked-keys-table .badge-attempts {{ background:#9b59b633; color:#9b59b6; }}
            </style>
            <table class="blocked-keys-table">
                <thead>
                    <tr>
                        <th>Type</th>
                        <th>Identifier (IP / Email / Digest)</th>
                        <th>TTL</th>
                        <th>Action</th>
                    </tr>
                </thead>
                <tbody>{}</tbody>
            </table>
            """,
            rows_html,
        )

        context = {
            **self.admin_site.each_context(request),
            "title": "Blocked IPs & Users (Redis)",
            "content": content,
            "opts": type(
                "Opts", (), {"app_label": "accounts", "model_name": "blocked_keys"}
            )(),
        }
        return TemplateResponse(request, "admin/blocked_keys.html", context)

    def delete_key_view(self, request):
        from django.http import HttpResponseBadRequest, HttpResponseNotAllowed
        from django_redis import get_redis_connection

        if not self.has_delete_permission(request):
            raise PermissionDenied("Blocked keys require superuser access.")

        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])

        raw_key = request.POST.get("key", "")
        if not raw_key:
            return HttpResponseBadRequest("Missing key")

        # Accept only a key the cache builds for one of the listed prefixes.
        if not any(
            self._identifier_for(raw_key, prefix) is not None
            for prefix, _ in self.KEY_PREFIXES
        ):
            return HttpResponseBadRequest("Invalid key")

        conn = get_redis_connection("default")
        conn.delete(raw_key)
        self.message_user(request, f"Deleted key: {raw_key}")
        return HttpResponseRedirect("../")

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser


# Register the custom Redis admin view using a proxy model placeholder
class BlockedKeyProxy(User):
    class Meta:
        proxy = True
        verbose_name = "Blocked Key"
        verbose_name_plural = "Blocked IPs & Users (Redis)"


admin.site.register(BlockedKeyProxy, BlockedKeysAdmin)


def has_sos_access(user):
    """Whether `user` may start an SOS session.

    The admin exists for SOS support work, so staff status is the grant: any
    non-superuser staff account sees the SOS page and nothing else. Superusers
    keep the full admin.
    """
    return bool(user.is_authenticated and user.is_active and user.is_staff)


class SOSLoginAdmin(admin.ModelAdmin):
    """Custom admin view to start an SOS (support impersonation) session.

    Search for an active user and mint them a token pair, then hand off to the
    frontend's /sos route which stores the tokens and flips on SOS Mode. It is
    gated on the operator's own admin session, so the operator is identifiable
    and the handoff is audit-logged.

    Access requires an active staff account (`is_staff`) — see `has_sos_access`.
    Superusers qualify, since Django's admin already grants them staff status.
    """

    RESULT_LIMIT = 50

    def get_urls(self):
        return [
            path(
                "",
                self.admin_site.admin_view(self.sos_login_view),
                name="accounts_sosloginproxy_changelist",
            ),
            path(
                "login/",
                self.admin_site.admin_view(self.start_sos_session_view),
                name="accounts_sosloginproxy_login",
            ),
            path(
                "copy-link/",
                self.admin_site.admin_view(self.copy_sos_link_view),
                name="accounts_sosloginproxy_copy_link",
            ),
        ]

    def sos_login_view(self, request):
        if not has_sos_access(request.user):
            raise PermissionDenied("SOS login requires staff access.")

        query = request.GET.get("q", "").strip()
        users, total_count = [], 0

        if query:
            matches = (
                User.objects.filter(is_active=True, is_staff=False, is_superuser=False)
                .filter(
                    Q(email__icontains=query)
                    | Q(name__icontains=query)
                    | Q(organization__name__icontains=query)
                )
                .select_related("organization")
                .order_by("email")
            )
            total_count = matches.count()
            users = list(matches[: self.RESULT_LIMIT])

        context = {
            **self.admin_site.each_context(request),
            "title": "SOS Login (impersonate user)",
            "query": query,
            "users": users,
            "total_count": total_count,
            "limit": self.RESULT_LIMIT,
            "truncated": total_count > self.RESULT_LIMIT,
            "opts": type(
                "Opts", (), {"app_label": "accounts", "model_name": "sos_login"}
            )(),
        }
        return TemplateResponse(request, "admin/sos_login.html", context)

    def _build_sos_url(self, request, user_id, source):
        """Delegate to the SOS service; returns (url, error_message)."""
        return build_sos_handoff_url(user_id, source=source, operator=request.user)

    def start_sos_session_view(self, request):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])

        if not has_sos_access(request.user):
            self.message_user(
                request,
                "SOS login requires staff access.",
                messages.ERROR,
            )
            return HttpResponseRedirect("../")

        url, error = self._build_sos_url(
            request, request.POST.get("user_id", ""), "django_admin"
        )
        if error:
            self.message_user(request, error, messages.ERROR)
            return HttpResponseRedirect("../")

        return HttpResponseRedirect(url)

    def copy_sos_link_view(self, request):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])

        if not has_sos_access(request.user):
            return JsonResponse(
                {"error": "SOS login requires staff access."},
                status=403,
            )

        url, error = self._build_sos_url(
            request, request.POST.get("user_id", ""), "django_admin_copy_link"
        )
        if error:
            return JsonResponse({"error": error}, status=400)

        return JsonResponse({"url": url})

    def has_module_permission(self, request):
        return has_sos_access(request.user)

    def has_view_permission(self, request, obj=None):
        return has_sos_access(request.user)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class SOSLoginProxy(User):
    class Meta:
        proxy = True
        verbose_name = "SOS Login"
        verbose_name_plural = "SOS Login (impersonate user)"


admin.site.register(SOSLoginProxy, SOSLoginAdmin)


_original_get_app_list = admin.AdminSite.get_app_list


def _sos_only_app_list(self, request, app_label=None):
    """Restrict non-superusers to the SOS page.

    Without this, "staff sees only SOS" holds only because such accounts happen
    to carry no other model permissions. Filtering the index makes it a rule
    rather than an accident. Direct URLs are already refused by each admin's own
    permission checks.
    """
    app_list = _original_get_app_list(self, request, app_label)
    if request.user.is_superuser:
        return app_list

    for app in app_list:
        app["models"] = [
            model
            for model in app["models"]
            if model["object_name"] == SOSLoginProxy.__name__
        ]
    return [app for app in app_list if app["models"]]


admin.AdminSite.get_app_list = _sos_only_app_list


@admin.register(GCPMarketplaceEntitlement)
class GCPMarketplaceEntitlementAdmin(admin.ModelAdmin):
    list_display = [
        "entitlement_id",
        "organization",
        "plan_id",
        "status",
        "usage_reporting_id",
        "google_update_time",
    ]
    list_filter = ["status", "plan_id"]
    search_fields = ["entitlement_id", "usage_reporting_id", "organization__name"]
    readonly_fields = [field.name for field in GCPMarketplaceEntitlement._meta.fields]
    ordering = ["-updated_at"]


@admin.register(GCPMarketplaceUsageCheckpoint)
class GCPMarketplaceUsageCheckpointAdmin(admin.ModelAdmin):
    """Where a stuck PENDING window gets settled.

    PENDING past the reconcile threshold means Google was called and the
    outcome was never learned. Nothing resolves that automatically: a resend
    could bill the window twice. A person confirms against the Service
    Control logs and flips the status here, FAILED to resend it on the next
    hourly run or REPORTED to accept it as billed.
    """

    list_display = [
        "entitlement",
        "metric",
        "window_start",
        "window_end",
        "quantity_reported",
        "report_status",
        "updated_at",
    ]
    list_filter = ["report_status", "metric"]
    search_fields = ["entitlement__entitlement_id", "operation_id"]
    readonly_fields = [
        field.name
        for field in GCPMarketplaceUsageCheckpoint._meta.fields
        if field.name not in ("report_status", "error_detail")
    ]
    ordering = ["-updated_at"]
    actions = ["settle_as_billed", "settle_as_not_billed"]

    @admin.action(description="Settle as billed (Google recorded it)")
    def settle_as_billed(self, request, queryset):
        self._settle(request, queryset, GCPUsageReportStatus.REPORTED)

    @admin.action(description="Settle as not billed (resend next hourly run)")
    def settle_as_not_billed(self, request, queryset):
        self._settle(request, queryset, GCPUsageReportStatus.FAILED)

    def _settle(self, request, queryset, status):
        # PENDING only: releasing a REPORTED row resends a charge Google took.
        pending = queryset.filter(report_status=GCPUsageReportStatus.PENDING)
        skipped = queryset.count() - pending.count()
        billed = status == GCPUsageReportStatus.REPORTED
        reported_at = timezone.now() if billed else None
        settled = pending.update(
            report_status=status,
            reported_at=reported_at,
            error_detail=f"settled in admin by {request.user}",
            updated_at=timezone.now(),
        )
        self.message_user(request, f"Settled {settled} as {status}.", messages.SUCCESS)
        if skipped:
            self.message_user(
                request,
                f"Skipped {skipped} not pending; only an unknown outcome settles here.",
                messages.WARNING,
            )


@admin.register(ServiceGrant)
class ServiceGrantAdmin(admin.ModelAdmin):
    list_display = (
        "jti",
        "kind",
        "org",
        "user",
        "scope",
        "exp",
        "revoked_at",
        "revoked_reason",
    )
    list_filter = ("kind", "revoked_reason")
    search_fields = ("jti", "sub", "org", "user")
    readonly_fields = (
        "jti",
        "kind",
        "kid",
        "aud",
        "org",
        "workspace",
        "user",
        "via",
        "sub",
        "scope",
        "iat",
        "exp",
        "revoked_at",
        "revoked_reason",
        "agent_id",
        "attempt_id",
        "batch_ref",
        "model_ids",
        "ee",
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(BlockedEmailDomain)
class BlockedEmailDomainAdmin(admin.ModelAdmin):
    """Add a domain here to stop new sign-ups from it, and its subdomains, at once.

    Accounts that already exist on the domain are left alone; the "Existing
    users" field on a domain's page links to them for review. Invites are not
    affected, since a member chose whom to invite.
    """

    list_display = ("domain", "reason", "added_by", "created_at")
    search_fields = ("domain", "reason")
    readonly_fields = ("existing_users", "added_by", "created_at")
    fields = ("domain", "reason", "existing_users", "added_by", "created_at")
    ordering = ("domain",)

    def save_model(self, request, obj, form, change):
        if not change:
            obj.added_by = getattr(request.user, "email", "") or ""
        super().save_model(request, obj, form, change)

    @admin.display(description="Existing users")
    def existing_users(self, obj):
        # Shown on a domain's own page only: the list page would run this
        # unindexed suffix match once per row.
        if obj is None or not obj.pk or not obj.domain:
            return "-"
        count = User.objects.filter(
            Q(email__iendswith=f"@{obj.domain}") | Q(email__iendswith=f".{obj.domain}")
        ).count()
        if not count:
            return 0
        url = reverse("admin:accounts_user_changelist")
        return format_html('<a href="{}?q={}">{}</a>', url, obj.domain, count)


class _WaitlistAdminMixin(admin.ModelAdmin):
    """Hidden with the env switch off; actions need ``accounts.manage_waitlist``."""

    def has_module_permission(self, request) -> bool:
        return waitlist_env_enabled() and super().has_module_permission(request)

    def has_view_permission(self, request, obj=None) -> bool:
        return waitlist_env_enabled() and super().has_view_permission(request, obj)

    def has_delete_permission(self, request, obj=None) -> bool:
        return False

    def has_manage_waitlist_permission(self, request) -> bool:
        return bool(request.user.has_perm("accounts.manage_waitlist"))


@admin.register(WaitlistEntry)
class WaitlistEntryAdmin(_WaitlistAdminMixin, admin.ModelAdmin):
    list_display = [
        "user_email",
        "work_email",
        "user_role",
        "user_goals",
        "building_short",
        "stage",
        "needed_by",
        "status",
        "post_link",
        "joined",
    ]
    list_filter = ["status", "work_email", "stage", "needed_by", "user__role"]
    search_fields = ["user__email", "building"]
    list_select_related = ("user",)
    readonly_fields = [field.name for field in WaitlistEntry._meta.fields]
    actions = [
        "grant_access",
        "reject_post_unavailable",
        "reject_post_off_topic",
        "reject_post_other",
    ]

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(
                queue_rank=Case(
                    When(status=WaitlistStatus.PRIORITY_REVIEW, then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                )
            )
            .order_by("queue_rank", "-fit_score", "created_at")
        )

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        # Read-only; status changes only through the actions (audited).
        return False

    def get_urls(self):
        return [
            path(
                "<path:object_id>/run/<str:action>/",
                self.admin_site.admin_view(self.run_entry_action_view),
                name="accounts_waitlistentry_run_action",
            ),
            *super().get_urls(),
        ]

    def change_view(self, request, object_id, form_url="", extra_context=None):
        entry = self.get_object(request, object_id)
        extra_context = {
            **(extra_context or {}),
            "entry_actions": self._entry_actions(request, entry),
        }
        return super().change_view(request, object_id, form_url, extra_context)

    def _entry_actions(self, request, entry: WaitlistEntry | None) -> list[tuple]:
        """(name, label) of the list actions that apply to this entry's status."""
        if entry is None or entry.status == WaitlistStatus.GRANTED:
            return []
        applicable = (
            set(self.actions)
            if entry.status == WaitlistStatus.PRIORITY_REVIEW
            else {"grant_access"}
        )
        return [
            (name, entry_action[2])
            for name, entry_action in self.get_actions(request).items()
            if entry_action is not None and name in applicable
        ]

    def run_entry_action_view(self, request, object_id: str, action: str):
        """Run one list action on a single entry from its change page."""
        from django.http import Http404
        from django.urls import reverse

        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        if not self.has_view_permission(request):
            raise PermissionDenied
        # get_actions only holds the actions this user may run.
        actions = self.get_actions(request)
        action_entry = actions.get(action)
        if action not in self.actions or action_entry is None:
            raise PermissionDenied
        entry = self.get_object(request, object_id)
        if entry is None:
            raise Http404
        func = action_entry[0]
        func(self, request, self.get_queryset(request).filter(pk=entry.pk))
        return HttpResponseRedirect(
            reverse(
                "admin:accounts_waitlistentry_change",
                args=[entry.pk],
                current_app=self.admin_site.name,
            )
        )

    @admin.display(description="Email", ordering="user__email")
    def user_email(self, obj: WaitlistEntry) -> str:
        return obj.user.email

    @admin.display(description="Role", ordering="user__role")
    def user_role(self, obj: WaitlistEntry) -> str:
        return obj.user.role or "-"

    @admin.display(description="Goals")
    def user_goals(self, obj: WaitlistEntry) -> str:
        return ", ".join(str(goal) for goal in obj.user.goals or []) or "-"

    @admin.display(description="Building")
    def building_short(self, obj: WaitlistEntry) -> str:
        return obj.building[:80] or "-"

    @admin.display(description="Post")
    def post_link(self, obj: WaitlistEntry) -> str:
        if not obj.post_url:
            return "-"
        return format_html(
            '<a href="{}" target="_blank" rel="noopener noreferrer">{}</a>',
            obj.post_url,
            obj.post_url,
        )

    @admin.display(description="Joined", ordering="created_at")
    def joined(self, obj: WaitlistEntry):
        return obj.created_at

    @admin.action(description="Grant access", permissions=["manage_waitlist"])
    def grant_access(self, request, queryset) -> None:
        done = sum(
            waitlist_services.grant_entry(entry, actor=request.user)
            for entry in queryset
        )
        self._report(request, "Granted", done, len(queryset) - done)

    @admin.action(
        description="Reject post: deleted or not public",
        permissions=["manage_waitlist"],
    )
    def reject_post_unavailable(self, request, queryset) -> None:
        self._reject(request, queryset, WaitlistRejectionReason.POST_UNAVAILABLE)

    @admin.action(
        description="Reject post: not about what they're building",
        permissions=["manage_waitlist"],
    )
    def reject_post_off_topic(self, request, queryset) -> None:
        self._reject(request, queryset, WaitlistRejectionReason.OFF_TOPIC)

    @admin.action(description="Reject post: other", permissions=["manage_waitlist"])
    def reject_post_other(self, request, queryset) -> None:
        self._reject(request, queryset, WaitlistRejectionReason.OTHER)

    def _reject(self, request, queryset, reason: str) -> None:
        done = sum(
            waitlist_services.reject_entry(entry, actor=request.user, reason=reason)
            for entry in queryset
        )
        self._report(request, "Rejected", done, len(queryset) - done)

    def _report(self, request, verb: str, done: int, skipped: int) -> None:
        self.message_user(request, f"{verb} {done}.", messages.SUCCESS)
        if skipped:
            self.message_user(
                request,
                f"Skipped {skipped} (already granted, or not in priority review).",
                messages.WARNING,
            )


_https_only = URLValidator(schemes=["https"])


def normalize_allowed_domains(raw: str) -> list[str]:
    """One domain per line: strip, drop a leading ``@``, lowercase + IDNA."""
    domains: list[str] = []
    for line in raw.splitlines():
        entry = line.strip().removeprefix("@")
        if not entry:
            continue
        if any(ch in entry for ch in "/:@") or any(ch.isspace() for ch in entry):
            raise ValidationError(f"Not a domain: {entry}")
        domain = normalize_email_domain("@" + entry)
        if domain not in domains:
            domains.append(domain)
    return domains


class WaitlistSettingsForm(forms.ModelForm):
    allowed_domains = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 6}),
        required=False,
        help_text="One domain per line, exact match (acme.com is not sub.acme.com).",
    )

    class Meta:
        model = WaitlistSettings
        fields = ["book_call_url", "allowed_domains"]

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.initial["allowed_domains"] = "\n".join(self.instance.allowed_domains or [])

    def clean_book_call_url(self) -> str:
        url: str = self.cleaned_data.get("book_call_url", "")
        if url:
            _https_only(url)
        return url

    def clean_allowed_domains(self) -> list[str]:
        return normalize_allowed_domains(self.cleaned_data.get("allowed_domains", ""))


@admin.register(WaitlistSettings)
class WaitlistSettingsAdmin(_WaitlistAdminMixin, admin.ModelAdmin):
    form = WaitlistSettingsForm
    list_display = ["__str__", "enabled", "updated_at", "updated_by"]
    fields = ["enabled", "book_call_url", "allowed_domains", "updated_at", "updated_by"]
    readonly_fields = ["enabled", "updated_at", "updated_by"]
    actions = ["turn_waitlist_off", "turn_waitlist_on"]

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return waitlist_env_enabled() and super().has_change_permission(request, obj)

    def changelist_view(self, request, extra_context=None):
        WaitlistSettings.load()  # the single row exists, so the actions can select it
        return super().changelist_view(request, extra_context)

    def save_model(self, request, obj, form, change) -> None:
        # Only the form's fields: a stale ``enabled`` must never undo the kill switch.
        obj.updated_by = request.user
        obj.save(
            update_fields=[
                "book_call_url",
                "allowed_domains",
                "updated_by",
                "updated_at",
            ]
        )

    @admin.action(
        description="Turn waitlist off and give everyone access",
        permissions=["manage_waitlist"],
    )
    def turn_waitlist_off(self, request, queryset) -> None:
        with transaction.atomic():
            released = waitlist_services.set_waitlist_enabled(False, request.user)
            self.log_change(
                request,
                WaitlistSettings.objects.get(pk=1),
                f"Turned the waitlist off; released {released}.",
            )
        self.message_user(
            request,
            f"Waitlist off. Gave access to {released} waiting.",
            messages.SUCCESS,
        )

    @admin.action(
        description="Turn waitlist on (new signups only)",
        permissions=["manage_waitlist"],
    )
    def turn_waitlist_on(self, request, queryset) -> None:
        with transaction.atomic():
            waitlist_services.set_waitlist_enabled(True, request.user)
            self.log_change(
                request,
                WaitlistSettings.objects.get(pk=1),
                "Turned the waitlist on (new signups only).",
            )
        self.message_user(request, "Waitlist on for new signups.", messages.SUCCESS)
