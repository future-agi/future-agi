"""Issue a one-request Omega assertion from current Future AGI membership authority.

``POST /accounts/omega/session-exchange/``: the Omega gateway and Console send a fresh browser
session or a person's API key, and get one-use, 45-second Omega assertions for the caller's
current organization and workspace. Fail closed at every step:

- 503 ``omega_exchange_unconfigured`` until ``OMEGA_SQUAD_DELEGATION_ISSUER``,
  ``OMEGA_SQUAD_DELEGATION_KEY_ID`` and ``OMEGA_SQUAD_DELEGATION_PRIVATE_KEY_FILE`` name a usable
  signer, answered before any credential is read or counted.
- 401 for any credential the exchange does not accept (``accounts.omega_session_authentication``).
- 403 ``omega_viewer_not_admitted`` for a viewer.
- 403 ``omega_not_admitted`` when this build has no rollout app; with it, the rollout's own
  404 ``product_not_admitted`` and 503 ``verification_unavailable`` (``accounts.omega_admission``).
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from uuid import UUID

from django.utils import timezone
from rest_framework.exceptions import (
    APIException,
    AuthenticationFailed,
    PermissionDenied,
    Throttled,
    ValidationError,
)
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import workspace_read_only
from accounts.host_events.config import load_shared_secret
from accounts.key_cache import touch_revocation_feed_heartbeat
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.omega_admission import exchange_claims
from accounts.omega_api_key import key_is_current, refused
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
    is_fresh,
    reauthentication_required,
)
from accounts.omega_throttles import (
    OmegaApiKeyOwnerThrottle,
    OmegaSessionExchangeThrottle,
)
from accounts.serializers.omega_session import (
    OmegaSessionExchangeRequestSerializer,
    OmegaSessionExchangeResponseSerializer,
)
from tfc.routers import primary_required
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.error_codes import get_error_message

UNCONFIGURED_CODE = "omega_exchange_unconfigured"
UNCONFIGURED_MESSAGE = "Omega is not configured on this server."
VIEWER_CODE = "omega_viewer_not_admitted"
# Shared copy with the error catalogue (tfc.utils.error_codes).
VIEWER_MESSAGE = " ".join(
    get_error_message("OMEGA_SESSION_VIEWER", i) for i in range(2)
)
THROTTLED_MESSAGE = get_error_message("OMEGA_SESSION_THROTTLED")
SIGNER_UNAVAILABLE_MESSAGE = "Omega delegation is unavailable."
GATEWAY_BATCH_SIGNATURE_HEADER = "X-Omega-Gateway-Batch-Signature"
GATEWAY_BATCH_DOMAIN = "omega-gateway-api-key-batch/v1\n"
GATEWAY_BATCH_MAX_CLOCK_SKEW_SECONDS = 30
_GATEWAY_BATCH_SIGNATURE_RE = re.compile(
    r"t=(\d+),kid=([A-Za-z0-9][A-Za-z0-9_.-]{0,63}),v1=([0-9a-f]{64})\Z",
    re.ASCII,
)


def _is_trusted_gateway_batch_request(request, *, audience: str, count: int) -> bool:
    """Verify that a batched API-key exchange was signed by the trusted internal omega-gateway.

    Direct external API-key callers cannot produce this HMAC signature and continue to receive
    400 on any batched request.
    """
    signing = load_shared_secret()
    if signing is None:
        return False
    expected_key_id, secret = signing
    header = request.headers.get(GATEWAY_BATCH_SIGNATURE_HEADER, "")
    match = _GATEWAY_BATCH_SIGNATURE_RE.fullmatch(header)
    if match is None:
        return False
    ts_str, key_id, provided_sig = match.groups()
    try:
        timestamp = int(ts_str)
    except ValueError:
        return False
    if abs(time.time() - timestamp) > GATEWAY_BATCH_MAX_CLOCK_SKEW_SECONDS:
        return False
    if not hmac.compare_digest(key_id, expected_key_id):
        return False
    api_key = request.headers.get("X-Api-Key", "")
    if not api_key:
        return False
    api_key_sha256 = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    message = (
        f"{GATEWAY_BATCH_DOMAIN}{timestamp}.{audience}.{count}.{api_key_sha256}"
    ).encode("ascii")
    expected_sig = hmac.new(secret, message, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected_sig, provided_sig)


def _scope_display_name(scope):
    # Legacy names may contain line breaks. Display metadata must not deny authentication.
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
    # The native resolution may fall back on a selection it cannot use. This endpoint never
    # mints for a different context from the one selected.
    raise PermissionDenied("Selected organization or workspace is unavailable")


class ExchangeUnconfigured(APIException):
    status_code = 503
    default_detail = UNCONFIGURED_MESSAGE
    default_code = UNCONFIGURED_CODE


@workspace_read_only
class OmegaSessionExchangeView(APIView):
    # Minting writes no workspace data, so the native write check must not stop a viewer
    # before this view can tell them why (omega_viewer_not_admitted).
    authentication_classes = [OmegaSessionAuthentication]
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]
    throttle_classes = [OmegaSessionExchangeThrottle]
    # A gateway credential route, not a customer SDK operation.
    swagger_schema = None

    def initial(self, request, *args, **kwargs):
        # The signer is checked before authentication, so an unconfigured server neither reads
        # nor counts a credential.
        try:
            self.signer = HostAssertionSigner.from_environment()
        except DelegationUnavailable as exc:
            raise ExchangeUnconfigured() from exc
        super().initial(request, *args, **kwargs)

    def get_throttles(self):
        # A key exchange was already counted against its key in the authenticator, and counts
        # against its owner here; the browser budget is per user.
        if getattr(self.request, "omega_auth_method", None) == API_KEY:
            return [OmegaApiKeyOwnerThrottle()]
        return super().get_throttles()

    def throttled(self, request, wait):
        raise Throttled(wait=wait, detail=THROTTLED_MESSAGE)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        response["Pragma"] = "no-cache"
        return response

    # Revocation, membership and role are read from the primary, never a lagging replica.
    @primary_required
    def post(self, request):
        req_ser = OmegaSessionExchangeRequestSerializer(data=request.data or {})
        req_ser.is_valid(raise_exception=True)
        data = req_ser.validated_data

        organization = getattr(request, "organization", None)
        workspace = getattr(request, "workspace", None)
        if organization is None or workspace is None:
            raise PermissionDenied("Organization and workspace context are required")
        _assert_selected_context(request, "X-Organization-Id", organization.pk)
        _assert_selected_context(request, "X-Workspace-Id", workspace.pk)

        auth_method = getattr(request, "omega_auth_method", None)
        auth_time: int | None = None
        amr: list[str] | None = None
        api_key_obj = None
        if auth_method == API_KEY:
            if data.get("purpose") in HUMAN_ONLY_PURPOSES:
                raise PermissionDenied(
                    "This purpose requires a browser session.",
                    code="omega_purpose_human_only",
                )
            # Direct external API-key callers cannot batch: keys are minted one per request so a
            # direct caller never obtains 8x45s assertions per throttle unit. Only the trusted
            # internal omega-gateway, authenticated via domain-separated HMAC with the shared
            # host-events secret, may request bounded single-use batches (count <= MAX_BATCH) for
            # its revocation-checked assertion pool.
            if data.get("count") is not None and not _is_trusted_gateway_batch_request(
                request,
                audience=data["audience"],
                count=data["count"],
            ):
                raise ValidationError(
                    {"count": ["Batch assertions require a browser session."]}
                )
            key_id = getattr(request, "omega_api_key_id", None)
            if not key_is_current(key_id, request.user, organization):
                raise refused()
            key = request.org_api_key
            # A key pinned to a workspace acts there or nowhere: never in a fallback workspace
            # the native resolution chose because the pinned one is no longer open to its owner.
            if key.workspace_id is not None and key.workspace_id != workspace.pk:
                raise PermissionDenied(
                    "This API key's workspace is unavailable to its owner"
                )
            api_key_obj = key
            # Publish a throttled HMAC-signed heartbeat into Django's revocation Redis so
            # omega-gateway can verify its dedicated revocation feed before enabling pooling.
            touch_revocation_feed_heartbeat()
        elif auth_method == SESSION:
            # Read again: a sign-out or revocation since authentication mints nothing.
            token_id = getattr(request, "omega_browser_token_id", None)
            browser_token = (
                AuthToken.no_workspace_objects.filter(
                    pk=token_id,
                    user=request.user,
                    user__is_active=True,
                    auth_type=AuthTokenType.ACCESS.value,
                    is_active=True,
                ).first()
                if token_id is not None
                else None
            )
            if browser_token is None:
                raise AuthenticationFailed("Invalid browser access token")
            checked_at = browser_token.interactive_auth_at
            if not is_fresh(browser_token):
                raise reauthentication_required()
            # An OAuth sign-in carries no auth_time: FutureAGI checked no credential itself.
            auth_time = int(checked_at.timestamp()) if checked_at else None
            amr = browser_token.interactive_amr or None
        else:
            raise AuthenticationFailed("Invalid credential")

        # Explicit no_workspace managers prevent stale thread context filtering.
        membership = (
            OrganizationMembership.no_workspace_objects.select_related("organization")
            .filter(user=request.user, organization=organization, is_active=True)
            .first()
        )
        current_workspace = Workspace.no_workspace_objects.filter(
            pk=workspace.pk, organization=organization, is_active=True
        ).first()
        if membership is None or current_workspace is None:
            raise PermissionDenied(
                "Current organization and workspace access is required"
            )
        workspace_membership = WorkspaceMembership.no_workspace_objects.filter(
            user=request.user, workspace=current_workspace, is_active=True
        ).first()
        ws_level = (
            workspace_membership.level_or_legacy if workspace_membership else None
        )
        org_level = membership.level_or_legacy
        try:
            role = delegation_role(org_level, ws_level)
        except ValueError as exc:
            raise PermissionDenied(VIEWER_MESSAGE, code=VIEWER_CODE) from exc

        products, rollout_epoch = exchange_claims(
            organization.pk, current_workspace.pk, route="key_batch"
        )
        count = data.get("count")
        effective_count = count or 1
        # Never pool assertions for an API key nearing its expires_at window.
        if (
            auth_method == API_KEY
            and count is not None
            and api_key_obj is not None
            and api_key_obj.expires_at is not None
            and (api_key_obj.expires_at - timezone.now()).total_seconds() <= 60
        ):
            effective_count = 1
        try:
            issued = [
                self.signer.issue(
                    subject=str(request.user.pk),
                    organization_id=str(organization.pk),
                    workspace_id=str(current_workspace.pk),
                    organization_name=_scope_display_name(membership.organization),
                    workspace_name=_scope_display_name(current_workspace),
                    role=role,
                    audience=data["audience"],
                    purpose=data.get("purpose"),
                    auth_method=auth_method,
                    credential_id=request.omega_credential_id,
                    auth_time=auth_time,
                    amr=amr,
                    products=products,
                    rollout_epoch=rollout_epoch,
                    # This grant changes only workspace tool policy; the role stays capped.
                    policy_workspace_admin=(
                        auth_method == SESSION and org_level == 3 and ws_level == 8
                    ),
                    emergency_control=emergency_authority(
                        org_level, ws_level, auth_method
                    ),
                )
                for _ in range(effective_count)
            ]
        except DelegationUnavailable:
            return Response(
                build_error_envelope(SIGNER_UNAVAILABLE_MESSAGE, status_code=503),
                status=503,
            )
        payload = dict(issued[0])
        if count is not None:
            payload["accessTokens"] = [item["accessToken"] for item in issued]
        out_ser = OmegaSessionExchangeResponseSerializer(data=payload)
        out_ser.is_valid(raise_exception=True)
        return Response(payload)
