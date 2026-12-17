"""Issue a one-request Omega assertion from current FutureAGI membership authority (OME-1846)."""

from __future__ import annotations

import re
from uuid import UUID

from drf_yasg.utils import swagger_auto_schema
from rest_framework.exceptions import (
    AuthenticationFailed,
    PermissionDenied,
    Throttled,
    ValidationError,
)
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.omega_session import (
    HUMAN_ONLY_PURPOSES,
    DelegationUnavailable,
    HostAssertionSigner,
    delegation_role,
    emergency_authority,
)
from accounts.omega_session_authentication import (
    API_KEY,
    SESSION,
    OmegaSessionAuthentication,
)
from accounts.omega_throttles import (
    OmegaApiKeyOwnerThrottle,
    OmegaSessionExchangeThrottle,
)
from accounts.serializers.omega_session import (
    OmegaSessionExchangeRequestSerializer,
    OmegaSessionExchangeResponseSerializer,
)
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.error_codes import get_error_message


def _scope_display_name(scope):
    name = getattr(scope, "display_name", None) or getattr(scope, "name", "") or ""
    return re.sub(r"[\x00-\x1f\x7f]", " ", name).strip() or None


def _assert_selected_context(request, header, actual_id):
    selected = request.headers.get(header)
    if selected is None:
        return
    try:
        if UUID(selected) == actual_id:
            return
    except (ValueError, AttributeError):
        pass
    raise PermissionDenied("Selected organization or workspace is unavailable")


def _auth_time_of(browser_token):
    if browser_token is None:
        return None
    ts = getattr(browser_token, "interactive_auth_at", None) or getattr(
        browser_token, "created_at", None
    )
    return int(ts.timestamp()) if ts is not None else None


def _rollout_claims_for(organization_id, workspace_id):
    try:
        from omega_rollout.claims import rollout_claims_for

        return rollout_claims_for(organization_id, workspace_id)
    except ModuleNotFoundError:
        return (None, None)


