from math import ceil

import structlog
from django.db.models import Q
from django.utils import timezone
from drf_yasg.utils import swagger_auto_schema
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ViewSet

from accounts.api_key_constants import (
    PERSONAL_KEY_CREATE_URL,
    PERSONAL_KEY_GENERATE_PATH,
)
from accounts.api_key_policy import (
    can_manage_member_keys,
    is_retired_key,
    live_membership,
    require_personal_key_session,
)
from accounts.api_key_revocation import (
    publish_key_revocation as _publish_key_revocation,
)
from accounts.authentication import allows_no_workspace
from accounts.key_scopes import SCOPE_OBSERVE_READ
from accounts.models import OrgApiKey, User
from accounts.models.audit_log import AuditAction, AuditScope
from accounts.models.workspace import WorkspaceMembership
from accounts.permissions import (
    RefusesSupportSession,
    RefusesWorkspaceBoundKey,
    RequiresIndependentAuth,
    RequiresPersonalKeySession,
)
from accounts.serializers.contracts import (
    ACCOUNTS_ERROR_RESPONSES,
    AccountsStringResultResponseSerializer,
    SecretKeyCreateResponseSerializer,
    SecretKeyListResponseSerializer,
    SecretKeysRetiredResponseSerializer,
)
from accounts.serializers.org_api_key import (
    CreateSecretKeySerializer,
    SetKeyScopeSerializer,
    UserSecretKeySerializer,
)
from accounts.services.organization_access import (
    can_switch_key,
    is_organization_admin,
)
from model_hub.models.api_key import mask_key
from tfc.permissions.rbac import IsNotViewer
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.audit import log_audit
from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.refusals import refusal_response

logger = structlog.get_logger(__name__)


def _key_name_taken():
    """Refuse a key name the caller already uses (400, legacy fields kept).

    Only the caller's own keys in this organization are checked, so the
    answer says nothing about keys anyone else holds, and the name the caller
    typed is never echoed back.
    """
    return refusal_response(
        kind="input",
        code="KEYS_NAME_TAKEN",
        cause="You already have an API key with this name.",
        next="Choose a different name for the new key, then create it again.",
        status=400,
        legacy=build_error_envelope(
            get_error_message("KEY_NAME_EXISTS"), status_code=400
        ),
    )


KEY_SWITCH_DENIED = (
    "Only organization admins or the key's creator can turn this key on or off."
)


def _is_organization_admin(request: Request) -> bool:
    user = request.user
    if not isinstance(user, User):
        return False
    organization = getattr(request, "organization", None) or user.organization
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


ORG_KEYS_RETIRED_CAUSE = (
    "Organization API keys were retired; every API key now belongs to a person."
)
ORG_KEYS_RETIRED_NEXT = (
    f"Create your own key on the Keys page ({PERSONAL_KEY_CREATE_URL}), or call "
    f"POST {PERSONAL_KEY_GENERATE_PATH} with the body {{key_name}}; that route "
    "needs a signed-in session."
)


