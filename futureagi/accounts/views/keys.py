import traceback
from functools import partial
from math import ceil

import structlog
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Coalesce
from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import APIException
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ViewSet

from accounts.api_key_constants import PERSONAL_KEY_CREATE_URL
from accounts.api_key_policy import APIKeyRetired, org_key_retirement_enforced
from accounts.key_cache import publish_key_revocation as _publish_key_revocation
from accounts.key_scopes import SCOPE_FULL
from accounts.middleware.require_2fa import _user_has_2fa, org_requires_caller_2fa
from accounts.models import Organization, OrgApiKey, User
from accounts.models.audit_log import AuditAction, AuditScope
from accounts.permissions import (
    RefusesSupportSession,
    RefusesWorkspaceBoundKey,
    RequiresIndependentAuth,
    RequiresPersonalSignIn,
    RequiresUserSignIn,
)
from accounts.serializers.contracts import (
    ACCOUNTS_ERROR_RESPONSES,
    AccountsEmptyRequestSerializer,
    AccountsStringResultResponseSerializer,
    SecretKeyCreateResponseSerializer,
    SecretKeyListResponseSerializer,
    SecretKeysResponseSerializer,
    SystemKeyRotateResponseSerializer,
)
from accounts.serializers.org_api_key import (
    CreateSecretKeySerializer,
    OrgApiKeySerializer,
    UserSecretKeySerializer,
)
from accounts.services.api_key_user import TWO_FACTOR_EXEMPT_KEY_TYPES
from accounts.services.organization_access import (
    can_switch_key,
    is_organization_admin,
)
from analytics.utils import (
    MixpanelEvents,
    get_mixpanel_properties,
    track_mixpanel_event,
)
from common.utils.page_limits import clamp_page_size
from model_hub.models.api_key import mask_key
from tfc.constants.roles import RolePermissions
from tfc.permissions.rbac import IsNotViewer
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import ApiErrorCode, build_error_envelope
from tfc.utils.audit import log_audit
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)


def _workspace_bound_caller_key(request: Request | None) -> OrgApiKey | None:
    if request is None:
        return None
    caller_key = getattr(request, "org_api_key", None)
    if (
        isinstance(caller_key, OrgApiKey)
        and caller_key.workspace_id is not None
        and caller_key.type != "system"
    ):
        return caller_key
    return None


def _org_key_retired_response() -> Response:
    return Response(
        build_error_envelope(
            {"detail": APIKeyRetired.default_detail},
            status_code=status.HTTP_410_GONE,
            code=APIKeyRetired.default_code,
            extra={"create_url": PERSONAL_KEY_CREATE_URL},
        ),
        status=status.HTTP_410_GONE,
    )


def _managed_keys(organization, request: Request | None = None):
    """The keys a member manages from any workspace: those the workspace sees, and
    every coding agent key of the organization, which is bound to its environment's
    workspace but must stay revocable from anywhere.

    A workspace-bound API key acts only inside its own workspace and never sees
    organization-level (system or unbound) keys or another workspace's keys.
    """
    bound_key = _workspace_bound_caller_key(request)
    bound_workspace_id = bound_key.workspace_id if bound_key is not None else None
    if bound_workspace_id is not None:
        return OrgApiKey.no_workspace_objects.filter(
            organization=organization,
            workspace_id=bound_workspace_id,
        ).exclude(type__in=("platform_emit", "system"))
    keys = OrgApiKey.objects.filter(
        organization=organization
    ) | OrgApiKey.no_workspace_objects.filter(
        organization=organization, type="coding_agent"
    )
    # The platform's own per-workspace export key is not the member's to manage.
    return keys.exclude(type="platform_emit")


