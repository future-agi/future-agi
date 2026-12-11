"""OAuth 2.0 authorization code flow endpoints for MCP Server."""

from urllib.parse import urlencode

import structlog
from django.db import DatabaseError, transaction
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import decrypt_message
from accounts.permissions import RequiresIndependentAuth, RequiresUserSignIn
from mcp_server.constants import TOOL_GROUPS
from mcp_server.exceptions import RateLimitBackendUnavailableError
from mcp_server.models.connection import MCPConnection
from mcp_server.models.oauth_client import MCPOAuthClient
from mcp_server.models.oauth_code import MCPOAuthCode
from mcp_server.models.tool_config import MCPToolGroupConfig
from mcp_server.oauth_utils import (
    SCOPED_REFRESH_TOKEN_TYPE,
    generate_authorization_code,
    generate_oauth_token,
    generate_refresh_token,
    is_allowed_redirect_uri,
    verify_client_secret,
)
from mcp_server.serializers.contracts import (
    MCPErrorResponseSerializer,
    MCPOAuthAuthorizeResponseSerializer,
    MCPOAuthConsentRequestSerializer,
    MCPOAuthRedirectResponseSerializer,
    MCPOAuthTokenErrorResponseSerializer,
    MCPOAuthTokenRequestSerializer,
    MCPOAuthTokenResponseSerializer,
)
from mcp_server.throttles import (
    AtomicRateThrottle,
    MCPOAuthTokenClientAuthFailureGlobalThrottle,
    MCPOAuthTokenClientAuthFailureThrottle,
    MCPOAuthTokenClientThrottle,
    MCPOAuthTokenIPThrottle,
    MCPOAuthTokenLockoutThrottle,
    MCPOAuthTokenThrottled,
    clear_invalid_token_attempts,
    is_known_client_source,
    log_token_warning,
    mark_known_client_source,
    record_invalid_token_attempt,
)
from mcp_server.usage_helpers import get_or_create_connection, require_connection_scope
from tfc.utils.api_contracts import validated_request

logger = structlog.get_logger(__name__)


def _client_registry_unavailable_response(protocol="management"):
    if protocol == "oauth":
        return Response(
            {
                "error": "server_error",
                "error_description": "OAuth client registry unavailable",
            },
            status=503,
        )
    return Response(
        {"status": False, "error": "OAuth client registry unavailable"},
        status=503,
    )


def _get_active_oauth_client(client_id, protocol="management"):
    try:
        return MCPOAuthClient.objects.get(client_id=client_id, is_active=True), None
    except MCPOAuthClient.DoesNotExist:
        return None, None
    except DatabaseError:
        logger.exception("mcp_oauth_client_registry_unavailable", client_id=client_id)
        return None, _client_registry_unavailable_response(protocol=protocol)


def _redirect_uri_is_usable(client, redirect_uri):
    """The redirect URI is registered for the client and of an allowed form.

    The form is checked here too, not only at registration, so a client row
    stored with a URI that is no longer allowed cannot be redirected to."""
    if redirect_uri not in client.redirect_uris:
        return False
    if not is_allowed_redirect_uri(redirect_uri):
        logger.warning("mcp_oauth_redirect_uri_not_allowed", client_id=client.client_id)
        return False
    return True


def _consent_redirect(redirect_uri, **params):
    # The validated callback has no fragment. Append to its query verbatim so
    # repeated keys, empty values and the client's encoding are preserved.
    separator = "&" if "?" in redirect_uri else "?"
    return Response(
        {
            "status": True,
            "result": {"redirect_url": f"{redirect_uri}{separator}{urlencode(params)}"},
        }
    )