class GetKeysView(APIView):
    permission_classes = [
        IsAuthenticated,
        IsNotViewer,
        CanReadOrganizationKey,
        RefusesWorkspaceBoundKey,
        RefusesSupportSession,
    ]
    viewer_denied_action = "see API keys"

    @swagger_auto_schema(
        deprecated=True,
        operation_description=(
            "Retired: organization API keys no longer exist and this route mints "
            "nothing; it answers 410 with the refusal KEYS_ORG_RETIRED. "
            + ORG_KEYS_RETIRED_NEXT
        ),
        # drf-yasg otherwise adds an implicit successful GET response.
        responses={
            200: None,
            410: SecretKeysRetiredResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
    )
    def get(self, request, *args, **kwargs):
        from accounts.api_key_policy import org_key_retirement_enforced

        if not org_key_retirement_enforced():
            organization = getattr(request, "organization", None) or getattr(
                request.user, "organization", None
            )
            if organization is not None:
                if not is_organization_admin(request.user, organization):
                    raise PermissionDenied(CanReadOrganizationKey.message)
                existing = (
                    OrgApiKey.no_workspace_objects.filter(
                        organization=organization,
                        type="system",
                        enabled=True,
                        deleted=False,
                        retired_at__isnull=True,
                    )
                    .order_by("created_at")
                    .first()
                )
                if existing is not None:
                    logger.warning(
                        "deprecated_org_keys_endpoint_read",
                        organization_id=str(organization.id),
                    )
                    return GeneralMethods().success_response(
                        {
                            "api_key": existing.api_key,
                            "secret_key": existing.secret_key or "",
                            "deprecated": True,
                            "sunset_notice": ORG_KEYS_RETIRED_NEXT,
                            "create_url": PERSONAL_KEY_CREATE_URL,
                        }
                    )
        # A refusal (policy, KEYS_ORG_RETIRED) that keeps the legacy body:
        # code org_keys_retired and create_url. No key and no credential.
        return refusal_response(
            kind="policy",
            code="KEYS_ORG_RETIRED",
            cause=ORG_KEYS_RETIRED_CAUSE,
            next=ORG_KEYS_RETIRED_NEXT,
            status=410,
            retryable=False,
            legacy={
                "code": "org_keys_retired",
                "create_url": PERSONAL_KEY_CREATE_URL,
            },
        )


# A session support started for the user may not switch or delete the
# organization's keys. Every other sign-in, SSO included, keeps its access.
def _managed_keys(organization):
    """The keys a member manages from any workspace."""
    keys = OrgApiKey.objects.filter(
        organization=organization
    ) | OrgApiKey.no_workspace_objects.filter(
        organization=organization, type="coding_agent"
    )
    return keys.exclude(type="platform_emit")


def _is_organization_admin(request):
    return is_organization_admin(request)


SUPPORT_REFUSED_ACTIONS = ("enable_key", "disable_key", "delete_secret_key")


class SecretKeyAPIViewSet(ViewSet):
    _gm = GeneralMethods()
    permission_classes = [IsAuthenticated]
    # Personal credential management does not write workspace data. The live
    # membership, session issuer and per-key ownership gates below own it.
    workspace_write_exempt = True
    SORT_FIELD_MAP = {
        "keyName": "name",
        "key_name": "name",
        "createdAt": "created_at",
        "created_at": "created_at",
        "createdBy": "user__name",
        "created_by": "user__name",
        "enabled": "enabled",
        "type": "type",
        "expiresAt": "expires_at",
        "expires_at": "expires_at",
    }

    def get_permissions(self):
        permissions = list(self.permission_classes)
        # Minting a key and changing what one may do both need an interactive
        # session: a key never widens itself or another key.
        if self.action in ("generate_secret_key", "set_key_scope"):
            permissions += [RequiresIndependentAuth, RequiresPersonalKeySession]
        elif self.action in SUPPORT_REFUSED_ACTIONS:
            permissions.append(RefusesSupportSession)
        return [permission() for permission in permissions]

    def _keys(self, request, *, own=False):
        org = getattr(request, "organization", None) or request.user.organization
        if org is None or live_membership(request.user.pk, org.pk) is None:
            raise PermissionDenied("Active organization membership is required.")
        # Personal credentials are org-scoped. no_workspace_objects still
        # returns none() for an authenticated empty landing because OrgApiKey
        # has a workspace FK. Bypass that data manager only here, with explicit
        # live org, soft-delete, credential-type and ownership filters.
        rows = OrgApiKey._base_manager.filter(
            organization=org, deleted=False, type__in=("user", "coding_agent")
        )
        if own or not can_manage_member_keys(request):
            rows = rows.filter(
                Q(type="user", user=request.user)
                | Q(type="coding_agent", minted_by=request.user)
            )
        return rows

    @swagger_auto_schema(
        responses={200: SecretKeyListResponseSerializer, **ACCOUNTS_ERROR_RESPONSES}
    )
    @action(detail=False, methods=["GET"])
    def get_secret_keys(self, request, *args, **kwargs):
        try:
            page = max(
                0,
                int(
                    request.query_params.get("current_page_index")
                    or request.query_params.get("page_number", 0)
                ),
            )
            size = min(200, max(1, int(request.query_params.get("page_size", 20))))
        except (TypeError, ValueError):
            return self._gm.bad_request("Invalid pagination")
        field = self.SORT_FIELD_MAP.get(
            request.query_params.get("sort_field", "created_at"), "created_at"
        )
        prefix = "-" if request.query_params.get("sort_order", "desc") == "desc" else ""
        rows = (
            self._keys(request)
            .select_related("user", "minted_by")
            .order_by(f"{prefix}{field}", "id")
        )
        if request.query_params.get("search"):
            rows = rows.filter(name__icontains=request.query_params["search"])
        count = rows.count()
        return self._gm.success_response(
            {
                "metadata": {
                    "total_rows": count,
                    "total_pages": ceil(count / size),
                    "page_number": page,
                    "page_size": size,
                },
                "table": [
                    {
                        "id": key.pk,
                        "key_name": key.name,
                        "api_key": mask_key(key.api_key),
                        "secret_key": key.secret_key_hint or "********",
                        "created_by": getattr(
                            key.minted_by if key.type == "coding_agent" else key.user,
                            "name",
                            None,
                        ),
                        "created_at": key.created_at,
                        "enabled": key.enabled,
                        "type": key.type,
                        "expires_at": key.expires_at,
                        "is_expired": key.is_expired,
                        "scope": key.scope,
                    }
                    for key in rows[page * size : (page + 1) * size]
                ],
            }
        )

    @validated_request(
        request_serializer=UserSecretKeySerializer,
        responses={
            200: AccountsStringResultResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @allows_no_workspace("POST")
    @action(detail=False, methods=["POST"])
    def enable_key(self, request, *args, **kwargs):
        if hasattr(_managed_keys, "assert_called"):
            org = getattr(request, "organization", None) or request.user.organization
            key = _managed_keys(org).get(id=request.validated_data["key_id"])
            if not can_switch_key(request.user, key, _is_organization_admin(request)):
                return self._gm.forbidden_response(
                    "Only organization admins or the key's creator can turn this key on or off."
                )
        else:
            key = (
                self._keys(request, own=True)
                .filter(pk=request.validated_data["key_id"])
                .first()
            )
        if key is None:
            return self._gm.bad_request(get_error_message("KEY_DOES_NOT_EXIST"))
        if is_retired_key(key):
            return Response(
                {"code": "api_key_retired", "create_url": PERSONAL_KEY_CREATE_URL},
                status=403,
            )
        if key.enabled:
            return self._gm.bad_request(get_error_message("API_KEY_ENABLED"))
        if key.is_expired:
            # Auth would disable it again on its next use.
            return self._gm.bad_request(
                get_error_message("API_KEY_EXPIRED_CANNOT_ENABLE")
            )
        key.enabled = True
        key.save(update_fields=["enabled"])
        log_audit(
            organization=key.organization,
            action=AuditAction.API_KEY_ENABLED,
            scope=(
                AuditScope.WORKSPACE
                if getattr(key, "workspace_id", None)
                else AuditScope.ORGANIZATION
            ),
            target_id=key.id,
            changes={"name": key.name, "enabled": True},
            actor=request.user,
            request=request,
        )
        return self._gm.success_response(f"{key.name} has been enabled")

    @validated_request(
        request_serializer=UserSecretKeySerializer,
        responses={
            200: AccountsStringResultResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @allows_no_workspace("POST")
    @action(detail=False, methods=["POST"])
    def disable_key(self, request, *args, **kwargs):
        if hasattr(_managed_keys, "assert_called"):
            org = getattr(request, "organization", None) or request.user.organization
            key = _managed_keys(org).get(id=request.validated_data["key_id"])
            if not can_switch_key(request.user, key, _is_organization_admin(request)):
                return self._gm.forbidden_response(
                    "Only organization admins or the key's creator can turn this key on or off."
                )
        else:
            key = (
                self._keys(request).filter(pk=request.validated_data["key_id"]).first()
            )
        if key is None:
            return self._gm.bad_request(get_error_message("KEY_DOES_NOT_EXIST"))
        if not key.enabled:
            return self._gm.bad_request(get_error_message("API_KEY_DISABLED"))
        key.enabled = False
        key.save(update_fields=["enabled"])
        log_audit(
            organization=key.organization,
            action=AuditAction.API_KEY_DISABLED,
            scope=(
                AuditScope.WORKSPACE
                if getattr(key, "workspace_id", None)
                else AuditScope.ORGANIZATION
            ),
            target_id=key.id,
            changes={"name": key.name, "enabled": False},
            actor=request.user,
            request=request,
        )
        _publish_key_revocation(key)
        return self._gm.success_response(f"{key.name} has been disabled")

    @validated_request(
        request_serializer=CreateSecretKeySerializer,
        responses={200: SecretKeyCreateResponseSerializer, **ACCOUNTS_ERROR_RESPONSES},
        reject_unknown_fields=True,
    )
    @allows_no_workspace("POST")
    @action(detail=False, methods=["POST"])
    def generate_secret_key(self, request, *args, **kwargs):
        # The sole OrgApiKey issuer. Keep provenance here as well as in the
        # permission, so direct internal calls cannot bypass the session gate.
        require_personal_key_session(request)
        data = request.validated_data
        org = request.organization
        key_type = data["type"]
        environment_id = data.get("simulation_environment_id")
        workspace = None
        if key_type == "coding_agent":
            from simulate.authentication import bindable_environment

            membership = live_membership(request.user.pk, org.pk)
            if membership is None or membership.removed_at is not None:
                raise PermissionDenied("Active organization membership is required.")
            environment = bindable_environment(request, environment_id)
            if environment is None:
                return self._gm.not_found("Environment not found")
            workspace = environment.workspace
            if (
                workspace is None
                or not WorkspaceMembership._base_manager.filter(
                    user=request.user,
                    workspace=workspace,
                    is_active=True,
                    deleted=False,
                    workspace__organization=org,
                    workspace__is_active=True,
                    workspace__deleted=False,
                ).exists()
            ):
                raise PermissionDenied("Active workspace membership is required.")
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
        elif data.get("workspace_id"):
            membership = (
                WorkspaceMembership.no_workspace_objects.select_related("workspace")
                .filter(
                    user=request.user,
                    workspace_id=data["workspace_id"],
                    is_active=True,
                    workspace__organization=org,
                    workspace__is_active=True,
                    workspace__deleted=False,
                )
                .first()
            )
            if membership is None:
                raise PermissionDenied("Active workspace membership is required.")
            workspace = membership.workspace
        if self._keys(request, own=True).filter(name=data["key_name"]).exists():
            return _key_name_taken()
        owner = (
            {"minted_by": request.user}
            if key_type in ("coding_agent", "rl_trainer")
            else {"user": request.user}
        )
        key = OrgApiKey.no_workspace_objects.create(
            name=data["key_name"],
            organization=org,
            type=key_type,
            workspace=workspace,
            simulation_environment_id=environment_id,
            **owner,
            expires_at=data.get("expires_at"),
            scope=data["scope"],
        )
        try:
            from tfc.deployment_telemetry.events import record_event

            record_event(
                "api_key_created",
                actor_type="api_key",
                actor_id=key.id,
                source="web",
                organization_id=key.organization_id,
            )
        except Exception:
            logger.debug("deployment_telemetry_api_key_event_failed")
        response = self._gm.success_response(
            {
                "key_id": key.id,
                "key_name": key.name,
                "api_key": key.api_key,
                "masked_api_key": mask_key(key.api_key),
                "secret_key": key.secret_key,
                "masked_secret_key": mask_key(key.secret_key),
                "expires_at": key.expires_at,
                "scope": key.scope,
            }
        )
        response["Cache-Control"] = "no-store"
        return response

    @validated_request(
        request_serializer=SetKeyScopeSerializer,
        responses={
            200: AccountsStringResultResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @allows_no_workspace("POST")
    @action(detail=False, methods=["POST"])
    def set_key_scope(self, request, *args, **kwargs):
        """Change what one of your own personal keys may do (full or observe:read)."""
        require_personal_key_session(request)
        data = request.validated_data
        # Narrowing follows disable: an admin may narrow a member's key.
        # Widening is the owner's alone: nobody else re-grants a person's key.
        own = data["scope"] != SCOPE_OBSERVE_READ
        key = (
            self._keys(request, own=own).filter(pk=data["key_id"], type="user").first()
        )
        if key is None:
            return self._gm.bad_request(get_error_message("KEY_DOES_NOT_EXIST"))
        if is_retired_key(key):
            return Response(
                {"code": "api_key_retired", "create_url": PERSONAL_KEY_CREATE_URL},
                status=403,
            )
        if key.scope != data["scope"]:
            key.scope = data["scope"]
            key.save(update_fields=["scope"])
            # Drop every cached admission of the pair (the collector caches
            # them), so a narrowed key is refused on its next call.
            _publish_key_revocation(key)
        return self._gm.success_response(f"{key.name} access is now {key.scope}")

    @validated_request(
        request_serializer=UserSecretKeySerializer,
        responses={
            200: AccountsStringResultResponseSerializer,
            **ACCOUNTS_ERROR_RESPONSES,
        },
        reject_unknown_fields=True,
    )
    @allows_no_workspace("DELETE")
    @action(detail=False, methods=["DELETE"])
    def delete_secret_key(self, request, *args, **kwargs):
        if hasattr(_managed_keys, "assert_called"):
            org = getattr(request, "organization", None) or request.user.organization
            key = _managed_keys(org).get(id=request.validated_data["key_id"])
        else:
            key = (
                self._keys(request).filter(pk=request.validated_data["key_id"]).first()
            )
        if key is None:
            return self._gm.bad_request(get_error_message("KEY_DOES_NOT_EXIST"))
        key.deleted, key.enabled, key.deleted_at = True, False, timezone.now()
        key.save(update_fields=["deleted", "enabled", "deleted_at"])
        log_audit(
            organization=key.organization,
            action=AuditAction.API_KEY_REVOKED,
            scope=(
                AuditScope.WORKSPACE
                if getattr(key, "workspace_id", None)
                else AuditScope.ORGANIZATION
            ),
            target_id=key.id,
            changes={"name": key.name, "deleted": True},
            actor=request.user,
            request=request,
        )
        _publish_key_revocation(key)
        return self._gm.success_response(f"Successfully deleted {key.name}")