def _resolve_key_for_mutation(
    request: Request, organization, key_id
) -> OrgApiKey | Response:
    """Resolve a target key for enable/disable/delete, keeping workspace-bound keys
    confined to their own keys inside their bound workspace."""
    bound_key = _workspace_bound_caller_key(request)
    if bound_key is None:
        found: OrgApiKey = _managed_keys(organization).get(id=key_id)
        return found
    apikey: OrgApiKey = (
        OrgApiKey.no_workspace_objects.filter(
            organization=organization,
            deleted=False,
        )
        .exclude(type="platform_emit")
        .get(id=key_id)
    )
    if apikey.type == "system" or apikey.workspace_id != bound_key.workspace_id:
        logger.info(
            "access_denied",
            reason="workspace_bound_key_org_or_cross_workspace_refused",
            user_id=str(request.user.id),
            key_id=str(apikey.id),
            key_type=apikey.type,
        )
        refused: Response = GeneralMethods().forbidden_response(
            RefusesWorkspaceBoundKey.message
        )
        return refused
    user = request.user
    if not isinstance(user, User) or not can_switch_key(user, apikey, is_admin=False):
        return _switch_denied(request, apikey)
    return apikey


KEY_SWITCH_DENIED = (
    "Only organization admins or the key's creator can turn this key on or off."
)
NO_KEY_ORGANIZATION = (
    "API keys belong to an organization. Open an organization to manage its keys."
)

_UNSCOPED = object()


def _key_organization(request: Request):
    """The organization whose keys this request manages, or None.

    Authentication records the organization it resolved on the request. When it
    records none, the request manages no organization's keys. Only a request
    that no authenticator scoped uses the user's own organization.
    """
    organization = getattr(request, "organization", _UNSCOPED)
    if organization is _UNSCOPED:
        organization = getattr(request.user, "organization", None)
    return organization


def _no_key_organization() -> Response:
    refused: Response = GeneralMethods().forbidden_response(NO_KEY_ORGANIZATION)
    return refused


def _caller_key_expiry(request: Request):
    caller_key = getattr(request, "org_api_key", None)
    if isinstance(caller_key, OrgApiKey):
        return caller_key.expires_at
    return None


def _is_organization_admin(request: Request) -> bool:
    user = request.user
    if not isinstance(user, User):
        return False
    organization = _key_organization(request)
    if organization is None:
        return False
    return is_organization_admin(user, organization)


def _switch_denied(request: Request, apikey: OrgApiKey) -> Response:
    logger.info(
        "access_denied",
        reason="key_switch_not_allowed",
        user_id=str(request.user.id),
        key_id=str(apikey.id),
        key_type=apikey.type,
    )
    denied: Response = GeneralMethods().forbidden_response(KEY_SWITCH_DENIED)
    return denied


MACHINE_KEY_NEEDS_2FA = "Set up two-factor authentication to view or create this key."


def _caller_is_machine_key(request: Request) -> bool:
    caller_key = getattr(request, "org_api_key", None)
    return caller_key is not None and caller_key.type in TWO_FACTOR_EXEMPT_KEY_TYPES


def _machine_key_needs_caller_2fa(request: Request) -> bool:
    """Whether the caller must set up a second factor to read the organization's
    system key or mint a machine key.

    While the organization requires 2FA, grace period included, the signed-in
    user or the user of a personal key needs a second factor. A caller that is
    itself a machine key (system, coding agent, RL trainer) is not checked
    against one anywhere, so it is not checked here either: it already acts
    without a second factor.
    """
    if _caller_is_machine_key(request):
        return False
    return org_requires_caller_2fa(request.user, _key_organization(request))


def _machine_key_2fa_required(request: Request, reason: str) -> Response:
    logger.info(
        "access_denied",
        reason=reason,
        user_id=str(request.user.id),
    )
    denied: Response = GeneralMethods().custom_error_response(
        403, MACHINE_KEY_NEEDS_2FA, code="2fa_required"
    )
    return denied


def _enqueue_gateway_org_config_push(org_id: str) -> None:
    """Re-sync the organization's active gateway config off the request path."""
    try:
        from agentcc.services.config_push import push_active_org_config_activity

        push_active_org_config_activity.apply_async(
            args=(org_id,),
            dispatch_timeout_seconds=5,
        )
    except Exception:  # noqa: BLE001 - best-effort off-request-path re-sync
        logger.warning(
            "system_key_rotate_gateway_config_sync_dispatch_failed",
            organization_id=org_id,
            exc_info=True,
        )


class CanReadOrganizationKey(BasePermission):
    message = (
        "Only organization admins can see the organization key. "
        "Ask an admin for an API key."
    )

    def has_permission(self, request: Request, view) -> bool:
        if _is_organization_admin(request):
            return True
        logger.info(
            "access_denied",
            reason="organization_key_admin_only",
            user_id=str(request.user.id),
        )
        return False