def _oauth_validation_error_response(errors):
    grant_type_errors = errors.get("grant_type") if isinstance(errors, dict) else None
    error_code = "invalid_request"
    if grant_type_errors and any(
        "valid choice" in str(error) for error in grant_type_errors
    ):
        error_code = "unsupported_grant_type"

    def _field_errors_to_text(field_errors):
        messages = (
            field_errors if isinstance(field_errors, (list, tuple)) else [field_errors]
        )
        return ", ".join(str(error) for error in messages)

    return Response(
        {
            "error": error_code,
            "error_description": "; ".join(
                f"{field}: {_field_errors_to_text(field_errors)}"
                for field, field_errors in errors.items()
            )
            if isinstance(errors, dict)
            else str(errors),
        },
        status=400,
    )


class MCPOAuthAuthorizeView(APIView):
    """GET /mcp/oauth/authorize/ — Return consent screen data."""

    @swagger_auto_schema(
        responses={
            200: MCPOAuthAuthorizeResponseSerializer,
            400: MCPErrorResponseSerializer,
        },
    )
    def get(self, request):
        client_id = request.query_params.get("client_id")
        redirect_uri = request.query_params.get("redirect_uri")
        response_type = request.query_params.get("response_type")
        scope = request.query_params.get("scope", "")
        state = request.query_params.get("state", "")

        if not client_id or not redirect_uri:
            return Response(
                {"status": False, "error": "Missing client_id or redirect_uri"},
                status=400,
            )

        if response_type != "code":
            return Response(
                {"status": False, "error": "Unsupported response_type, must be 'code'"},
                status=400,
            )

        client, error_response = _get_active_oauth_client(client_id)
        if error_response is not None:
            return error_response
        if client is None:
            return Response(
                {"status": False, "error": "Unknown client_id"},
                status=400,
            )

        if not _redirect_uri_is_usable(client, redirect_uri):
            return Response(
                {"status": False, "error": "Invalid redirect_uri"},
                status=400,
            )

        # Parse requested scopes (comma-separated tool group slugs)
        requested_groups = (
            [s.strip() for s in scope.split(",") if s.strip()] if scope else []
        )

        # Build available tool groups with checked status
        available_groups = []
        for slug, meta in TOOL_GROUPS.items():
            available_groups.append(
                {
                    "slug": slug,
                    "name": meta["name"],
                    "description": meta["description"],
                    "checked": slug in requested_groups if requested_groups else True,
                }
            )

        return Response(
            {
                "status": True,
                "result": {
                    "client_name": client.name,
                    "client_id": client.client_id,
                    "redirect_uri": redirect_uri,
                    "state": state,
                    "available_groups": available_groups,
                },
            }
        )


