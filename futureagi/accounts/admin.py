import structlog
from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin
from django.core.cache import caches
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.http import (
    HttpResponseBadRequest,
    HttpResponseForbidden,
    HttpResponseNotAllowed,
    HttpResponseRedirect,
    JsonResponse,
)
from django.template.response import TemplateResponse
from django.urls import path
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.html import format_html, format_html_join
from django.views.decorators.csrf import csrf_protect

from accounts.api_key_revocation import publish_key_revocation
from accounts.models.auth_token import AuthToken
from accounts.models.gcp_marketplace import (
    GCPMarketplaceEntitlement,
    GCPMarketplaceUsageCheckpoint,
    GCPUsageReportStatus,
)
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import DEACTIVATION_SOURCE_STAFF
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.hard_erase_admin import HardEraseAdminMixin
from accounts.services.sos_service import build_sos_handoff_url

from .models import (
    Organization,
    OrgApiKey,
    User,
)

logger = structlog.get_logger(__name__)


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
    list_filter = ["is_new", "created_at", "ws_enabled", "id"]
    search_fields = ["name", "display_name", "id"]
    readonly_fields = ["id", "created_at"]
    ordering = ["-created_at"]

    def member_count(self, obj):
        return obj.members.count()

    member_count.short_description = "Members"

    def workspace_count(self, obj):
        return obj.workspaces.count()

    workspace_count.short_description = "Workspaces"


@admin.register(User)
class CustomUserAdmin(HardEraseAdminMixin, UserAdmin):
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

    def save_model(self, request, obj, form, change):
        if change and not obj.is_active:
            # Unticking "active" on an account that is on records staff as
            # the ones who turned it off, so no organization turns it back on
            # through Reactivate. An account already off keeps its source.
            obj.deactivate_account(DEACTIVATION_SOURCE_STAFF)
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
        ("Status", {"fields": ("is_active", "is_default")}),
        ("Metadata", {"fields": ("id", "created_at")}),
    )

    def get_queryset(self, request):
        return (
            super().get_queryset(request).select_related("organization", "created_by")
        )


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

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("user", "organization", "invited_by")
        )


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
    # The secret is stored as a keyed hash (L03); the admin shows only its hint.
    readonly_fields = [
        "id",
        "name",
        "masked_api_key",
        "secret_key_hint",
        "created_at",
        "type",
        "user",
        "organization",
        "workspace",
    ]

    @admin.display(description="API key")
    def masked_api_key(self, obj):
        from model_hub.models.api_key import mask_key

        return mask_key(obj.api_key)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_readonly_fields(self, request, obj=None):
        fields = list(self.readonly_fields)
        if obj is not None and not obj.enabled:
            fields.append("enabled")
        return fields

    ordering = ["-created_at"]

    fieldsets = (
        (None, {"fields": ("name", "organization", "type")}),
        ("Access Control", {"fields": ("user", "workspace")}),
        ("Status", {"fields": ("enabled", "expires_at")}),
        ("Keys", {"fields": ("masked_api_key", "secret_key_hint")}),
        ("Metadata", {"fields": ("id", "created_at")}),
    )

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("organization", "user", "workspace")
        )

    # A key disabled or deleted here must leave fi-collector's cache too.
    def save_model(self, request, obj, form, change):
        from django.core.exceptions import PermissionDenied

        from accounts.api_key_policy import is_retired_key

        if not change:
            raise PermissionDenied("Create personal keys from your account session.")
        old = OrgApiKey._base_manager.get(pk=obj.pk)
        if obj.enabled and (not old.enabled or is_retired_key(old)):
            raise PermissionDenied("The admin may disable keys, not re-enable them.")
        super().save_model(request, obj, form, change)
        if form is not None and "enabled" in form.changed_data and not obj.enabled:
            publish_key_revocation(obj)

    def delete_model(self, request, obj):
        super().delete_model(request, obj)
        publish_key_revocation(obj)

    def delete_queryset(self, request, queryset):
        keys = list(queryset)
        super().delete_queryset(request, queryset)
        for key in keys:
            publish_key_revocation(key)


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
        # User account blocking (views/user.py - failed login)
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
                            "identifier": identifier,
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
                        <th>Identifier (IP / Email)</th>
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


MIN_SOS_REASON_LENGTH = 5


def has_sos_access(user):
    """Whether `user` may start an SOS session.

    Strictly restricted to active superusers (never plain `is_staff`).
    """
    return bool(user.is_authenticated and user.is_active and user.is_superuser)


