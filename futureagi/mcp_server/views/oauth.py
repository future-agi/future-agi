"""OAuth 2.0 authorization code flow endpoints for MCP Server."""

from urllib.parse import urlencode

import structlog
from django.core.cache import cache
from django.db import DatabaseError, transaction
from django.utils import timezone
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import decrypt_message
from accounts.permissions import RequiresIndependentAuth, RequiresUserSignIn
from accounts.waitlist.gate import org_is_gated
from mcp_server.constants import build_oauth_consent_groups
from mcp_server.exceptions import RateLimitBackendUnavailableError
from mcp_server.models.connection import MCPConnection
from mcp_server.models.oauth_client import MCPOAuthClient
from mcp_server.models.oauth_code import MCPOAuthCode
from mcp_server.oauth_revocation import (
    connection_api_key_is_usable,
    connection_generation_matches,
    ensure_active_grant_connection,
    ensure_connection_generation,
    get_legacy_code_binding,
    grant_connection_is_usable,
    principal_revoked_since,
    record_legacy_code_binding,
    resolve_accessible_workspace,
)
from mcp_server.oauth_utils import (
    SCOPED_REFRESH_TOKEN_TYPE,
    generate_authorization_code,
    generate_oauth_token,
    generate_refresh_token,
    is_allowed_redirect_uri,
    session_hash_matches,
    validate_pkce_challenge,
    verify_client_secret,
    verify_pkce_code_verifier,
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
    alert_client_auth_failure_budget_exhausted,
    clear_invalid_token_attempts,
    is_client_auth_failure_budget_alert_recent,
    is_known_client_source,
    log_token_warning,
    mark_client_auth_failure_budget_alert_suppressed,
    mark_known_client_source,
    oauth_token_context,
    record_invalid_token_attempt,
    request_data_value,
)
from tfc.utils.api_contracts import validated_request