class MCPOAuthConsentView(APIView):
    """POST /mcp/oauth/consent/ — Process user consent decision."""

    permission_classes = [
        IsAuthenticated,
        RequiresIndependentAuth,
        RequiresUserSignIn,
    ]

    @validated_request(
        request_serializer=MCPOAuthConsentRequestSerializer,
        responses={
            200: MCPOAuthRedirectResponseSerializer,
            400: MCPErrorResponseSerializer,
            403: MCPErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request):
        user = request.user
        organization = getattr(request, "organization", None)
        workspace = getattr(request, "workspace", None)
        if workspace is None:
            raise PermissionDenied(
                "Workspace context is required", code="workspace_required"
            )

        client_id = request.validated_data["client_id"]
        redirect_uri = request.validated_data["redirect_uri"]
        state = request.validated_data.get("state", "")
        approved = request.validated_data.get("approved", False)
        selected_groups = request.validated_data.get("selected_groups", [])

        if not organization:
            return Response(
                {"status": False, "error": "No organization context"},
                status=403,
            )
        require_connection_scope(user, organization, workspace)

        client, error_response = _get_active_oauth_client(client_id)
        if error_response is not None:
            return error_response
        if client is None:
            return Response(
                {"status": False, "error": "Unknown client_id"},
                status=400,
            )

        if not _redirect_uri_is_usable(client, redirect_uri):
            return Response(
                {"status": False, "error": "Invalid redirect_uri"},
                status=400,
            )

        # Denied
        if not approved:
            return _consent_redirect(redirect_uri, error="access_denied", state=state)

        # Approved — generate authorization code
        code_value = generate_authorization_code()
        MCPOAuthCode.objects.create(
            code=code_value,
            client=client,
            user=user,
            organization=organization,
            workspace=workspace,
            redirect_uri=redirect_uri,
            scope=selected_groups,
            state=state,
        )

        logger.info(
            "oauth_code_issued",
            client_id=client_id,
            user_id=str(user.id),
            scope=selected_groups,
        )
        return _consent_redirect(redirect_uri, code=code_value, state=state)


class MCPOAuthTokenView(APIView):
    """POST /mcp/oauth/token/ — Exchange code or refresh token for access token."""

    authentication_classes = []
    permission_classes = [AllowAny]
    # The per-IP throttle caps every request from one address. The per-client
    # throttles run inside _authenticate_client: an address new to the client
    # reserves a slot in the shared failure budget before the secret is
    # checked, and the others count once the outcome of client authentication
    # is known.
    throttle_classes = [
        MCPOAuthTokenLockoutThrottle,
        MCPOAuthTokenIPThrottle,
    ]

    def throttled(self, request, wait):
        retry_after = max(int(wait or 1), 1)
        log_token_warning(
            request,
            "mcp_oauth_token_throttled",
            retry_after_seconds=retry_after,
        )
        raise MCPOAuthTokenThrottled(retry_after)

    def handle_exception(self, exc):
        if isinstance(exc, RateLimitBackendUnavailableError):
            retry_after = max(int(exc.retry_after or 1), 1)
            log_token_warning(
                self.request,
                "mcp_oauth_token_rate_limiter_unavailable",
                retry_after_seconds=retry_after,
            )
            return Response(
                {
                    "error": "slow_down",
                    "error_description": "Token throttling temporarily unavailable",
                },
                status=429,
                headers={"Retry-After": str(retry_after)},
            )
        if isinstance(exc, MCPOAuthTokenThrottled):
            retry_after = max(int(exc.wait or 1), 1)
            return Response(
                {str(k): str(v) for k, v in exc.detail.items()},
                status=exc.status_code,
                headers={"Retry-After": str(retry_after)},
            )
        return super().handle_exception(exc)

    def _invalid_token_response(
        self,
        request,
        *,
        error,
        status,
        reason,
        error_description=None,
    ):
        lockout_seconds = record_invalid_token_attempt(request)
        log_token_warning(
            request,
            "mcp_oauth_token_invalid_attempt",
            reason=reason,
            lockout_seconds=lockout_seconds or None,
        )
        body = {"error": error}
        if error_description:
            body["error_description"] = error_description
        return Response(body, status=status)

    def _refuse_throttled(self, request, throttle):
        """Raise an OAuth-shaped 429 with ``throttle``'s retry delay."""
        retry_after = max(int(throttle.wait() or 1), 1)
        log_token_warning(
            request,
            "mcp_oauth_token_throttled",
            retry_after_seconds=retry_after,
            throttle_scope=throttle.scope,
        )
        raise MCPOAuthTokenThrottled(retry_after)

    def _enforce_throttle(self, request, throttle):
        """Raise an OAuth-shaped 429 when ``throttle`` refuses this request."""
        if throttle.allow_request(request, self):
            return
        self._refuse_throttled(request, throttle)

    def _client_auth_failed(self, request, *, reason, failure_reserved=False):
        # Record the invalid attempt first, so a 429 below still counts
        # toward the lockout.
        response = self._invalid_token_response(
            request,
            error="invalid_client",
            status=401,
            reason=reason,
        )
        # Failed client authentication counts toward the per-client budget
        # shared by all addresses and the per-client, per-address budget,
        # never the per-client budget for authenticated requests. A slot
        # reserved before the secret check is already this failure's count
        # in the shared budget. Both are counted before either refusal is
        # raised.
        failure_throttles: list[AtomicRateThrottle] = [
            MCPOAuthTokenClientAuthFailureThrottle()
        ]
        if not failure_reserved:
            failure_throttles.insert(0, MCPOAuthTokenClientAuthFailureGlobalThrottle())
        refused = [
            throttle
            for throttle in failure_throttles
            if not throttle.allow_request(request, self)
        ]
        if refused:
            self._refuse_throttled(
                request, max(refused, key=lambda throttle: throttle.wait() or 0)
            )
        return response

    def _authenticate_client(self, request, client_id, client_secret):
        # An address that has not authenticated this client before reserves a
        # slot in the client's shared failure budget before its secret is
        # checked. Checking the budget and taking the slot is one step, so
        # parallel requests cannot all get through before a failure counts.
        # A failure keeps the slot as its count; a correct secret gives it
        # back. Known addresses are counted only when they fail.
        reserved_budget = None
        if not is_known_client_source(request):
            reserved_budget = MCPOAuthTokenClientAuthFailureGlobalThrottle()
            if not reserved_budget.reserve_request(request, self):
                self._refuse_throttled(request, reserved_budget)
        failure_reserved = reserved_budget is not None
        client, error_response = _get_active_oauth_client(client_id, protocol="oauth")
        if error_response is not None:
            # No secret was checked, so this is not a failed sign-in.
            if reserved_budget is not None:
                reserved_budget.release_reservation()
            return None, error_response
        if client is None:
            return None, self._client_auth_failed(
                request, reason="unknown_client", failure_reserved=failure_reserved
            )
        if not verify_client_secret(client_secret, client.client_secret_hash):
            return None, self._client_auth_failed(
                request,
                reason="invalid_client_secret",
                failure_reserved=failure_reserved,
            )
        if reserved_budget is not None:
            reserved_budget.release_reservation()
        mark_known_client_source(request)
        # The shared per-client budget counts only requests that proved they
        # hold the client secret.
        self._enforce_throttle(request, MCPOAuthTokenClientThrottle())
        return client, None

    @validated_request(
        request_serializer=MCPOAuthTokenRequestSerializer,
        responses={
            200: MCPOAuthTokenResponseSerializer,
            400: MCPOAuthTokenErrorResponseSerializer,
            401: MCPOAuthTokenErrorResponseSerializer,
            429: openapi.Response(
                "Too many requests",
                MCPOAuthTokenErrorResponseSerializer,
                headers={
                    "Retry-After": openapi.Schema(
                        type=openapi.TYPE_INTEGER,
                        description="Seconds before retrying the token request.",
                    )
                },
            ),
        },
        validation_error_response=_oauth_validation_error_response,
    )
    def post(self, request):
        data = request.validated_data
        grant_type = data.get("grant_type")

        if grant_type == "authorization_code":
            return self._handle_authorization_code(request, data)
        elif grant_type == "refresh_token":
            return self._handle_refresh_token(request, data)
        else:
            return Response(
                {"error": "unsupported_grant_type"},
                status=400,
            )

    def _handle_authorization_code(self, request, data):
        code = data.get("code")
        client_id = data.get("client_id")
        client_secret = data.get("client_secret")

        if not all([code, client_id, client_secret]):
            return Response({"error": "invalid_request"}, status=400)

        client, error_response = self._authenticate_client(
            request, client_id, client_secret
        )
        if error_response is not None:
            return error_response

        # Preserve protocol errors before opening a transaction. Only a validated
        # client can reach the locked, scope-checked exchange below.
        return self._exchange_authorization_code(request, data, client)

    @transaction.atomic
    def _exchange_authorization_code(self, request, data, client):
        code = data.get("code")
        client_id = data.get("client_id")
        redirect_uri = data.get("redirect_uri")

        # Validate authorization code
        try:
            auth_code = (
                MCPOAuthCode.objects.select_for_update(of=("self",))
                .select_related("user", "organization", "workspace")
                .get(code=code, client=client, used=False)
            )
        except MCPOAuthCode.DoesNotExist:
            return self._invalid_token_response(
                request,
                error="invalid_grant",
                status=400,
                reason="authorization_code_not_found",
            )

        if auth_code.is_expired:
            return self._invalid_token_response(
                request,
                error="invalid_grant",
                status=400,
                reason="authorization_code_expired",
                error_description="Code expired",
            )

        if redirect_uri and auth_code.redirect_uri != redirect_uri:
            return self._invalid_token_response(
                request,
                error="invalid_grant",
                status=400,
                reason="redirect_uri_mismatch",
                error_description="Redirect URI mismatch",
            )

        # The code is the caller's authenticated user/org/workspace binding.
        # Reject unbound codes and conflicts instead of adopting historical rows.
        try:
            connection = get_or_create_connection(
                auth_code.user,
                auth_code.organization,
                auth_code.workspace,
                connection_mode="remote",
            )
        except PermissionDenied:
            return self._invalid_token_response(
                request,
                error="invalid_grant",
                status=400,
                reason="authorization_code_scope_mismatch",
            )

        # Atomically claim the code before minting tokens: a compare-and-swap
        # `UPDATE ... SET used=true WHERE pk=? AND used=false`, so exactly one
        # exchange can flip the flag even if the row lock above is ever lost.
        # A rollback below returns the code to unused with everything else.
        claimed = MCPOAuthCode.objects.filter(pk=auth_code.pk, used=False).update(
            used=True
        )
        if not claimed:
            logger.warning(
                "oauth_code_replay_rejected",
                client_id=client_id,
                user_id=str(auth_code.user.id),
            )
            return self._invalid_token_response(
                request,
                error="invalid_grant",
                status=400,
                reason="authorization_code_replayed",
                error_description="Code already used",
            )
        auth_code.used = True

        # Generate tokens
        access_token, expires_at = generate_oauth_token(
            user_id=auth_code.user.id,
            org_id=auth_code.organization.id,
            workspace_id=auth_code.workspace.id if auth_code.workspace else None,
            client_id=client_id,
            scope=auth_code.scope,
        )
        refresh_token = generate_refresh_token(
            user_id=auth_code.user.id,
            org_id=auth_code.organization.id,
            client_id=client_id,
            scope=auth_code.scope,
        )

        # Repeat all binding predicates on the write; never update by pk alone.
        updated = MCPConnection.no_workspace_objects.filter(
            pk=connection.pk,
            user=auth_code.user,
            organization=auth_code.organization,
            workspace=auth_code.workspace,
            deleted=False,
        ).update(
            oauth_token_encrypted=access_token,
            oauth_refresh_token_encrypted=refresh_token,
            oauth_token_expires_at=expires_at,
        )
        if updated != 1:
            transaction.set_rollback(True)
            return self._invalid_token_response(
                request,
                error="invalid_grant",
                status=400,
                reason="connection_scope_changed",
            )

        clear_invalid_token_attempts(request)

        # Initialize dashboard defaults if needed. Consent belongs to this grant,
        # not to the connection shared with other clients.
        MCPToolGroupConfig.no_workspace_objects.get_or_create(connection=connection)

        logger.info(
            "oauth_token_issued",
            client_id=client_id,
            user_id=str(auth_code.user.id),
            grant_type="authorization_code",
        )

        return Response(
            {
                "access_token": access_token,
                "token_type": "Bearer",
                "expires_in": 3600,
                "refresh_token": refresh_token,
                "scope": ",".join(auth_code.scope),
            }
        )

    def _handle_refresh_token(self, request, data):
        refresh_token = data.get("refresh_token")
        client_id = data.get("client_id")
        client_secret = data.get("client_secret")

        if not all([refresh_token, client_id, client_secret]):
            return Response({"error": "invalid_request"}, status=400)

        client, error_response = self._authenticate_client(
            request, client_id, client_secret
        )
        if error_response is not None:
            return error_response

        try:
            payload = decrypt_message(refresh_token)
        except AuthenticationFailed:
            payload = {}

        if payload.get("type") == "mcp_refresh":
            # A retry with a server-issued, retired token is not a failed guess.
            log_token_warning(
                request,
                "mcp_oauth_token_reauthorization_required",
                reason="retired_refresh_token_type",
            )
            return Response(
                {
                    "error": "invalid_grant",
                    "error_description": "Authorize again to renew this grant",
                },
                status=400,
            )
        if payload.get("type") != SCOPED_REFRESH_TOKEN_TYPE:
            return self._invalid_token_response(
                request,
                error="invalid_grant",
                status=400,
                reason="invalid_refresh_token",
                error_description="Authorize again to renew this grant",
            )

        if payload.get("client_id") != client_id:
            return self._invalid_token_response(
                request,
                error="invalid_grant",
                status=400,
                reason="refresh_token_client_mismatch",
            )

        user_id = payload.get("user_id")
        org_id = payload.get("org_id")
        if not user_id or not org_id:
            return self._invalid_token_response(
                request,
                error="invalid_grant",
                status=400,
                reason="refresh_token_missing_owner",
            )

        # Refresh tokens are opaque workspace grants: the exact stored token
        # association is authoritative (the encrypted payload has user/org only).
        # Never derive a workspace from the request or a default-manager fallback.
        try:
            connection = MCPConnection.no_workspace_objects.get(
                user_id=user_id,
                organization_id=org_id,
                workspace__isnull=False,
                workspace__organization_id=org_id,
                oauth_refresh_token_encrypted=refresh_token,
                deleted=False,
            )
        except (MCPConnection.DoesNotExist, MCPConnection.MultipleObjectsReturned):
            return self._invalid_token_response(
                request,
                error="invalid_grant",
                status=400,
                reason="refresh_connection_not_found",
            )

        # A refresh token mints a new access token only for an active account.
        if not connection.user.is_active:
            return self._invalid_token_response(
                request,
                error="invalid_grant",
                status=400,
                reason="refresh_account_inactive",
            )

        # A malformed scope cannot be reconstructed from dashboard settings.
        scope = payload.get("scope")
        if not isinstance(scope, list) or not all(isinstance(s, str) for s in scope):
            return self._invalid_token_response(
                request,
                error="invalid_grant",
                status=400,
                reason="refresh_grant_scope_missing",
                error_description="Authorize again to renew this grant",
            )
        clear_invalid_token_attempts(request)

        # Generate new access token
        access_token, expires_at = generate_oauth_token(
            user_id=user_id,
            org_id=org_id,
            workspace_id=(
                str(connection.workspace_id) if connection.workspace_id else None
            ),
            client_id=client_id,
            scope=scope,
        )

        # Preserve the exact user/org/workspace/token association on the write.
        updated = MCPConnection.no_workspace_objects.filter(
            pk=connection.pk,
            user_id=user_id,
            organization_id=org_id,
            workspace_id=connection.workspace_id,
            workspace__organization_id=org_id,
            oauth_refresh_token_encrypted=refresh_token,
            deleted=False,
        ).update(
            oauth_token_encrypted=access_token,
            oauth_token_expires_at=expires_at,
        )
        if updated != 1:
            return self._invalid_token_response(
                request,
                error="invalid_grant",
                status=400,
                reason="refresh_connection_scope_changed",
            )

        logger.info(
            "oauth_token_refreshed",
            client_id=client_id,
            user_id=user_id,
            grant_type="refresh_token",
        )

        return Response(
            {
                "access_token": access_token,
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": ",".join(scope),
            }
        )