class SOSLoginAdmin(admin.ModelAdmin):
    """Custom admin view to start an SOS (support impersonation) session.

    Search for an active non-superuser account and mint a one-time handoff code
    to the frontend's /sos route. Strictly gated to active superusers, forbids
    impersonating another superuser, requires an explicit reason, writes an
    audit log entry on every attempt, and enforces CSRF + POST-only on minting
    endpoints.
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
                csrf_protect(self.admin_site.admin_view(self.start_sos_session_view)),
                name="accounts_sosloginproxy_login",
            ),
            path(
                "copy-link/",
                csrf_protect(self.admin_site.admin_view(self.copy_sos_link_view)),
                name="accounts_sosloginproxy_copy_link",
            ),
        ]

    def sos_login_view(self, request):
        if not has_sos_access(request.user):
            raise PermissionDenied("SOS login requires superuser access.")

        query = request.GET.get("q", "").strip()
        users, total_count = [], 0

        if query:
            matches = User.objects.filter(is_active=True)
            if not request.user.is_superuser:
                matches = matches.filter(is_staff=False, is_superuser=False)
            matches = (
                matches.filter(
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

    def _record_admin_audit_entry(self, request, target, reason: str, source: str):
        """Emit structured audit log and best-effort Django Admin LogEntry."""
        logger.warning(
            "sos_impersonation_audit",
            operator_id=str(getattr(request.user, "id", None)),
            operator_email=getattr(request.user, "email", None),
            target_user_id=str(target.id),
            target_email=target.email,
            target_organization=getattr(target.organization, "name", None),
            reason=reason,
            source=source,
            remote_addr=request.META.get("REMOTE_ADDR"),
        )
        try:
            from django.contrib.admin.models import CHANGE, LogEntry
            from django.contrib.contenttypes.models import ContentType

            LogEntry.objects.create(
                user_id=request.user.pk,
                content_type_id=ContentType.objects.get_for_model(User).pk,
                object_id=str(target.pk),
                object_repr=str(target.email)[:200],
                action_flag=CHANGE,
                change_message=f"SOS impersonation ({source}): {reason}"[:500],
            )
        except Exception:
            # Structured audit log above is authoritative; do not fail if
            # django_admin_log is unavailable in unit/non-DB contexts.
            pass

    def _authorize_and_build_sos_url(
        self, request, user_id: str, reason: str, source: str
    ):
        """Validate superuser gate, non-superuser target, reason, and audit log.

        Returns ``(url, error_message, error_status)``.
        """
        if not has_sos_access(request.user):
            logger.warning(
                "sos_impersonation_denied",
                denial_reason="superuser_required",
                operator_id=str(getattr(request.user, "id", None)),
                operator_email=getattr(request.user, "email", None),
                target_user_id=str(user_id or ""),
                source=source,
            )
            return None, "SOS login requires superuser access.", 403

        cleaned_reason = (reason or "").strip()
        if len(cleaned_reason) < MIN_SOS_REASON_LENGTH:
            logger.warning(
                "sos_impersonation_denied",
                denial_reason="missing_reason",
                operator_id=str(getattr(request.user, "id", None)),
                operator_email=getattr(request.user, "email", None),
                target_user_id=str(user_id or ""),
                source=source,
            )
            return (
                None,
                f"An explicit reason (at least {MIN_SOS_REASON_LENGTH} characters) is required for SOS impersonation.",
                400,
            )

        try:
            target = User.objects.select_related("organization").get(
                id=user_id, is_active=True
            )
        except (User.DoesNotExist, ValidationError, ValueError):
            return None, "Active user not found.", 400

        if target.is_superuser:
            logger.warning(
                "sos_impersonation_denied",
                denial_reason="target_is_superuser",
                operator_id=str(getattr(request.user, "id", None)),
                operator_email=getattr(request.user, "email", None),
                target_user_id=str(target.id),
                target_email=target.email,
                reason=cleaned_reason,
                source=source,
            )
            return None, "Superuser accounts cannot be impersonated via SOS.", 403

        url, error = build_sos_handoff_url(
            str(target.id), source=source, operator=request.user
        )
        if error:
            return None, error, 400

        self._record_admin_audit_entry(request, target, cleaned_reason, source)
        return url, None, 200

    def _build_sos_url(self, request, user_id, source):
        """Delegate to the SOS service; returns (url, error_message)."""
        return build_sos_handoff_url(user_id, source=source, operator=request.user)

    @method_decorator(csrf_protect)
    def start_sos_session_view(self, request):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])

        url, error, status_code = self._authorize_and_build_sos_url(
            request,
            request.POST.get("user_id", ""),
            request.POST.get("reason", ""),
            "django_admin",
        )
        if error:
            if status_code == 403:
                return HttpResponseForbidden(error)
            return HttpResponseBadRequest(error)

        return HttpResponseRedirect(url)

    @method_decorator(csrf_protect)
    def copy_sos_link_view(self, request):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])

        url, error, status_code = self._authorize_and_build_sos_url(
            request,
            request.POST.get("user_id", ""),
            request.POST.get("reason", ""),
            "django_admin_copy_link",
        )
        if error:
            return JsonResponse({"error": error}, status=status_code)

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
    """Restrict admin index visibility strictly to superusers.

    Non-superuser staff accounts have no SOS access and receive no admin index
    entries. Direct URLs are also refused by each admin's own permission checks.
    """
    if not getattr(request.user, "is_superuser", False):
        return []
    return _original_get_app_list(self, request, app_label)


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