class GetKeysView(APIView):
    permission_classes = [
        IsAuthenticated,
        IsNotViewer,
        CanReadOrganizationKey,
        RefusesWorkspaceBoundKey,
        RefusesSupportSession,
        RequiresIndependentAuth,
    ]
    viewer_denied_action = "see API keys"
    _gm = GeneralMethods()

    def get_permissions(self):
        permission_classes = list(self.permission_classes)
        if self.request.method == "POST":
            # Rotating the organization's system key requires the admin's own
            # interactive sign-in; API keys (including the system key itself)
            # may not rotate it.
            permission_classes.extend([RequiresPersonalSignIn, RequiresUserSignIn])
        return [permission() for permission in permission_classes]

    @swagger_auto_schema(
        responses={200: SecretKeysResponseSerializer, **ACCOUNTS_ERROR_RESPONSES}
    )
    def get(self, request, *args, **kwargs):
        user_organization = _key_organization(request)
        if user_organization is None:
            return _no_key_organization()
        if org_key_retirement_enforced():
            return _org_key_retired_response()
        if _caller_key_expiry(request) is not None:
            return self._gm.custom_error_response(
                status.HTTP_403_FORBIDDEN,
                "Expiring API keys cannot access or provision the organization "
                "system key. Use a signed-in user session or a non-expiring API key.",
                code="expiring_api_key_system_key_forbidden",
            )
        # The answer is the system key pair, which is never checked against a
        # second factor: while the organization requires 2FA, the caller needs
        # their own before seeing it or having it created.
        if _machine_key_needs_caller_2fa(request):
            return _machine_key_2fa_required(request, "system_key_read_needs_2fa")
        if request.headers.get("X-Api-Key") is not None:
            properties = get_mixpanel_properties(user=request.user)
            track_mixpanel_event(MixpanelEvents.SDK_INIT.value, properties)

        is_machine_caller = _caller_is_machine_key(request)
        try:
            org_api_key = OrgApiKey.no_workspace_objects.filter(
                organization=user_organization, type="system", deleted=False
            ).first()
            created = False
            if org_api_key is None:
                # A waitlisted org keeps its one (disabled) system key until the
                # grant enables it; creating another would hit the unique key.
                if user_organization is not None and user_organization.waitlist_gated:
                    return self._gm.custom_error_response(
                        409,
                        get_error_message("WAITLIST_RELEASE_PENDING"),
                        code=ApiErrorCode.WAITLIST_RELEASE_PENDING.value,
                    )
                try:
                    with transaction.atomic():
                        org_api_key = OrgApiKey.no_workspace_objects.create(
                            organization=user_organization,
                            type="system",
                        )
                        created = True
                except IntegrityError:
                    org_api_key = OrgApiKey.no_workspace_objects.filter(
                        organization=user_organization, type="system", deleted=False
                    ).first()
                    if org_api_key is None:
                        raise
            if not org_api_key.enabled:
                if user_organization is not None and user_organization.waitlist_gated:
                    return self._gm.custom_error_response(
                        409,
                        get_error_message("WAITLIST_RELEASE_PENDING"),
                        code=ApiErrorCode.WAITLIST_RELEASE_PENDING.value,
                    )
                return self._gm.forbidden_response("System API key is disabled.")
            if not org_api_key.secret_key:
                logger.error(
                    "org_system_api_key_unreadable",
                    organization_id=str(user_organization.id),
                    key_id=str(org_api_key.id),
                )
                return self._gm.internal_server_error_response(
                    "Failed to retrieve API keys"
                )

            if not is_machine_caller:
                caller_has_2fa = _user_has_2fa(request.user)
                if created:
                    log_audit(
                        organization=user_organization,
                        action=AuditAction.API_KEY_CREATED,
                        scope=AuditScope.ORGANIZATION,
                        target_id=org_api_key.id,
                        changes={
                            "name": org_api_key.name,
                            "type": org_api_key.type,
                            "minted_with_2fa": caller_has_2fa,
                        },
                        actor=request.user,
                    )
                log_audit(
                    organization=user_organization,
                    action=AuditAction.SYSTEM_KEY_READ,
                    scope=AuditScope.ORGANIZATION,
                    target_id=org_api_key.id,
                    changes={
                        "name": org_api_key.name,
                        "type": org_api_key.type,
                        "api_key": mask_key(org_api_key.api_key),
                        "had_2fa": caller_has_2fa,
                    },
                    actor=request.user,
                )

            serialized_keys = OrgApiKeySerializer(org_api_key)
            return Response({"status": "success", "data": serialized_keys.data})

        except Exception:
            traceback.print_exc()
            return self._gm.internal_server_error_response(
                "Failed to retrieve API keys"
            )

    @validated_request(
        request_serializer=AccountsEmptyRequestSerializer,
        responses={
            200: SystemKeyRotateResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    def post(self, request, *args, **kwargs):
        user_organization = _key_organization(request)
        if user_organization is None:
            return _no_key_organization()
        if org_key_retirement_enforced():
            return _org_key_retired_response()
        if _machine_key_needs_caller_2fa(request):
            return _machine_key_2fa_required(request, "system_key_rotate_needs_2fa")

        caller_has_2fa = _user_has_2fa(request.user)
        now = timezone.now()
        revoked_pairs: list[tuple[str, str | None]] = []
        with transaction.atomic():
            Organization.objects.select_for_update().get(pk=user_organization.pk)
            existing = list(
                OrgApiKey.no_workspace_objects.select_for_update().filter(
                    organization=user_organization,
                    type="system",
                    deleted=False,
                )
            )
            active_existing = [key for key in existing if key.enabled]
            if not active_existing:
                return self._gm.bad_request("No active system API key to rotate.")

            previous_key = active_existing[0]
            previous_key_id = previous_key.id
            previous_api_key_masked = mask_key(previous_key.api_key)
            for old_key in existing:
                revoked_pairs.append((old_key.api_key, old_key.secret_key))
                old_key.enabled = False
                old_key.deleted = True
                old_key.deleted_at = now
                old_key.retired_at = now
                old_key.retired_reason = "rotated"
                old_key.save(
                    update_fields=[
                        "enabled",
                        "deleted",
                        "deleted_at",
                        "retired_at",
                        "retired_reason",
                    ]
                )

            new_key = OrgApiKey.no_workspace_objects.create(
                organization=user_organization,
                type="system",
                name=previous_key.name or "system_org_key",
                workspace_id=previous_key.workspace_id,
                scope=previous_key.scope or SCOPE_FULL,
            )
            for old_api_key, old_secret_key in revoked_pairs:
                transaction.on_commit(
                    partial(_publish_key_revocation, old_api_key, old_secret_key)
                )
            transaction.on_commit(
                partial(
                    _enqueue_gateway_org_config_push,
                    str(user_organization.id),
                )
            )

        if not new_key.secret_key:
            logger.error(
                "org_system_api_key_rotate_unreadable",
                organization_id=str(user_organization.id),
                key_id=str(new_key.id),
            )
            return self._gm.internal_server_error_response(
                "Failed to rotate system API key"
            )

        log_audit(
            organization=user_organization,
            action=AuditAction.SYSTEM_KEY_ROTATED,
            scope=AuditScope.ORGANIZATION,
            target_id=new_key.id,
            changes={
                "name": new_key.name,
                "type": new_key.type,
                "minted_with_2fa": caller_has_2fa,
                "previous_key_id": str(previous_key_id),
                "previous_api_key": previous_api_key_masked,
                "new_api_key": mask_key(new_key.api_key),
            },
            actor=request.user,
        )
        return Response(
            {
                "status": "success",
                "data": {
                    "id": new_key.id,
                    "api_key": new_key.api_key,
                    "secret_key": new_key.secret_key,
                    "previous_key_id": previous_key_id,
                    "rotated_at": now,
                },
            }
        )


# A session support started for the user may not switch or delete the
# organization's keys. Every other sign-in, SSO included, keeps its access.
SUPPORT_REFUSED_ACTIONS = ("enable_key", "disable_key", "delete_secret_key")


class SecretKeyAPIViewSet(ViewSet):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated, IsNotViewer]
    viewer_denied_action = "see API keys"

    def get_permissions(self):
        permission_classes = list(self.permission_classes)
        if self.action == "generate_secret_key":
            permission_classes.append(RequiresIndependentAuth)
        elif self.action in SUPPORT_REFUSED_ACTIONS:
            permission_classes.append(RefusesSupportSession)
        return [permission() for permission in permission_classes]

    # Map frontend field names (camelCase) to database field names
    SORT_FIELD_MAP = {
        "keyName": "name",
        "key_name": "name",
        "createdAt": "created_at",
        "created_at": "created_at",
        "createdBy": "creator_name",
        "created_by": "creator_name",
        "enabled": "enabled",
        "type": "type",
        "expiresAt": "expires_at",
        "expires_at": "expires_at",
    }

    @swagger_auto_schema(
        responses={200: SecretKeyListResponseSerializer, **ACCOUNTS_ERROR_RESPONSES}
    )
    @action(detail=False, methods=["GET"])
    def get_secret_keys(self, request, *args, **kwargs):
        user_organization = _key_organization(request)
        if user_organization is None:
            return _no_key_organization()

        try:
            search = request.query_params.get("search", None)
            # Support both 'current_page_index' (frontend) and 'page_number' (legacy)
            raw_page_number = request.query_params.get("current_page_index")
            if raw_page_number is None or raw_page_number == "":
                raw_page_number = request.query_params.get("page_number", 0)
            raw_page_size = request.query_params.get("page_size", 20)
            try:
                page_number = int(raw_page_number)
                page_size = int(raw_page_size)
            except (TypeError, ValueError):
                return self._gm.bad_request(
                    "page_number and page_size must be valid integers."
                )
            if page_number < 0 or page_size < 1:
                return self._gm.bad_request(
                    "page_number must be >= 0 and page_size must be >= 1."
                )
            page_size = clamp_page_size(page_size, default=20)

            # Sorting parameters from frontend
            sort_field = request.query_params.get("sort_field", "created_at")
            sort_order = request.query_params.get("sort_order", "desc")

            # Map frontend field name to database field
            db_sort_field = self.SORT_FIELD_MAP.get(sort_field, "created_at")
            order_prefix = "-" if sort_order == "desc" else ""
            order_by = f"{order_prefix}{db_sort_field}"

            # Build base queryset with select_related to avoid N+1 queries
            # Sandbox ingest keys and the platform's own emit keys belong to
            # the platform, not to the user.
            # Imported here: accounts cannot depend on simulate at load.
            from simulate.models import HostedHarnessJob

            deleted_environments = HostedHarnessJob._base_manager.filter(
                organization=user_organization,
                deleted=True,
                id=OuterRef("simulation_environment_id"),
            )
            apiKeys = (
                _managed_keys(user_organization, request)
                .filter(deleted=False)
                .exclude(type__in=("ingest", "platform_emit"))
                .exclude(
                    Q(type="rl_trainer", simulation_environment_id__isnull=False)
                    & Exists(deleted_environments)
                )
                .select_related("user", "minted_by")
                .annotate(creator_name=Coalesce("user__name", "minted_by__name"))
                .order_by(order_by, "id")
            )

            if search:
                apiKeys = apiKeys.filter(name__icontains=search)

            # A page that shows one kind of key asks for it here: leaving the
            # others out after paging would leave gaps in every page.
            key_type = (request.query_params.get("type") or "").strip()
            if key_type:
                apiKeys = apiKeys.filter(type=key_type)

            # Get total count for pagination metadata
            total_count = apiKeys.count()

            if total_count == 0:
                return self._gm.success_response(
                    {
                        "metadata": {
                            "total_rows": 0,
                            "total_pages": 0,
                            "page_number": page_number,
                            "page_size": page_size,
                        },
                        "table": [],
                    }
                )

            # Database-level pagination (much more efficient)
            start = page_number * page_size
            paginated_keys = apiKeys[start : start + page_size]

            is_admin = (
                False
                if _workspace_bound_caller_key(request) is not None
                else _is_organization_admin(request)
            )
            table = [
                {
                    "id": key.id,
                    "key_name": key.name,
                    "api_key": mask_key(key.api_key),
                    "secret_key": (
                        key.secret_key_hint
                        or (mask_key(key.secret_key) if key.secret_key else "****")
                    ),
                    "created_by": getattr(key.user or key.minted_by, "name", None),
                    "created_at": key.created_at,
                    "enabled": key.enabled,
                    "type": key.type,
                    "can_switch": can_switch_key(request.user, key, is_admin),
                    "expires_at": key.expires_at,
                    "is_expired": key.is_expired,
                    "scope": key.scope or SCOPE_FULL,
                    "retired_at": key.retired_at,
                }
                for key in paginated_keys
            ]

            response = {
                "metadata": {
                    "total_rows": total_count,
                    "total_pages": ceil(total_count / page_size),
                    "page_number": page_number,
                    "page_size": page_size,
                },
                "table": table,
            }
            return self._gm.success_response(response)

        except Exception:
            traceback.print_exc()
            return self._gm.bad_request(get_error_message("FAILED_TO_GET_KEYS"))

    @validated_request(
        request_serializer=UserSecretKeySerializer,
        responses={
            200: AccountsStringResultResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=False, methods=["POST"])
    def enable_key(self, request, *args, **kwargs):
        organization = _key_organization(request)
        if organization is None:
            return _no_key_organization()
        try:
            key_id = request.validated_data.get("key_id")
            if not key_id:
                return self._gm.bad_request(get_error_message("KEY_ID_REQUIRED"))

            try:
                apikey = _resolve_key_for_mutation(request, organization, key_id)
                if isinstance(apikey, Response):
                    return apikey
                if not can_switch_key(
                    request.user, apikey, _is_organization_admin(request)
                ):
                    return _switch_denied(request, apikey)
                if apikey.enabled:
                    return self._gm.bad_request(get_error_message("API_KEY_ENABLED"))
                if apikey.is_expired:
                    # Auth would disable it again on its next use.
                    return self._gm.bad_request(
                        get_error_message("API_KEY_EXPIRED_CANNOT_ENABLE")
                    )
                if (
                    apikey.type in TWO_FACTOR_EXEMPT_KEY_TYPES
                    and _machine_key_needs_caller_2fa(request)
                ):
                    return _machine_key_2fa_required(
                        request, "machine_key_enable_needs_2fa"
                    )
                apikey.enabled = True
                apikey.save(update_fields=["enabled"])
                log_audit(
                    organization=apikey.organization,
                    action=AuditAction.API_KEY_ENABLED,
                    scope=(
                        AuditScope.WORKSPACE
                        if apikey.workspace_id
                        else AuditScope.ORGANIZATION
                    ),
                    target_id=apikey.id,
                    changes={
                        "name": apikey.name,
                        "type": apikey.type,
                        **(
                            {"workspace_id": str(apikey.workspace_id)}
                            if apikey.workspace_id
                            else {}
                        ),
                    },
                    actor=request.user,
                )

                return self._gm.success_response(f"{apikey.name} has been enabled")
            except OrgApiKey.DoesNotExist:
                return self._gm.bad_request(get_error_message("KEY_DOES_NOT_EXIST"))

        except Exception:
            traceback.print_exc()
            return self._gm.bad_request(get_error_message("SECRET_KEY_NOT_ENABLED"))

    @validated_request(
        request_serializer=UserSecretKeySerializer,
        responses={
            200: AccountsStringResultResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=False, methods=["POST"])
    def disable_key(self, request, *args, **kwargs):
        organization = _key_organization(request)
        if organization is None:
            return _no_key_organization()
        try:
            key_id = request.validated_data.get("key_id")
            if not key_id:
                return self._gm.bad_request(get_error_message("KEY_ID_REQUIRED"))

            try:
                apikey = _resolve_key_for_mutation(request, organization, key_id)
                if isinstance(apikey, Response):
                    return apikey
                if not can_switch_key(
                    request.user, apikey, _is_organization_admin(request)
                ):
                    return _switch_denied(request, apikey)
                if not apikey.enabled:
                    return self._gm.bad_request(get_error_message("API_KEY_DISABLED"))
                apikey.enabled = False
                apikey.save(update_fields=["enabled"])
                _publish_key_revocation(apikey.api_key, apikey.secret_key)
                log_audit(
                    organization=apikey.organization,
                    action=AuditAction.API_KEY_DISABLED,
                    scope=(
                        AuditScope.WORKSPACE
                        if apikey.workspace_id
                        else AuditScope.ORGANIZATION
                    ),
                    target_id=apikey.id,
                    changes={
                        "name": apikey.name,
                        "type": apikey.type,
                        **(
                            {"workspace_id": str(apikey.workspace_id)}
                            if apikey.workspace_id
                            else {}
                        ),
                    },
                    actor=request.user,
                )

                return self._gm.success_response(f"{apikey.name} has been disabled")
            except OrgApiKey.DoesNotExist:
                return self._gm.bad_request(get_error_message("KEY_DOES_NOT_EXIST"))

        except Exception:
            traceback.print_exc()
            return self._gm.bad_request(get_error_message("SECRET_KEY_NOT_DISABLED"))

    @validated_request(
        request_serializer=CreateSecretKeySerializer,
        responses={200: SecretKeyCreateResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    @action(detail=False, methods=["POST"])
    def generate_secret_key(self, request, *args, **kwargs):
        organization = _key_organization(request)
        if organization is None:
            return _no_key_organization()
        key_type = request.validated_data["type"]
        expires_at = request.validated_data.get("expires_at")
        caller_expiry = _caller_key_expiry(request)
        if caller_expiry is not None:
            if expires_at is not None and expires_at > caller_expiry:
                return self._gm.bad_request(
                    {
                        "expires_at": (
                            "Expiry cannot be later than the API key used to create "
                            "this key."
                        )
                    }
                )
            expires_at = expires_at or caller_expiry
        # A machine key is never checked against a second factor, so while the
        # organization requires 2FA its minter needs their own. Personal keys
        # are checked on each use instead.
        machine_key = key_type in TWO_FACTOR_EXEMPT_KEY_TYPES
        if machine_key and _machine_key_needs_caller_2fa(request):
            return _machine_key_2fa_required(request, "machine_key_mint_needs_2fa")
        try:
            key_name = request.validated_data.get("key_name")

            if OrgApiKey.objects.filter(
                name=key_name,
                organization=organization,
                deleted=False,
            ).exists():
                return self._gm.bad_request(get_error_message("KEY_NAME_EXISTS"))

            environment_id = request.validated_data.get("simulation_environment_id")
            workspace = None
            if key_type == "coding_agent":
                # Imported here: accounts cannot depend on simulate at load.
                from simulate.authentication import bindable_environment

                environment = bindable_environment(request, environment_id)
                if environment is None:
                    return self._gm.not_found("Environment not found")
                # The key's workspace outranks any header, so its calls always
                # see the environment's workspace.
                workspace = environment.workspace
            elif key_type == "rl_trainer" and environment_id:
                # Bound to one environment: refused on every other one's RL routes.
                from simulate.models import HostedHarnessJob
                from simulate.services.harness_provider import (
                    request_organization,
                    scope_jobs,
                )

                environment = scope_jobs(
                    HostedHarnessJob.no_workspace_objects.filter(
                        id=environment_id,
                        organization=request_organization(request),
                        environment__isnull=True,
                    ),
                    request,
                ).first()
                if environment is None:
                    return self._gm.not_found("Environment not found")
                workspace = environment.workspace

            # A key minted with a workspace-bound API key belongs to that key's
            # workspace, so it acts only there too.
            caller_key = getattr(request, "org_api_key", None)
            if (
                workspace is None
                and caller_key is not None
                and caller_key.workspace_id is not None
                and caller_key.type != "system"
            ):
                workspace = caller_key.workspace
            # A user key minted from a signed-in session belongs to the session's
            # workspace, so it is listed and managed there.
            if workspace is None and key_type == "user" and caller_key is None:
                workspace = getattr(request, "workspace", None)

            # A coding agent or RL trainer key acts as its minter but names no user, so
            # builds that predate it refuse it instead of acting as that person.
            owner = (
                {"minted_by": request.user}
                if key_type in ("coding_agent", "rl_trainer")
                else {"user": request.user}
            )
            org_key = OrgApiKey(
                name=key_name,
                organization=organization,
                type=key_type,
                workspace=workspace,
                simulation_environment_id=environment_id,
                **owner,
                expires_at=expires_at,
                scope=request.validated_data.get("scope", SCOPE_FULL),
            )
            # A user key minted with an unbound or system API key stays unbound.
            if key_type == "user" and workspace is None and caller_key is not None:
                org_key.disable_auto_workspace_assignment = True
            org_key.save(force_insert=True)
            key_changes: dict[str, object] = {
                "name": org_key.name,
                "type": org_key.type,
                "scope": org_key.scope or SCOPE_FULL,
            }
            if org_key.workspace_id:
                key_changes["workspace_id"] = str(org_key.workspace_id)
            if machine_key:
                has_2fa = False
                if not _caller_is_machine_key(request):
                    has_2fa = _user_has_2fa(request.user)
                key_changes["minted_with_2fa"] = has_2fa
            log_audit(
                organization=org_key.organization,
                action=AuditAction.API_KEY_CREATED,
                scope=(
                    AuditScope.WORKSPACE
                    if org_key.workspace_id
                    else AuditScope.ORGANIZATION
                ),
                target_id=org_key.id,
                changes=key_changes,
                actor=request.user,
            )
            try:
                from tfc.deployment_telemetry.events import record_event

                record_event(
                    "api_key_created",
                    actor_type="api_key",
                    actor_id=org_key.id,
                    source="web",
                    organization_id=org_key.organization_id,
                )
            except Exception:
                logger.debug("deployment_telemetry_api_key_event_failed", exc_info=True)
            if not org_key.secret_key:
                return self._gm.internal_server_error_response(
                    get_error_message("UNABLE_TO_GENERATE_KEY")
                )
            response = {
                "key_id": org_key.id,
                "key_name": org_key.name,
                "api_key": org_key.api_key,
                "masked_api_key": mask_key(org_key.api_key),
                "secret_key": org_key.secret_key,
                "masked_secret_key": mask_key(org_key.secret_key),
                "expires_at": org_key.expires_at,
                "scope": org_key.scope or SCOPE_FULL,
            }
            return self._gm.success_response(response)
        except APIException:
            # A refusal with its own status and code, such as an environment a coding
            # agent key cannot be bound to.
            raise
        except Exception:
            traceback.print_exc()
            return self._gm.bad_request(get_error_message("UNABLE_TO_GENERATE_KEY"))

    @validated_request(
        request_serializer=UserSecretKeySerializer,
        responses={
            200: AccountsStringResultResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @action(detail=False, methods=["DELETE"])
    def delete_secret_key(self, request, *args, **kwargs):
        _current_org = _key_organization(request)
        if _current_org is None:
            return _no_key_organization()
        try:
            # Check role in the current org through resolve_org_role so removed
            # members cannot fall back to legacy User.organization_role.
            from accounts.utils import resolve_org_role

            _role = (
                resolve_org_role(request.user, _current_org) if _current_org else None
            )
            if _role not in RolePermissions.OWNER_ROLES:
                return self._gm.bad_request(get_error_message("UNAUTHORIZED_ACCESS"))

            key_id = request.validated_data.get("key_id")
            if not key_id:
                return self._gm.bad_request(get_error_message("KEY_ID_REQUIRED"))
            org_key = _resolve_key_for_mutation(request, _current_org, key_id)
            if isinstance(org_key, Response):
                return org_key
            org_key.deleted = True
            org_key.deleted_at = timezone.now()
            org_key.save(update_fields=["deleted", "deleted_at"])
            _publish_key_revocation(org_key.api_key, org_key.secret_key)
            log_audit(
                organization=org_key.organization,
                action=AuditAction.API_KEY_REVOKED,
                scope=(
                    AuditScope.WORKSPACE
                    if org_key.workspace_id
                    else AuditScope.ORGANIZATION
                ),
                target_id=org_key.id,
                changes={
                    "name": org_key.name,
                    "type": org_key.type,
                    **(
                        {"workspace_id": str(org_key.workspace_id)}
                        if org_key.workspace_id
                        else {}
                    ),
                },
                actor=request.user,
            )

            return self._gm.success_response(f"Successfully deleted {org_key.name}")
        except OrgApiKey.DoesNotExist:
            return self._gm.bad_request(get_error_message("KEY_DOES_NOT_EXIST"))
        except Exception:
            traceback.print_exc()
            return self._gm.bad_request(get_error_message("FAILED_TO_DELETE_KEY"))