class OmegaSessionExchangeView(APIView):
    authentication_classes = [OmegaSessionAuthentication]
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]
    throttle_classes = [OmegaSessionExchangeThrottle]

    def get_throttles(self):
        if getattr(self.request, "omega_auth_method", None) == API_KEY:
            return [OmegaApiKeyOwnerThrottle()]
        return super().get_throttles()

    def throttled(self, request, wait):
        raise Throttled(wait=wait, detail=get_error_message("OMEGA_SESSION_THROTTLED"))

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        response["Pragma"] = "no-cache"
        return response

    @swagger_auto_schema(auto_schema=None)
    def post(self, request):
        req_ser = OmegaSessionExchangeRequestSerializer(data=request.data or {})
        req_ser.is_valid(raise_exception=True)
        validated_data = req_ser.validated_data

        organization = getattr(request, "organization", None) or getattr(
            request.user, "organization", None
        )
        workspace = getattr(request, "workspace", None)
        if organization is None or workspace is None:
            raise PermissionDenied(
                "Current organization and workspace access is required"
            )
        _assert_selected_context(request, "X-Organization-Id", organization.pk)
        _assert_selected_context(request, "X-Workspace-Id", workspace.pk)

        auth_method = getattr(request, "omega_auth_method", None)
        if auth_method == API_KEY:
            if validated_data.get("count") is not None:
                raise ValidationError(
                    {"count": ["Batch assertions require a browser session."]}
                )
            if validated_data.get("purpose") in HUMAN_ONLY_PURPOSES:
                raise PermissionDenied("This purpose requires a browser session")
            api_key_id = getattr(request, "omega_api_key_id", None)
            key = (
                OrgApiKey.objects.select_related("organization")
                .filter(
                    pk=api_key_id,
                    user=request.user,
                    deleted=False,
                    enabled=True,
                )
                .first()
                if api_key_id is not None
                else None
            )
            if key is None:
                raise AuthenticationFailed("API key is disabled or invalid")
            if (
                key.organization_id is not None
                and key.organization_id != organization.pk
            ):
                raise PermissionDenied(
                    "This API key's organization does not match the selected organization"
                )
            if key.workspace_id is not None and key.workspace_id != workspace.pk:
                raise PermissionDenied(
                    "This API key's workspace is unavailable to its owner"
                )
        elif (
            auth_method != SESSION
            or getattr(request, "omega_browser_token_id", None) is None
            or not AuthToken.no_workspace_objects.filter(
                pk=str(getattr(request, "omega_browser_token_id", "")),
                user=request.user,
                user__is_active=True,
                auth_type=AuthTokenType.ACCESS.value,
                is_active=True,
            ).exists()
        ):
            raise AuthenticationFailed("Invalid browser access token")

        org_mgr = getattr(
            OrganizationMembership,
            "no_workspace_objects",
            OrganizationMembership.objects,
        )
        membership = (
            org_mgr.select_related("organization")
            .filter(user=request.user, organization=organization, is_active=True)
            .first()
        )
        ws_mgr = getattr(Workspace, "no_workspace_objects", Workspace.objects)
        current_workspace = ws_mgr.filter(
            pk=workspace.pk, organization=organization, is_active=True
        ).first()
        if membership is None or current_workspace is None:
            raise PermissionDenied(
                "Current organization and workspace access is required"
            )

        wsm_mgr = getattr(
            WorkspaceMembership, "no_workspace_objects", WorkspaceMembership.objects
        )
        workspace_membership = wsm_mgr.filter(
            user=request.user, workspace=workspace, is_active=True
        ).first()
        ws_level = (
            getattr(workspace_membership, "effective_level", None)
            or getattr(workspace_membership, "level_or_legacy", None)
            if workspace_membership
            else None
        )

        try:
            role = delegation_role(membership.level_or_legacy, ws_level)
        except ValueError as exc:
            raise PermissionDenied(
                get_error_message("OMEGA_SESSION_VIEWER"),
                code="omega_viewer_not_admitted",
            ) from exc

        products, rollout_epoch = _rollout_claims_for(organization.pk, workspace.pk)
        count = validated_data.get("count")
        auth_time = amr = None
        if auth_method == SESSION:
            browser_token_pk = getattr(request, "omega_browser_token_id", None)
            browser_token = (
                AuthToken.no_workspace_objects.filter(
                    pk=str(browser_token_pk),
                    user=request.user,
                ).first()
                if browser_token_pk is not None
                else None
            )
            auth_time = _auth_time_of(browser_token)
            if auth_time is not None:
                amr = getattr(browser_token, "interactive_amr", None) or None

        try:
            signer = HostAssertionSigner.from_environment()
            issued = [
                signer.issue(
                    subject=str(request.user.pk),
                    organization_id=str(organization.pk),
                    workspace_id=str(workspace.pk),
                    organization_name=_scope_display_name(membership.organization),
                    workspace_name=_scope_display_name(current_workspace),
                    role=role,
                    audience=validated_data["audience"],
                    purpose=validated_data.get("purpose"),
                    auth_method=auth_method,
                    credential_id=request.omega_credential_id,
                    auth_time=auth_time,
                    amr=amr,
                    products=products,
                    rollout_epoch=rollout_epoch,
                    policy_workspace_admin=(
                        auth_method == SESSION
                        and membership.level_or_legacy == 3
                        and ws_level == 8
                    ),
                    emergency_control=emergency_authority(
                        membership.level_or_legacy, ws_level, auth_method
                    ),
                )
                for _ in range(count or 1)
            ]
        except DelegationUnavailable:
            return Response(
                build_error_envelope(
                    "Omega delegation is unavailable", status_code=503
                ),
                status=503,
            )

        payload = dict(issued[0])
        if count is not None:
            payload["accessTokens"] = [item["accessToken"] for item in issued]
        out_ser = OmegaSessionExchangeResponseSerializer(data=payload)
        out_ser.is_valid(raise_exception=True)
        return Response(payload)
