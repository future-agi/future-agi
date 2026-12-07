import structlog
from django.core.cache import cache
from django.db import connections
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.authentication import (
    APIKeyAuthentication,
    LangfuseBasicAuthentication,
    decrypt_message,
    generate_encrypted_message,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import (
    ApiDetailErrorResponseSerializer,
    ApiTextErrorResponseSerializer,
    HealthCheckResponseSerializer,
    LangfuseHealthResponseSerializer,
    LangfuseTracesResponseSerializer,
)
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

AUTH_STACK_OK_MARKER = "auth-stack-ok"
AUTH_STACK_UNAVAILABLE_MESSAGE = "auth-stack-unavailable"

# Fixed probe values: never a user, an email or anything taken from the request.
_AUTH_PROBE_CACHE_KEY = "auth_stack_health_probe"
_AUTH_PROBE_CACHE_VALUE = "auth-stack-health"
_AUTH_PROBE_CACHE_TTL = 30
_AUTH_PROBE_PAYLOAD = {"probe": "auth-stack-health"}


def _auth_cache_up() -> bool:
    """Write a fixed key that expires in seconds and read it back, on the
    cache sign-in uses for its attempt counters, IP blocks and issued tokens.
    Every sign-in writes there, so a cache that still answers reads but
    refuses writes (full, or a read-only replica) counts as down."""
    cache.set(_AUTH_PROBE_CACHE_KEY, _AUTH_PROBE_CACHE_VALUE, _AUTH_PROBE_CACHE_TTL)
    return cache.get(_AUTH_PROBE_CACHE_KEY) == _AUTH_PROBE_CACHE_VALUE


def _auth_database_up() -> bool:
    """One query on the database sign-in reads accounts from and writes
    tokens to: it must answer, and be neither a standby in recovery nor
    read-only. No table is read, so no user row is looked up."""
    with connections["default"].cursor() as cursor:
        cursor.execute(
            "SELECT pg_is_in_recovery(), current_setting('transaction_read_only')"
        )
        in_recovery, read_only = cursor.fetchone()
    return not in_recovery and read_only == "off"


def _auth_token_crypto_up() -> bool:
    """Encrypt and decrypt a fixed payload with the functions that sign and
    read the tokens sign-in issues."""
    decrypted = decrypt_message(generate_encrypted_message(_AUTH_PROBE_PAYLOAD))
    return decrypted == _AUTH_PROBE_PAYLOAD


_AUTH_STACK_PROBES = (
    ("cache", _auth_cache_up),
    ("database", _auth_database_up),
    ("token_crypto", _auth_token_crypto_up),
)


class HealthCheckView(APIView):
    """
    Health check endpoint that returns 200 status when server is up.
    No authentication required for this endpoint.
    """

    _gm = GeneralMethods()

    @validated_request(
        responses={
            200: HealthCheckResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        }
    )
    def get(self, request, *args, **kwargs):
        """
        GET method for health check.
        Returns 200 OK with a simple status message.
        """
        return self._gm.success_response("Server is up and running")


class AuthStackHealthView(APIView):
    """``GET /health/auth/``: whether sign-in and sign-up can work, for uptime
    checks.

    The request passes through the same middleware and the same default
    authentication classes as the sign-up POST. It then probes, with fixed
    values only, what sign-in depends on: the cache, which must take a write
    of a fixed key that expires in seconds and read it back; the database,
    which must answer and be neither a standby in recovery nor read-only;
    and token encryption. No credentials, no reCAPTCHA, no user lookup and
    no database writes.

    Returns 200 with the ``auth-stack-ok`` marker when every probe passes,
    and 503 with a fixed body when any fails. Which probe failed is logged,
    never returned. The path does not end in ``login/``, ``token/`` or
    ``signup/``, so the sign-in IP limits never count or block it.
    """

    # authentication_classes is left at the project default on purpose: with
    # no credentials it authenticates no one, as it does for sign-up.
    permission_classes = [AllowAny]
    throttle_classes = []
    _gm = GeneralMethods()

    @validated_request(
        responses={
            200: HealthCheckResponseSerializer,
            500: ApiTextErrorResponseSerializer,
            503: ApiTextErrorResponseSerializer,
        }
    )
    def get(self, request, *args, **kwargs):
        for component, probe in _AUTH_STACK_PROBES:
            try:
                # Fail closed: an exception, or a probe that answers anything
                # but True, is a down dependency. Nothing it raises may escape
                # as a 401 or a 500.
                failure = None if probe() is True else "unexpected_result"
            except Exception as exc:  # noqa: BLE001 - any failure is a down dependency
                # Error text can carry hosts and ports, so only the type is kept.
                failure = type(exc).__name__
            if failure is not None:
                logger.warning(
                    "auth_stack_health_probe_failed",
                    component=component,
                    error_type=failure,
                )
                return self._gm.custom_error_response(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    AUTH_STACK_UNAVAILABLE_MESSAGE,
                )
        return self._gm.success_response(AUTH_STACK_OK_MARKER)


class AuthenticatedHealthView(APIView):
    """Langfuse-compatible ``GET /api/public/health`` with authentication.

    Returns the same JSON shape as Langfuse::

        {"status": "OK", "version": "1.0.0"}

    When called with valid credentials (Basic Auth or API key headers)
    it returns 200.  Invalid / missing credentials return 401 via DRF's
    authentication layer.
    """

    authentication_classes = [LangfuseBasicAuthentication, APIKeyAuthentication]
    permission_classes = [IsAuthenticated]

    @validated_request(
        responses={
            200: LangfuseHealthResponseSerializer,
            401: ApiDetailErrorResponseSerializer,
            403: ApiDetailErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        }
    )
    def get(self, request, *args, **kwargs):
        return Response(
            {"status": "OK", "version": "1.0.0"},
        )


class LangfuseCompatTracesView(APIView):
    """Langfuse-compatible ``GET /api/public/traces``.

    Vapi validates Langfuse credentials by calling this endpoint with
    ``?limit=1``.      Returns an empty list with standard pagination
    metadata so the credential check passes.
    """

    authentication_classes = [LangfuseBasicAuthentication, APIKeyAuthentication]
    permission_classes = [IsAuthenticated]

    @validated_request(
        responses={
            200: LangfuseTracesResponseSerializer,
            401: ApiDetailErrorResponseSerializer,
            403: ApiDetailErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        }
    )
    def get(self, request, *args, **kwargs):
        try:
            limit = min(int(request.query_params.get("limit", 50)), 1000)
        except (ValueError, TypeError):
            limit = 50
        return Response(
            {
                "data": [],
                "meta": {
                    "page": 1,
                    "limit": limit,
                    "total_items": 0,
                    "total_pages": 0,
                },
            },
        )