logger = structlog.get_logger(__name__)
LEGACY_CODE_SESSION_PREFIX = "mcp_legacy_oauth_code_session:"
LEGACY_CODE_PKCE_PREFIX = "mcp_legacy_oauth_code_pkce:"
LEGACY_CODE_SESSION_TTL = 600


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
    # The validated callback has no fragment and no reserved OAuth query names.
    # Append to its query verbatim so repeated client keys, empty values, and
    # the client's encoding are preserved while each response parameter appears
    # once.
    if "?" not in redirect_uri:
        separator = "?"
    elif redirect_uri.endswith(("?", "&")):
        separator = ""
    else:
        separator = "&"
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
        code_challenge = request.query_params.get("code_challenge", "")
        code_challenge_method = request.query_params.get("code_challenge_method", "")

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

        pkce_challenge, pkce_error = validate_pkce_challenge(
            code_challenge, code_challenge_method
        )
        if pkce_error is not None:
            return Response(
                {"status": False, "error": pkce_error},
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

        pkce_challenge, pkce_error = validate_pkce_challenge(
            code_challenge, code_challenge_method
        )
        if pkce_error is not None:
            return Response(
                {"status": False, "error": pkce_error},
                status=400,
            )

        # Parse requested scopes (comma-separated tool group slugs)
        requested_groups = (
            [s.strip() for s in scope.split(",") if s.strip()] if scope else []
        )

        # Build available tool groups with checked status
        available_groups = build_oauth_consent_groups(requested_groups)

        result = {
            "client_name": client.name,
            "client_id": client.client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "available_groups": available_groups,
        }
        if pkce_challenge is not None:
            result["code_challenge"] = pkce_challenge
            result["code_challenge_method"] = "S256"

        return Response({"status": True, "result": result})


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
        organization = getattr(request, "organization", None) or getattr(
            user, "organization", None
        )
        workspace = getattr(request, "workspace", None)

        client_id = request.validated_data["client_id"]
        redirect_uri = request.validated_data["redirect_uri"]
        state = request.validated_data.get("state", "")
        approved = request.validated_data.get("approved", False)
        selected_groups = request.validated_data.get("selected_groups", [])
        code_challenge = request.validated_data.get("code_challenge", "")
        code_challenge_method = request.validated_data.get("code_challenge_method", "")

        if not organization:
            return Response(
                {"status": False, "error": "No organization context"},
                status=403,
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

        pkce_challenge, pkce_error = validate_pkce_challenge(
            code_challenge, code_challenge_method
        )
        if pkce_error is not None:
            return Response(
                {"status": False, "error": pkce_error},
                status=400,
            )

        # Denied
        if not approved:
            return _consent_redirect(redirect_uri, error="access_denied", state=state)

        resolved_workspace, workspace_ok = resolve_accessible_workspace(
            user,
            organization,
            workspace.id if workspace else None,
        )
        # By design, MCP OAuth consent requires a resolved workspace; an org
        # admin with no accessible/resolved workspace receives 403 here rather
        # than issuing a workspace-less grant.
        if not workspace_ok or resolved_workspace is None:
            return Response(
                {"status": False, "error": "Access denied to this workspace"},
                status=403,
            )

        existing_connection = MCPConnection.no_workspace_objects.filter(
            user=user,
            workspace=resolved_workspace,
            deleted=False,
        ).first()
        if existing_connection is not None and (
            existing_connection.organization_id != organization.id
            or not existing_connection.is_active
            or not connection_api_key_is_usable(existing_connection)
        ):
            return Response(
                {
                    "status": False,
                    "error": "MCP connection is disabled or unavailable",
                },
                status=403,
            )

        # Approved — generate authorization code
        code_value = generate_authorization_code()
        auth_code = MCPOAuthCode.objects.create(
            code=code_value,
            client=client,
            user=user,
            organization=organization,
            workspace=resolved_workspace,
            redirect_uri=redirect_uri,
            scope=selected_groups,
            state=state,
        )
        cache.set(
            f"{LEGACY_CODE_SESSION_PREFIX}{code_value}",
            user.get_session_auth_hash(),
            LEGACY_CODE_SESSION_TTL,
        )
        if pkce_challenge is not None:
            cache.set(
                f"{LEGACY_CODE_PKCE_PREFIX}{code_value}",
                {
                    "code_challenge": pkce_challenge,
                    "code_challenge_method": "S256",
                },
                LEGACY_CODE_SESSION_TTL,
            )
        if existing_connection is not None:
            record_legacy_code_binding(auth_code.pk, existing_connection)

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

    def _alert_client_failure_budget_exhausted(
        self,
        request,
        throttle: MCPOAuthTokenClientAuthFailureGlobalThrottle,
        *,
        client: MCPOAuthClient | None = None,
        retry_after_seconds: int | None = None,
    ) -> None:
        """Alert operators when a registered client's shared failure budget is full."""
        if client is None:
            client_id = request_data_value(request, "client_id")
            if not client_id or is_client_auth_failure_budget_alert_recent(client_id):
                return
            try:
                client = (
                    MCPOAuthClient.objects.filter(client_id=client_id, is_active=True)
                    .only("client_id", "name")
                    .first()
                )
            except DatabaseError:
                logger.warning(
                    "mcp_oauth_client_alert_lookup_failed",
                    **oauth_token_context(request),
                    exc_info=True,
                )
                return
            if client is None:
                mark_client_auth_failure_budget_alert_suppressed(client_id, throttle)
                return
        alert_client_auth_failure_budget_exhausted(
            request,
            client_id=client.client_id,
            client_name=client.name,
            throttle=throttle,
            retry_after_seconds=retry_after_seconds,
        )

    def _client_auth_failed(
        self,
        request,
        *,
        reason,
        reserved_budget: MCPOAuthTokenClientAuthFailureGlobalThrottle | None = None,
        client: MCPOAuthClient | None = None,
    ):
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
        global_throttle = reserved_budget
        if global_throttle is None:
            global_throttle = MCPOAuthTokenClientAuthFailureGlobalThrottle()
            failure_throttles.insert(0, global_throttle)
        refused = [
            throttle
            for throttle in failure_throttles
            if not throttle.allow_request(request, self)
        ]
        global_refused = global_throttle in refused
        if client is not None and (
            global_refused or global_throttle.is_budget_exhausted(request, self)
        ):
            retry_after = (
                max(int(global_throttle.wait() or 1), 1) if global_refused else None
            )
            self._alert_client_failure_budget_exhausted(
                request,
                global_throttle,
                client=client,
                retry_after_seconds=retry_after,
            )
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
                retry_after = max(int(reserved_budget.wait() or 1), 1)
                self._alert_client_failure_budget_exhausted(
                    request,
                    reserved_budget,
                    retry_after_seconds=retry_after,
                )
                self._refuse_throttled(request, reserved_budget)
        client, error_response = _get_active_oauth_client(client_id, protocol="oauth")
        if error_response is not None:
            # No secret was checked, so this is not a failed sign-in.
            if reserved_budget is not None:
                reserved_budget.release_reservation()
            return None, error_response
        if client is None:
            return None, self._client_auth_failed(
                request, reason="unknown_client", reserved_budget=reserved_budget
            )
        if not verify_client_secret(client_secret, client.client_secret_hash):
            return None, self._client_auth_failed(
                request,
                reason="invalid_client_secret",
                reserved_budget=reserved_budget,
                client=client,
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
        redirect_uri = data.get("redirect_uri")
        code_verifier = data.get("code_verifier") or None

        if not all([code, client_id, client_secret]):
            return Response({"error": "invalid_request"}, status=400)

        client, error_response = self._authenticate_client(
            request, client_id, client_secret
        )
        if error_response is not None:
            return error_response

        # Validate authorization code
        try:
            auth_code = MCPOAuthCode.objects.select_related(
                "user", "organization", "workspace"
            ).get(code=code, client=client, used=False)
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

        if not redirect_uri or auth_code.redirect_uri != redirect_uri:
            return self._invalid_token_response(
                request,
                error="invalid_grant",
                status=400,
                reason="redirect_uri_mismatch",
                error_description="Redirect URI mismatch",
            )

        pkce_data = cache.get(f"{LEGACY_CODE_PKCE_PREFIX}{code}")
        expected_challenge = (
            pkce_data.get("code_challenge") if isinstance(pkce_data, dict) else None
        )
        if not verify_pkce_code_verifier(code_verifier, expected_challenge):
            return self._invalid_token_response(
                request,
                error="invalid_grant",
                status=400,
                reason="pkce_verification_failed",
                error_description="Invalid code_verifier",
            )

        if org_is_gated(auth_code.organization_id):
            return self._invalid_token_response(
                request, error="invalid_grant", status=400, reason="waitlisted"
            )

        code_binding = get_legacy_code_binding(auth_code.pk) or {}
        expected_connection_id = code_binding.get("connection_id")
        expected_generation = code_binding.get("connection_generation")
        expected_api_key_id = code_binding.get("api_key_id")

        workspace, workspace_ok = resolve_accessible_workspace(
            auth_code.user,
            auth_code.organization,
            auth_code.workspace_id,
        )
        if (
            not auth_code.user.is_active
            or auth_code.user.get_membership_level(auth_code.organization) is None
            or not workspace_ok
            or workspace is None
            or principal_revoked_since(
                auth_code.user_id,
                auth_code.organization_id,
                auth_code.created_at,
                fail_open_on_cache_error=True,
            )
            or not grant_connection_is_usable(
                auth_code.user,
                auth_code.organization,
                workspace,
                connection_id=expected_connection_id,
                expected_generation=expected_generation,
                expected_api_key_id=expected_api_key_id,
                issued_at=auth_code.created_at,
            )
        ):
            MCPOAuthCode.objects.filter(pk=auth_code.pk, used=False).update(used=True)
            log_token_warning(
                request,
                "mcp_oauth_code_revoked",
                reason="grant_no_longer_active",
            )
            return Response(
                {
                    "error": "invalid_grant",
                    "error_description": "Authorization code is no longer valid",
                },
                status=400,
            )

        # Atomically claim the code before minting tokens. Django compiles this to a
        # single `UPDATE ... SET used=true WHERE pk=? AND used=false`, so exactly one
        # of two concurrent exchanges can flip the flag; `.update()` returns the number
        # of rows it changed. Without this compare-and-swap, two requests could both
        # pass the `used=False` read above and each mint a valid token (code replay).
        bound_session_hash = cache.get(f"{LEGACY_CODE_SESSION_PREFIX}{code}")
        if not auth_code.user.is_active or not session_hash_matches(
            auth_code.user, bound_session_hash
        ):
            return self._invalid_token_response(
                request,
                error="invalid_grant",
                status=400,
                reason="code_session_invalidated",
                error_description="Authorize again to renew this grant",
            )

        claimed = MCPOAuthCode.objects.filter(pk=auth_code.pk, used=False).update(
            used=True
        )
        if not claimed:
            # Lost the race — another exchange consumed this code first.
            logger.warning(
                "oauth_code_replay_rejected",
                client_id=client_id,
                user_id=str(auth_code.user.id),
            )
            return Response(
                {
                    "error": "invalid_grant",
                    "error_description": "Code already used",
                },
                status=400,
            )
        cache.delete(f"{LEGACY_CODE_SESSION_PREFIX}{code}")
        cache.delete(f"{LEGACY_CODE_PKCE_PREFIX}{code}")
        session_hash = bound_session_hash

        with transaction.atomic():
            auth_code.user.refresh_from_db(fields=["is_active", "password"])
            locked_workspace, locked_workspace_ok = resolve_accessible_workspace(
                auth_code.user,
                auth_code.organization,
                auth_code.workspace_id,
            )
            if (
                not auth_code.user.is_active
                or not session_hash_matches(auth_code.user, session_hash)
                or auth_code.user.get_membership_level(auth_code.organization) is None
                or not locked_workspace_ok
                or locked_workspace is None
            ):
                log_token_warning(
                    request,
                    "mcp_oauth_code_revoked",
                    reason="principal_revoked_in_flight",
                )
                return Response(
                    {
                        "error": "invalid_grant",
                        "error_description": "Authorization code is no longer valid",
                    },
                    status=400,
                )

            connection = ensure_active_grant_connection(
                auth_code.user,
                auth_code.organization,
                locked_workspace,
                connection_id=expected_connection_id,
                expected_generation=expected_generation,
                expected_api_key_id=expected_api_key_id,
                issued_at=auth_code.created_at,
                lock=True,
            )
            if connection is None:
                log_token_warning(
                    request,
                    "mcp_oauth_code_revoked",
                    reason="connection_no_longer_active",
                )
                return Response(
                    {
                        "error": "invalid_grant",
                        "error_description": "Authorization code is no longer valid",
                    },
                    status=400,
                )

            connection_generation = ensure_connection_generation(
                connection.pk, connection=connection
            )
            bound_api_key_id = (
                str(connection.api_key_id)
                if connection.api_key_id is not None
                else None
            )

            # Generate tokens bound to this active connection row.
            access_token, expires_at = generate_oauth_token(
                user_id=auth_code.user.id,
                org_id=auth_code.organization.id,
                workspace_id=str(locked_workspace.id),
                client_id=client_id,
                scope=auth_code.scope,
                session_hash=session_hash,
                connection_id=connection.pk,
                connection_generation=connection_generation,
                api_key_id=bound_api_key_id,
                db_backed=True,
            )
            refresh_token = generate_refresh_token(
                user_id=auth_code.user.id,
                org_id=auth_code.organization.id,
                client_id=client_id,
                scope=auth_code.scope,
                session_hash=session_hash,
                connection_id=connection.pk,
                connection_generation=connection_generation,
                api_key_id=bound_api_key_id,
            )

            updated = MCPConnection.no_workspace_objects.filter(
                pk=connection.pk,
                user=auth_code.user,
                organization=auth_code.organization,
                is_active=True,
                deleted=False,
            ).update(
                oauth_token_encrypted=access_token,
                oauth_refresh_token_encrypted=refresh_token,
                oauth_token_expires_at=expires_at,
                updated_at=timezone.now(),
            )
            if not updated:
                log_token_warning(
                    request,
                    "mcp_oauth_code_revoked",
                    reason="connection_revoked_during_exchange",
                )
                return Response(
                    {
                        "error": "invalid_grant",
                        "error_description": "Authorization code is no longer valid",
                    },
                    status=400,
                )

        clear_invalid_token_attempts(request)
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

        user_id = payload["user_id"]
        org_id = payload["org_id"]

        # Find the active connection holding this refresh token and its workspace.
        connection = (
            MCPConnection.no_workspace_objects.select_related("user", "organization")
            .filter(
                user_id=user_id,
                organization_id=org_id,
                oauth_refresh_token_encrypted=refresh_token,
                is_active=True,
                deleted=False,
            )
            .first()
        )
        if connection is None:
            return self._invalid_token_response(
                request,
                error="invalid_grant",
                status=400,
                reason="refresh_connection_not_found",
            )

        if not connection.user.is_active or not session_hash_matches(
            connection.user, payload.get("session_hash")
        ):
            return self._invalid_token_response(
                request,
                error="invalid_grant",
                status=400,
                reason="refresh_session_invalidated",
                error_description="Authorize again to renew this grant",
            )

        if org_is_gated(org_id):
            return self._invalid_token_response(
                request, error="invalid_grant", status=400, reason="waitlisted"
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

        if connection.workspace_id is None:
            log_token_warning(
                request,
                "mcp_oauth_refresh_revoked",
                reason="connection_missing_workspace",
            )
            return Response(
                {
                    "error": "invalid_grant",
                    "error_description": "Authorize again to renew this grant",
                },
                status=400,
            )

        expected_connection_id = payload.get("connection_id")
        expected_generation = payload.get("connection_generation")
        expected_api_key_id = payload.get("api_key_id")

        workspace, workspace_ok = resolve_accessible_workspace(
            connection.user,
            connection.organization,
            connection.workspace_id,
        )
        if (
            not connection.user.is_active
            or connection.user.get_membership_level(connection.organization) is None
            or not workspace_ok
            or workspace is None
            or (
                expected_connection_id is not None
                and str(connection.pk) != str(expected_connection_id)
            )
            or (
                expected_generation is not None
                and not connection_generation_matches(
                    connection.pk, expected_generation, connection=connection
                )
            )
            or not connection_api_key_is_usable(
                connection, expected_api_key_id=expected_api_key_id
            )
        ):
            log_token_warning(
                request,
                "mcp_oauth_refresh_revoked",
                reason="grant_no_longer_active",
            )
            return Response(
                {
                    "error": "invalid_grant",
                    "error_description": "Authorize again to renew this grant",
                },
                status=400,
            )

        active_generation = (
            str(expected_generation)
            if expected_generation is not None
            else ensure_connection_generation(connection.pk, connection=connection)
        )
        if expected_api_key_id is not None:
            active_api_key_id: str | None = str(expected_api_key_id)
        elif connection.api_key_id is not None:
            active_api_key_id = str(connection.api_key_id)
        else:
            active_api_key_id = None

        # Generate the new access token, then lock and conditionally update the
        # row so an in-flight refresh cannot complete after revocation commits.
        access_token, expires_at = generate_oauth_token(
            user_id=user_id,
            org_id=org_id,
            workspace_id=str(workspace.id),
            client_id=client_id,
            scope=scope,
            session_hash=connection.user.get_session_auth_hash(),
            connection_id=connection.pk,
            connection_generation=active_generation,
            api_key_id=active_api_key_id,
            db_backed=True,
        )
        new_refresh_token = generate_refresh_token(
            user_id=user_id,
            org_id=org_id,
            client_id=client_id,
            scope=scope,
            session_hash=connection.user.get_session_auth_hash(),
            connection_id=connection.pk,
            connection_generation=active_generation,
            api_key_id=active_api_key_id,
        )

        with transaction.atomic():
            locked = (
                MCPConnection.no_workspace_objects.select_for_update(of=("self",))
                .select_related("user", "organization")
                .filter(
                    pk=connection.pk,
                    user_id=user_id,
                    organization_id=org_id,
                    workspace_id=connection.workspace_id,
                    oauth_refresh_token_encrypted=refresh_token,
                    is_active=True,
                    deleted=False,
                )
                .first()
            )
            if locked is None or locked.workspace_id is None:
                log_token_warning(
                    request,
                    "mcp_oauth_refresh_revoked",
                    reason="connection_revoked_in_flight",
                )
                return Response(
                    {
                        "error": "invalid_grant",
                        "error_description": "Authorize again to renew this grant",
                    },
                    status=400,
                )
            locked_workspace, locked_workspace_ok = resolve_accessible_workspace(
                locked.user,
                locked.organization,
                locked.workspace_id,
            )
            if (
                not locked.user.is_active
                or not session_hash_matches(locked.user, payload.get("session_hash"))
                or locked.user.get_membership_level(locked.organization) is None
                or not locked_workspace_ok
                or locked_workspace is None
                or (
                    expected_generation is not None
                    and not connection_generation_matches(
                        locked.pk, expected_generation, connection=locked
                    )
                )
                or not connection_api_key_is_usable(
                    locked, expected_api_key_id=expected_api_key_id
                )
            ):
                log_token_warning(
                    request,
                    "mcp_oauth_refresh_revoked",
                    reason="principal_revoked_in_flight",
                )
                return Response(
                    {
                        "error": "invalid_grant",
                        "error_description": "Authorize again to renew this grant",
                    },
                    status=400,
                )
            updated = MCPConnection.no_workspace_objects.filter(
                pk=locked.pk,
                user_id=user_id,
                organization_id=org_id,
                workspace_id=locked.workspace_id,
                oauth_refresh_token_encrypted=refresh_token,
                is_active=True,
                deleted=False,
            ).update(
                oauth_token_encrypted=access_token,
                oauth_token_expires_at=expires_at,
                oauth_refresh_token_encrypted=new_refresh_token,
                updated_at=timezone.now(),
            )
            if not updated:
                log_token_warning(
                    request,
                    "mcp_oauth_refresh_revoked",
                    reason="connection_revoked_during_update",
                )
                return Response(
                    {
                        "error": "invalid_grant",
                        "error_description": "Authorize again to renew this grant",
                    },
                    status=400,
                )

        clear_invalid_token_attempts(request)

        logger.info(
            "oauth_token_refreshed",
            client_id=client_id,
            user_id=user_id,
            grant_type="refresh_token",
        )

        return Response(
            {
                "access_token": access_token,
                "refresh_token": new_refresh_token,
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": ",".join(scope),
            }
        )
