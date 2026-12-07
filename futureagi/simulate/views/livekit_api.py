"""LiveKit agent worker internal API and webhook handler.

Two authentication modes:
1. **Internal API** (agent worker → backend): Shared secret via
   ``Authorization: Bearer <INTERNAL_API_SECRET>``.
2. **Webhook** (LiveKit server → backend): JWT-signed by LiveKit using
   API key/secret, verified via ``livekit.api.WebhookReceiver``.
"""

from __future__ import annotations

import inspect
import ipaddress
import json
import re
import secrets
import socket
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import structlog
from django.conf import settings
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from agentcc.services.url_safety import BLOCKED_PORTS, private_provider_urls_allowed
from simulate.models import AgentDefinition, AgentVersion
from simulate.repositories import (
    CallExecutionRepository,
    CallTranscriptRepository,
    PhoneNumberRepository,
)
from simulate.services.agent_definition import (
    CredentialsNeedReentry,
    is_masked,
    refuse_moved_secrets,
)
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiTextErrorResponseSerializer
from tfc.utils.general_methods import GeneralMethods
from tfc.utils.ssrf_guard import (
    METADATA_HOSTNAMES,
    HostNotResolved,
    IPClass,
    SsrfBlocked,
    classify_ip,
    run_before_deadline,
    safe_fetch,
)
from tracer.models.observability_provider import ProviderChoices

logger = structlog.get_logger(__name__)

LIVEKIT_WEBHOOK_REQUEST = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    description="LiveKit webhook payload verified against the Authorization JWT.",
)


class LiveKitErrorResponseSerializer(ApiTextErrorResponseSerializer):
    pass


_gm = GeneralMethods()


class LiveKitOkResponseSerializer(serializers.Serializer):
    ok = serializers.BooleanField()


class LiveKitTranscriptRowSerializer(serializers.Serializer):
    role = serializers.CharField(required=False)
    content = serializers.CharField(required=False)
    start_time_ms = serializers.IntegerField(required=False)
    end_time_ms = serializers.IntegerField(required=False, default=0)


class LiveKitTranscriptsRequestSerializer(LiveKitTranscriptRowSerializer):
    transcripts = LiveKitTranscriptRowSerializer(many=True, required=False)


class LiveKitTranscriptCreatedResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField(required=False)
    created = serializers.IntegerField(required=False)


class LiveKitCallConfigResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    call_metadata = serializers.DictField(child=serializers.JSONField())
    provider_call_data = serializers.DictField(child=serializers.JSONField())
    status = serializers.CharField()
    ended_reason = serializers.CharField(allow_blank=True)
    duration_seconds = serializers.IntegerField(allow_null=True)


class LiveKitPhoneResolutionResponseSerializer(serializers.Serializer):
    call_id = serializers.UUIDField()
    call_metadata = serializers.DictField(child=serializers.JSONField())
    provider_call_data = serializers.DictField(child=serializers.JSONField())
    status = serializers.CharField()


class LiveKitCallExecutionUpdateRequestSerializer(serializers.Serializer):
    provider_call_data = serializers.DictField(
        child=serializers.JSONField(), required=False
    )
    started_at = serializers.DateTimeField(required=False)
    completed_at = serializers.DateTimeField(required=False)
    ended_at = serializers.DateTimeField(required=False)
    duration_seconds = serializers.IntegerField(required=False, min_value=0)
    ended_reason = serializers.CharField(required=False, allow_blank=True)
    service_provider_call_id = serializers.CharField(required=False, allow_blank=True)


class LiveKitTemporalSignalRequestSerializer(serializers.Serializer):
    workflow_id = serializers.CharField(required=False, allow_blank=True)
    call_id = serializers.UUIDField(required=False)
    status = serializers.CharField(required=False, default="completed")
    duration_seconds = serializers.IntegerField(required=False, min_value=0, default=0)
    end_reason = serializers.CharField(
        required=False,
        allow_blank=True,
        default="agent_session_closed",
    )


class LiveKitListenerTokenResultSerializer(serializers.Serializer):
    token = serializers.CharField()
    url = serializers.CharField()
    room_name = serializers.CharField()


class LiveKitListenerTokenResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = LiveKitListenerTokenResultSerializer()


class ValidateLiveKitCredentialsRequestSerializer(serializers.Serializer):
    livekit_url = serializers.CharField()
    api_key = serializers.CharField()
    api_secret = serializers.CharField()
    agent_name = serializers.CharField(required=False, allow_blank=True)
    agent_definition_id = serializers.UUIDField(required=False)


class ValidateLiveKitCredentialsResultSerializer(serializers.Serializer):
    valid = serializers.BooleanField()
    error = serializers.CharField(required=False, allow_blank=True)


class ValidateLiveKitCredentialsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ValidateLiveKitCredentialsResultSerializer()


# ---------------------------------------------------------------------------
# Async-aware DRF APIView base
# ---------------------------------------------------------------------------


class AsyncAPIView(APIView):
    """APIView subclass that correctly awaits async handler methods.

    DRF's ``APIView.dispatch()`` does not await async handlers, causing
    them to return coroutine objects instead of Response instances.
    This override detects async handlers and awaits them.
    """

    async def dispatch(self, request, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        request = self.initialize_request(request, *args, **kwargs)
        self.request = request
        self.headers = self.default_response_headers

        try:
            self.initial(request, *args, **kwargs)

            if request.method.lower() in self.http_method_names:
                handler = getattr(
                    self, request.method.lower(), self.http_method_not_allowed
                )
            else:
                handler = self.http_method_not_allowed

            response = handler(request, *args, **kwargs)
            if inspect.isawaitable(response):
                response = await response

        except Exception as exc:
            response = self.handle_exception(exc)

        self.response = self.finalize_response(request, response, *args, **kwargs)
        return self.response


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


class InternalAPIView(AsyncAPIView):
    """Base view that authenticates via shared secret.

    Skips DRF's default authentication/permission classes — the agent
    worker is a service, not a user.
    """

    authentication_classes = []
    permission_classes = []

    def get_authenticate_header(self, request: Request) -> str:
        return "Bearer"

    def initial(self, request: Request, *args, **kwargs) -> None:
        super().initial(request, *args, **kwargs)
        auth_header = request.META.get("HTTP_AUTHORIZATION", "")
        if not auth_header.startswith("Bearer "):
            raise _forbidden("Missing Bearer token")

        secret = settings.INTERNAL_API_SECRET
        if not secret:
            raise _forbidden("INTERNAL_API_SECRET not configured")

        # Compare as UTF-8 bytes: compare_digest refuses non-ASCII str input.
        token = auth_header[7:]
        if not secrets.compare_digest(token.encode("utf-8"), secret.encode("utf-8")):
            raise _forbidden("Invalid token")


def _forbidden(detail: str):
    from rest_framework.exceptions import AuthenticationFailed

    return AuthenticationFailed(detail)


# ---------------------------------------------------------------------------
# GET /simulate/api/livekit/call-config/<call_id>/
# ---------------------------------------------------------------------------


class CallConfigView(InternalAPIView):
    """Return call config for a given call execution."""

    @swagger_auto_schema(
        responses={
            200: LiveKitCallConfigResponseSerializer,
            404: LiveKitErrorResponseSerializer,
        },
    )
    async def get(self, request: Request, call_id: str) -> Response:
        config = await CallExecutionRepository.get_call_config(call_id)
        if config is None:
            return _gm.not_found("CallExecution not found")
        return Response(config)


# ---------------------------------------------------------------------------
# POST /simulate/api/livekit/transcripts/<call_id>/
# ---------------------------------------------------------------------------


class TranscriptsView(InternalAPIView):
    """Create transcript row(s) for a call execution."""

    @validated_request(
        request_serializer=LiveKitTranscriptsRequestSerializer,
        responses={
            201: LiveKitTranscriptCreatedResponseSerializer,
            400: LiveKitErrorResponseSerializer,
            404: LiveKitErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    async def post(self, request: Request, call_id: str) -> Response:
        data = request.validated_data

        # Bulk mode: {"transcripts": [{role, content, start_time_ms}, ...]}
        if "transcripts" in data:
            transcripts = data["transcripts"]
            if not isinstance(transcripts, list) or not transcripts:
                return _gm.bad_request("transcripts must be a non-empty list")
            try:
                count = await CallTranscriptRepository.bulk_create(call_id, transcripts)
            except Exception:
                logger.exception("livekit_api_bulk_transcript_failed", call_id=call_id)
                return _gm.not_found("CallExecution not found")
            return Response({"created": count}, status=status.HTTP_201_CREATED)

        # Single mode: {role, content, start_time_ms}
        for field in ("role", "content", "start_time_ms"):
            if field not in data:
                return _gm.bad_request(f"Missing required field: {field}")
        try:
            result = await CallTranscriptRepository.create(
                call_id=call_id,
                role=data["role"],
                content=data["content"],
                start_time_ms=data["start_time_ms"],
                end_time_ms=data.get("end_time_ms", 0),
            )
        except Exception:
            logger.exception("livekit_api_transcript_failed", call_id=call_id)
            return _gm.not_found("CallExecution not found")
        return Response(result, status=status.HTTP_201_CREATED)


# ---------------------------------------------------------------------------
# GET /simulate/api/livekit/phone-resolution/<phone_number>/
# ---------------------------------------------------------------------------


class PhoneResolutionView(InternalAPIView):
    """Resolve a phone number to its linked call config."""

    @swagger_auto_schema(
        responses={
            200: LiveKitPhoneResolutionResponseSerializer,
            404: LiveKitErrorResponseSerializer,
        },
    )
    async def get(self, request: Request, phone_number: str) -> Response:
        config = await PhoneNumberRepository.resolve_to_call_config(phone_number)
        if config is None:
            return _gm.not_found("No IN_USE phone number found")
        return Response(config)


# ---------------------------------------------------------------------------
# PATCH /simulate/api/livekit/call-execution/<call_id>/
# ---------------------------------------------------------------------------


class CallExecutionUpdateView(InternalAPIView):
    """Update lifecycle fields on a call execution."""

    @validated_request(
        request_serializer=LiveKitCallExecutionUpdateRequestSerializer,
        responses={
            200: LiveKitOkResponseSerializer,
            400: LiveKitErrorResponseSerializer,
            404: LiveKitErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    async def patch(self, request: Request, call_id: str) -> Response:
        data = request.validated_data
        allowed_fields = {
            "provider_call_data",
            "started_at",
            "completed_at",
            "ended_at",
            "duration_seconds",
            "ended_reason",
            "service_provider_call_id",
        }
        kwargs = {k: v for k, v in data.items() if k in allowed_fields}
        if not kwargs:
            return _gm.bad_request("No valid fields provided")

        updated = await CallExecutionRepository.update_lifecycle(call_id, **kwargs)
        if not updated:
            return _gm.not_found("CallExecution not found")
        return Response({"ok": True})


# ---------------------------------------------------------------------------
# POST /simulate/api/livekit/temporal-signal/
# ---------------------------------------------------------------------------

_WORKFLOW_NOT_FOUND = "workflow_not_found"
_TEMPORAL_RETRY_AFTER_SECONDS = 5


def _temporal_unavailable(call_id, workflow_id) -> Response:
    """503 with Retry-After: the workflow service could not be reached or refused
    the request. Call only from an ``except`` block; the exception text stays in
    the server log."""
    logger.exception(
        "livekit_api_temporal_signal_failed",
        call_id=call_id,
        workflow_id=workflow_id,
    )
    response: Response = _gm.custom_error_response(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "The workflow service is temporarily unavailable; retry shortly",
    )
    response["Retry-After"] = str(_TEMPORAL_RETRY_AFTER_SECONDS)
    return response


class TemporalSignalView(InternalAPIView):
    """Send a call_ended signal to a Temporal workflow."""

    @validated_request(
        request_serializer=LiveKitTemporalSignalRequestSerializer,
        responses={
            200: LiveKitOkResponseSerializer,
            400: LiveKitErrorResponseSerializer,
            502: LiveKitErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    async def post(self, request: Request) -> Response:
        data = request.validated_data
        workflow_id = data.get("workflow_id", "")
        call_id = data.get("call_id", "")
        signal_status = data.get("status", "completed")
        duration_seconds = data.get("duration_seconds", 0)
        end_reason = data.get("end_reason", "agent_session_closed")

        if not workflow_id:
            # Construct from call_id as fallback
            from simulate.temporal.constants import (
                CALL_EXECUTION_WORKFLOW_ID_PREFIX,
            )

            if not call_id:
                return _gm.bad_request("workflow_id or call_id required")
            workflow_id = f"{CALL_EXECUTION_WORKFLOW_ID_PREFIX}-{call_id}"
            logger.warning(
                "livekit_api_signal_fallback_workflow_id",
                call_id=call_id,
                workflow_id=workflow_id,
            )

        from temporalio.service import RPCError, RPCStatusCode

        try:
            from tfc.temporal import get_client

            try:
                client = await get_client()
            except (NotImplementedError, RecursionError):
                # Programming faults, answered below as a 502.
                raise
            except RuntimeError:
                # Client.connect raises RuntimeError when it cannot connect. A
                # RuntimeError after the connect is a fault, answered as a 502.
                return _temporal_unavailable(call_id, workflow_id)
            handle = client.get_workflow_handle(workflow_id=workflow_id)
            await handle.signal(
                "call_ended",
                args=[signal_status, duration_seconds, end_reason],
            )
        except RPCError as e:
            if e.status == RPCStatusCode.NOT_FOUND:
                # The call's workflow has already finished or never existed.
                logger.warning(
                    "livekit_api_temporal_signal_workflow_not_found",
                    call_id=call_id,
                    workflow_id=workflow_id,
                )
                not_found: Response = _gm.custom_error_response(
                    status.HTTP_404_NOT_FOUND,
                    _WORKFLOW_NOT_FOUND,
                    code=_WORKFLOW_NOT_FOUND,
                )
                return not_found
            return _temporal_unavailable(call_id, workflow_id)
        except OSError:
            # Sockets and timeouts raise OSError.
            return _temporal_unavailable(call_id, workflow_id)
        except Exception:
            logger.exception(
                "livekit_api_temporal_signal_failed",
                call_id=call_id,
                workflow_id=workflow_id,
            )
            return _gm.custom_error_response(
                status.HTTP_502_BAD_GATEWAY, "The call_ended signal could not be sent"
            )
        logger.info(
            "livekit_api_temporal_signal_sent",
            call_id=call_id,
            workflow_id=workflow_id,
        )
        return Response({"ok": True})


# ---------------------------------------------------------------------------
# POST /simulate/api/livekit/webhook/
# ---------------------------------------------------------------------------

# Room name pattern: "call_{uuid}"
_ROOM_NAME_RE = re.compile(r"^call_([0-9a-f-]{36})$")


class LiveCallListenerTokenView(APIView):
    """Generate a read-only LiveKit token for live call monitoring.

    GET /simulate/api/livekit/listener-token/<call_id>/

    Returns a JWT that allows the user to join the call's LiveKit room
    as a listener (can subscribe to audio, cannot publish). Used by the
    frontend to let users hear an ongoing call in real-time.
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @swagger_auto_schema(
        responses={
            200: LiveKitListenerTokenResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        },
    )
    def get(self, request: Request, call_id: str) -> Response:
        from tfc.ee_gates import voice_sim_gate_response

        denial = voice_sim_gate_response(request.user.organization)
        if denial is not None:
            return denial

        from tfc.utils.lazy_extras import load_extra

        _lk_api = load_extra("livekit.api", "voice")
        AccessToken, VideoGrants = _lk_api.AccessToken, _lk_api.VideoGrants

        from simulate.models.test_execution import CallExecution

        try:
            call = CallExecution.objects.select_related(
                "test_execution__run_test__agent_definition"
            ).get(id=call_id)
        except CallExecution.DoesNotExist:
            return self.gm.not_found("Call not found")

        # Verify the requesting user belongs to the same organization
        user_organization = (
            getattr(request, "organization", None) or request.user.organization
        )
        call_organization = call.test_execution.run_test.agent_definition.organization
        if not user_organization or user_organization != call_organization:
            return self.gm.not_found("Not found")

        # Check call is ongoing
        if call.status != CallExecution.CallStatus.ONGOING:
            return self.gm.bad_request(f"Call is not ongoing (status: {call.status})")

        # Get room name from provider data
        provider_data = call.provider_call_data or {}
        lk_data = provider_data.get(ProviderChoices.LIVEKIT, {})
        room_name = lk_data.get("room_name") or f"call_{call_id}"

        # Generate listener token (subscribe only, no publish)
        try:
            token = AccessToken(
                settings.LIVEKIT_API_KEY,
                settings.LIVEKIT_API_SECRET,
            )
            token.with_identity(f"listener-{request.user.id}")
            token.with_name(f"{request.user.email} (listener)")
            token.with_grants(
                VideoGrants(
                    room_join=True,
                    room=room_name,
                    can_subscribe=True,
                    can_publish=False,
                    can_publish_data=False,
                )
            )

            return self.gm.success_response(
                {
                    "token": token.to_jwt(),
                    "url": settings.LIVEKIT_URL,
                    "room_name": room_name,
                }
            )
        except Exception:
            logger.exception("listener_token_generation_failed", call_id=call_id)
            return self.gm.internal_server_error_response(
                "Failed to generate listener token. Please try again."
            )


# ---------------------------------------------------------------------------
# LiveKit credential check: the URL rules and the server calls
# ---------------------------------------------------------------------------

_LIVEKIT_DNS_SECONDS = 5
_LIVEKIT_CALL_SECONDS = 8
_LIVEKIT_CHECK_BUDGET_SECONDS = 20
_LIVEKIT_CLEANUP_SECONDS = 8
_LIVEKIT_TOKEN_TTL = timedelta(seconds=60)
_LIVEKIT_MAX_RESPONSE_BYTES = 1024 * 1024
_LIVEKIT_ROOM_EMPTY_TIMEOUT = 5
# A dispatch answered with one of these means no worker by that name can take it.
_LIVEKIT_NO_AGENT_STATUSES = frozenset({404, 503})
_LIVEKIT_REJECTED_STATUSES = frozenset({401, 403})
# LiveKit URL scheme -> the scheme its HTTP API is called with.
_LIVEKIT_HTTP_SCHEMES = {"wss": "https", "https": "https", "ws": "http", "http": "http"}
_LIVEKIT_PLAIN_SCHEMES = frozenset({"ws", "http"})

LIVEKIT_URL_FORMAT_ERROR = (
    "LiveKit URL must be a wss:// or https:// address with a host."
)
LIVEKIT_URL_USERINFO_ERROR = "LiveKit URL must not contain a user name or password."
LIVEKIT_URL_PORT_ERROR = "LiveKit URL has an invalid port."
LIVEKIT_URL_PORT_REFUSED_ERROR = "LiveKit URL uses a port that is not allowed."
LIVEKIT_URL_SECURE_ERROR = (
    "LiveKit URL must use wss:// (or https://). Re-save the LiveKit URL as "
    "wss://<your LiveKit host>."
)
LIVEKIT_URL_PUBLIC_ERROR = "LiveKit URL must be a public wss:// or https:// address."
LIVEKIT_URL_ADDRESS_ERROR = (
    "LiveKit URL must not point to a loopback, link-local or cloud metadata address."
)
LIVEKIT_URL_NOT_FOUND_ERROR = "LiveKit URL host could not be found."
LIVEKIT_LOOKUP_TIMEOUT_ERROR = (
    "The LiveKit URL host could not be looked up in time; try again."
)
LIVEKIT_TIMEOUT_ERROR = "The LiveKit server did not answer in time; try again."
LIVEKIT_UNREACHABLE_ERROR = (
    "Couldn't reach the LiveKit server; check the URL and try again."
)


class _LiveKitUrlRefused(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class _LiveKitCheckFailed(Exception):
    """The server answered, and the answer means the check did not pass."""

    def __init__(self, message: str, reason: str, status: int | None = None):
        super().__init__(message)
        self.message = message
        self.reason = reason
        self.status = status


class _LiveKitStatus(Exception):
    """A twirp call answered with an error status."""

    def __init__(self, status: int):
        super().__init__(f"HTTP {status}")
        self.status = status


@dataclass(frozen=True)
class _LiveKitTarget:
    # The HTTP API base, scheme://host[:port] and nothing else. Over ws:// and
    # http:// the host is the checked IP address and the port is explicit.
    base: str
    # The same address with the scheme the user wrote, for messages.
    display: str
    scheme: str
    host: str
    port: int | None
    # The Host header (the URL's host[:port]) when ``base`` names the checked
    # IP address instead of the host; None when ``base`` names the host.
    host_header: str | None = None


def _lookup(host: str) -> list[Any]:
    return socket.getaddrinfo(host, None, socket.AF_UNSPEC, socket.SOCK_STREAM)


def _resolved_addresses(host: str, deadline: float) -> set[str]:
    """Every address ``host`` resolves to, the lookup bounded by ``deadline``
    (a time.monotonic value; TimeoutError past it)."""
    try:
        infos = run_before_deadline(_lookup, (host,), deadline)
    except socket.gaierror:
        raise HostNotResolved("LiveKit URL host has no address.") from None
    except UnicodeError:
        raise _LiveKitUrlRefused(LIVEKIT_URL_FORMAT_ERROR) from None
    addresses = {str(info[4][0]) for info in infos}
    if not addresses:
        raise HostNotResolved("LiveKit URL host has no address.")
    return addresses


def _ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _livekit_target(
    url: str, *, allow_private: bool, deadline: float
) -> _LiveKitTarget:
    """The LiveKit server ``url`` names, if the check may call it.

    wss:// and https:// URLs to public hosts are accepted. Where private
    provider URLs are allowed (a self-hosted deployment's opt-in), private
    hosts are accepted too, over ws:// and http:// as well. Loopback,
    link-local and cloud metadata addresses are refused in every mode.
    Raises _LiveKitUrlRefused, HostNotResolved or TimeoutError.
    """
    if any(ord(char) < 32 or ord(char) == 127 for char in url) or "\\" in url:
        raise _LiveKitUrlRefused(LIVEKIT_URL_FORMAT_ERROR)
    try:
        parts = urlsplit(url)
    except ValueError:
        raise _LiveKitUrlRefused(LIVEKIT_URL_FORMAT_ERROR) from None
    try:
        port = parts.port
    except ValueError:
        raise _LiveKitUrlRefused(LIVEKIT_URL_PORT_ERROR) from None
    scheme = parts.scheme.lower()
    http_scheme = _LIVEKIT_HTTP_SCHEMES.get(scheme)
    host = parts.hostname or ""
    if http_scheme is None or not host:
        raise _LiveKitUrlRefused(LIVEKIT_URL_FORMAT_ERROR)
    if parts.username is not None or parts.password is not None:
        raise _LiveKitUrlRefused(LIVEKIT_URL_USERINFO_ERROR)
    if port == 0:
        raise _LiveKitUrlRefused(LIVEKIT_URL_PORT_ERROR)
    if port is not None and port in BLOCKED_PORTS:
        raise _LiveKitUrlRefused(LIVEKIT_URL_PORT_REFUSED_ERROR)
    if host.rstrip(".") in METADATA_HOSTNAMES:
        raise _LiveKitUrlRefused(LIVEKIT_URL_ADDRESS_ERROR)

    plain = scheme in _LIVEKIT_PLAIN_SCHEMES
    literal = _ip_literal(host)
    if literal is not None:
        addresses = {str(literal)}
    elif plain and not allow_private:
        raise _LiveKitUrlRefused(LIVEKIT_URL_SECURE_ERROR)
    else:
        addresses = _resolved_addresses(host, deadline)
    classes = {classify_ip(address) for address in addresses}

    if IPClass.NEVER in classes:
        raise _LiveKitUrlRefused(LIVEKIT_URL_ADDRESS_ERROR)
    if IPClass.PRIVATE in classes and not allow_private:
        raise _LiveKitUrlRefused(LIVEKIT_URL_PUBLIC_ERROR)
    # ws:// and http:// are for private hosts on a deployment that allows them.
    if plain and (not allow_private or classes != {IPClass.PRIVATE}):
        raise _LiveKitUrlRefused(LIVEKIT_URL_SECURE_ERROR)

    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority = f"{authority}:{port}"
    display = f"{scheme}://{authority}"
    if plain:
        # No TLS binds a plain request to the host name, so it goes to one of
        # the addresses checked here, never to a second lookup, and names the
        # host in its Host header.
        checked = min(addresses)
        checked_host = f"[{checked}]" if ":" in checked else checked
        return _LiveKitTarget(
            base=f"{http_scheme}://{checked_host}:{port or 80}",
            display=display,
            scheme=http_scheme,
            host=host,
            port=port,
            host_header=authority,
        )
    return _LiveKitTarget(
        base=f"{http_scheme}://{authority}",
        display=display,
        scheme=http_scheme,
        host=host,
        port=port,
    )


def _address_refusal(allow_private: bool) -> str:
    return LIVEKIT_URL_ADDRESS_ERROR if allow_private else LIVEKIT_URL_PUBLIC_ERROR


def _log_check_failure(target: _LiveKitTarget, reason: str, **fields: Any) -> None:
    # Scheme, host and port only: a URL's path and query can carry secrets.
    logger.warning(
        "livekit_validate_credentials_failed",
        reason=reason,
        scheme=target.scheme,
        host=target.host,
        port=target.port,
        **fields,
    )


def _livekit_twirp(
    target: _LiveKitTarget,
    headers: dict[str, str],
    service: str,
    method: str,
    body: dict[str, Any],
    *,
    deadline: float,
    allow_private: bool,
) -> bytes:
    """POST one twirp call (JSON) to the checked address, never redirected,
    and return the body of its 2xx answer.

    Raises _LiveKitCheckFailed for a redirect and _LiveKitStatus for any other
    status outside 2xx."""
    if target.host_header is not None:
        # safe_fetch sends the caller's Host header in place of its own.
        headers = {**headers, "Host": target.host_header}
    response = safe_fetch(
        f"{target.base}/twirp/livekit.{service}/{method}",
        method="POST",
        timeout=_LIVEKIT_CALL_SECONDS,
        deadline=deadline,
        headers=headers,
        body=json.dumps(body).encode(),
        follow_redirects=False,
        allow_private=allow_private,
        max_bytes=_LIVEKIT_MAX_RESPONSE_BYTES,
    )
    status_code = response.status_code
    if 200 <= status_code < 300:
        content: bytes = response.content
        return content
    if 300 <= status_code < 400:
        raise _LiveKitCheckFailed(
            f"The LiveKit server answered with a redirect (HTTP {status_code}); "
            "use the LiveKit server's own wss:// address.",
            "redirect",
            status_code,
        )
    raise _LiveKitStatus(status_code)


def _names_room(content: bytes, room: str) -> bool:
    """Whether ``content`` is a JSON object whose "name" is ``room``."""
    try:
        answer = json.loads(content)
    except (ValueError, RecursionError):
        return False
    return isinstance(answer, dict) and answer.get("name") == room


def _check_livekit_server(
    lk_api: Any,
    target: _LiveKitTarget,
    *,
    api_key: str,
    api_secret: str,
    agent_name: str,
    allow_private: bool,
) -> None:
    """Create a temporary room with the credentials, dispatch ``agent_name`` to
    it when given, and delete the room.

    Raises _LiveKitCheckFailed when the server's answer fails the check; the
    errors of safe_fetch (SsrfBlocked, HostNotResolved, ValueError) and
    TimeoutError when it cannot be called."""
    room = f"_validate_creds_{uuid.uuid4().hex[:8]}"
    token = (
        lk_api.AccessToken(api_key, api_secret)
        .with_ttl(_LIVEKIT_TOKEN_TTL)
        .with_grants(lk_api.VideoGrants(room_create=True, room_admin=True, room=room))
        .to_jwt()
    )
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    deadline = time.monotonic() + _LIVEKIT_CHECK_BUDGET_SECONDS

    def call(service: str, method: str, body: dict[str, Any], until: float) -> bytes:
        return _livekit_twirp(
            target,
            headers,
            service,
            method,
            body,
            deadline=until,
            allow_private=allow_private,
        )

    try:
        try:
            created = call(
                "RoomService",
                "CreateRoom",
                {"name": room, "empty_timeout": _LIVEKIT_ROOM_EMPTY_TIMEOUT},
                deadline,
            )
        except _LiveKitStatus as error:
            if error.status in _LIVEKIT_REJECTED_STATUSES:
                raise _LiveKitCheckFailed(
                    f"LiveKit rejected the API key and secret (HTTP {error.status}).",
                    "credentials_rejected",
                    error.status,
                ) from None
            raise _LiveKitCheckFailed(
                f"LiveKit returned HTTP {error.status} while creating a test room.",
                "create_room_failed",
                error.status,
            ) from None
        # A LiveKit server answers CreateRoom with the room it created.
        if not _names_room(created, room):
            raise _LiveKitCheckFailed(
                f"The server at {target.display} did not answer as a LiveKit server.",
                "not_livekit",
            )
        # With an agent name, check that it can be dispatched.
        if agent_name:
            try:
                call(
                    "AgentDispatchService",
                    "CreateDispatch",
                    {"agent_name": agent_name, "room": room},
                    deadline,
                )
            except _LiveKitStatus as error:
                if error.status in _LIVEKIT_NO_AGENT_STATUSES:
                    raise _LiveKitCheckFailed(
                        f"agent_not_found:No agent worker with name '{agent_name}' "
                        f"is registered on {target.display}",
                        "agent_not_found",
                        error.status,
                    ) from None
                # Another error answer: the agent may still be valid, only
                # not available right now.
    finally:
        # Always delete the room, ending any dispatched agent session. It has
        # its own deadline so a slow create still gets its cleanup.
        try:
            call(
                "RoomService",
                "DeleteRoom",
                {"room": room},
                time.monotonic() + _LIVEKIT_CLEANUP_SECONDS,
            )
        except (_LiveKitStatus, _LiveKitCheckFailed, ValueError, OSError):
            # The room may not exist when the create failed.
            pass


class ValidateLiveKitCredentialsView(APIView):
    """Validate customer-provided LiveKit credentials.

    POST /simulate/api/livekit/validate-credentials/

    Creates a temporary room on the customer's LiveKit server using their
    credentials and immediately deletes it. Returns whether the credentials
    are valid.
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @validated_request(
        request_serializer=ValidateLiveKitCredentialsRequestSerializer,
        responses={
            200: ValidateLiveKitCredentialsResponseSerializer,
            400: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request: Request) -> Response:
        from tfc.ee_gates import voice_sim_gate_response

        denial = voice_sim_gate_response(request.user.organization)
        if denial is not None:
            return denial

        from tfc.utils.lazy_extras import load_extra

        _lk_api = load_extra("livekit.api", "voice")

        data = request.validated_data
        livekit_url = (data.get("livekit_url") or "").strip()
        api_key = (data.get("api_key") or "").strip()
        api_secret = (data.get("api_secret") or "").strip()
        agent_name = (data.get("agent_name") or "").strip()
        agent_definition_id_value = data.get("agent_definition_id")
        agent_definition_id = (
            str(agent_definition_id_value) if agent_definition_id_value else ""
        )

        # When validating an existing agent from the edit form, the api_key
        # and api_secret fields contain MASKED display values (the api_key
        # mask is "abcd...wxyz" / 11 chars from mask_key(); the secret mask
        # is "********"). Sending those verbatim to LiveKit Cloud yields a
        # 401 because they aren't real credentials. Rehydrate any masked
        # field from the stored ProviderCredentials before validating. Stored
        # credentials are only ever sent to the stored server, never to a url
        # from the request.
        if agent_definition_id and (is_masked(api_key) or is_masked(api_secret)):
            agent = AgentDefinition.objects.filter(
                id=agent_definition_id,
                organization=getattr(request, "organization", None)
                or getattr(request.user, "organization", None),
                deleted=False,
            ).first()
            version = (agent.active_version or agent.latest_version) if agent else None
            try:
                creds = version.credentials if version else None
            except AgentVersion.credentials.RelatedObjectDoesNotExist:
                creds = None
            if creds is not None:
                stored_url = (creds.server_url or "").strip()
                try:
                    refuse_moved_secrets(
                        stored_url=stored_url,
                        new_url=livekit_url,
                        api_key=api_key,
                        api_secret=api_secret,
                    )
                except CredentialsNeedReentry as error:
                    refused: Response = self.gm.bad_request(error.message)
                    return refused
                if is_masked(api_key):
                    api_key = creds.get_api_key()
                if is_masked(api_secret):
                    api_secret = creds.get_api_secret()
                livekit_url = stored_url

        if not all([livekit_url, api_key, api_secret]):
            return self.gm.bad_request("All credential fields are required.")

        # The request URL and the stored one pass the same rules, and each
        # request goes to an address checked under those rules, never redirected.
        allow_private = private_provider_urls_allowed()
        try:
            target = _livekit_target(
                livekit_url,
                allow_private=allow_private,
                deadline=time.monotonic() + _LIVEKIT_DNS_SECONDS,
            )
        except _LiveKitUrlRefused as refusal:
            logger.warning(
                "livekit_validate_credentials_url_refused", reason=refusal.message
            )
            return self._refuse(refusal.message)
        except HostNotResolved:
            logger.warning(
                "livekit_validate_credentials_url_refused", reason="host_not_found"
            )
            return self._refuse(LIVEKIT_URL_NOT_FOUND_ERROR)
        except TimeoutError:
            logger.warning(
                "livekit_validate_credentials_url_refused", reason="lookup_timeout"
            )
            return self._invalid(LIVEKIT_LOOKUP_TIMEOUT_ERROR)

        try:
            _check_livekit_server(
                _lk_api,
                target,
                api_key=api_key,
                api_secret=api_secret,
                agent_name=agent_name,
                allow_private=allow_private,
            )
        except HostNotResolved:
            _log_check_failure(target, "host_not_found")
            return self._refuse(LIVEKIT_URL_NOT_FOUND_ERROR)
        except SsrfBlocked:
            _log_check_failure(target, "address_refused")
            return self._refuse(_address_refusal(allow_private))
        except _LiveKitCheckFailed as failure:
            _log_check_failure(target, failure.reason, status=failure.status)
            return self._invalid(failure.message)
        except TimeoutError:
            _log_check_failure(target, "timeout")
            return self._invalid(LIVEKIT_TIMEOUT_ERROR)
        except (ValueError, OSError) as error:
            # safe_fetch reports a connection that failed as a ValueError.
            _log_check_failure(target, "unreachable", error_type=type(error).__name__)
            return self._invalid(LIVEKIT_UNREACHABLE_ERROR)

        return self.gm.success_response({"valid": True})

    def _refuse(self, message: str) -> Response:
        response: Response = self.gm.bad_request(message)
        return response

    def _invalid(self, message: str) -> Response:
        response: Response = self.gm.success_response(
            {"valid": False, "error": message}
        )
        return response


class LiveKitWebhookView(AsyncAPIView):
    """Receive and process LiveKit server webhooks.

    Handles lifecycle events (room start/finish, participant join/leave,
    egress completion). This is the **reliable** path for updating call
    lifecycle and signaling Temporal — it fires even if the agent worker
    crashes mid-call.

    Auth: JWT-signed by LiveKit server, verified with API key/secret.
    """

    authentication_classes = []
    permission_classes = []

    @swagger_auto_schema(
        request_body=LIVEKIT_WEBHOOK_REQUEST,
        responses={
            200: LiveKitOkResponseSerializer,
            401: LiveKitErrorResponseSerializer,
        },
        runtime_request_validation=True,
    )
    async def post(self, request: Request) -> Response:
        # Verify webhook signature
        auth_header = request.META.get("HTTP_AUTHORIZATION", "")
        logger.info(
            "livekit_webhook_debug",
            auth_header=auth_header[:80] if auth_header else "",
            body_len=len(request.body) if hasattr(request, "_request") else -1,
        )
        # LiveKit server sends Authorization: <jwt> (no "Bearer " prefix)
        if auth_header.startswith("Bearer "):
            token = auth_header[7:]
        elif auth_header:
            token = auth_header
        else:
            return _gm.custom_error_response(
                status.HTTP_401_UNAUTHORIZED,
                "Missing Authorization header",
                code="not_authenticated",
            )

        # Import OUTSIDE the try below: the except reports a 401 signature
        # failure, and a missing `voice` extra must not masquerade as an
        # auth problem. Return the same clean 402 used by other voice entry
        # points before touching the optional SDK.
        from tfc.ee_gates import voice_sim_oss_gate_response

        denial = voice_sim_oss_gate_response()
        if denial is not None:
            return denial

        from tfc.utils.lazy_extras import load_extra

        _lk_api = load_extra("livekit.api", "voice")
        TokenVerifier, WebhookReceiver = _lk_api.TokenVerifier, _lk_api.WebhookReceiver

        try:
            verifier = TokenVerifier(
                api_key=settings.LIVEKIT_API_KEY,
                api_secret=settings.LIVEKIT_API_SECRET,
            )
            receiver = WebhookReceiver(verifier)
            event = receiver.receive(
                body=request.body.decode("utf-8"),
                auth_token=token,
            )
        except Exception as exc:
            logger.exception(
                "livekit_webhook_verification_failed",
                error_type=type(exc).__name__,
                error_msg=str(exc),
            )
            return _gm.custom_error_response(
                status.HTTP_401_UNAUTHORIZED,
                f"Webhook verification failed: {type(exc).__name__}: {exc}",
                code="not_authenticated",
            )

        event_type = event.event
        room_name = event.room.name if event.room else ""

        logger.info(
            "livekit_webhook_received",
            event_type=event_type,
            room=room_name,
        )

        # Dispatch by event type
        if event_type == "room_started":
            await _handle_room_started(event)
        elif event_type == "room_finished":
            await _handle_room_finished(event)
        elif event_type == "participant_joined":
            _handle_participant_event(event, "joined")
        elif event_type == "participant_left":
            _handle_participant_event(event, "left")
        elif event_type == "egress_ended":
            await _handle_egress_ended(event)

        return Response({"ok": True})


def _extract_call_id(room_name: str) -> str | None:
    """Extract call_id UUID from room name ``call_{uuid}``."""
    match = _ROOM_NAME_RE.match(room_name)
    return match.group(1) if match else None


async def _handle_room_started(event) -> None:
    """Set started_at on the CallExecution if not already set."""
    room_name = event.room.name
    call_id = _extract_call_id(room_name)

    # Fallback for SIP rooms (outbound calls)
    if not call_id:
        call_id = await CallExecutionRepository.get_call_id_by_room_name(room_name)
    if not call_id:
        logger.debug("livekit_webhook_room_started_no_call_id", room=room_name)
        return

    started_at = datetime.fromtimestamp(event.room.creation_time, tz=UTC)
    updated = await CallExecutionRepository.update_lifecycle(
        call_id, started_at=started_at
    )
    if updated:
        logger.info(
            "livekit_webhook_room_started_ok",
            call_id=call_id,
            started_at=started_at.isoformat(),
        )


async def _handle_room_finished(event) -> None:
    """Update lifecycle fields and signal Temporal that the call ended.

    This is the reliable path — fires even if the agent worker crashed.
    Uses the agent worker's ``ended_reason`` if it was written before
    the crash, otherwise defaults to ``"call_completed"``.
    """
    room_name = event.room.name
    call_id = _extract_call_id(room_name)

    # Fallback for SIP rooms (outbound calls) where the room name is
    # auto-generated by the SIP bridge (e.g. ``sip__+1234_xyz``).
    if not call_id:
        call_id = await CallExecutionRepository.get_call_id_by_room_name(room_name)
    if not call_id:
        logger.debug("livekit_webhook_room_finished_no_call_id", room=room_name)
        return

    # Read current state to get ended_reason + workflow_id
    config = await CallExecutionRepository.get_call_config(call_id)
    if not config:
        logger.warning("livekit_webhook_room_finished_no_call", call_id=call_id)
        return

    provider_data = config.get("provider_call_data", {})
    lk_data = provider_data.get(ProviderChoices.LIVEKIT, {})
    workflow_id = lk_data.get("workflow_id", "")

    # Use agent worker's ended_reason if already written, otherwise default
    ended_reason = config.get("ended_reason", "") or "call_completed"

    # Compute timestamps and duration
    now = datetime.now(tz=UTC)
    started_at = None
    if event.room.creation_time:
        started_at = datetime.fromtimestamp(event.room.creation_time, tz=UTC)

    # Prefer the agent worker's session duration (written to DB before the
    # webhook fires) over room lifetime which includes setup overhead.
    agent_duration = config.get("duration_seconds")
    if agent_duration:
        duration_seconds = int(agent_duration)
    elif started_at:
        duration_seconds = int((now - started_at).total_seconds())
    else:
        duration_seconds = 0

    # Update lifecycle
    update_kwargs = {
        "completed_at": now,
        "ended_at": now,
        "duration_seconds": duration_seconds,
        "ended_reason": ended_reason,
    }
    if started_at:
        update_kwargs["started_at"] = started_at

    await CallExecutionRepository.update_lifecycle(call_id, **update_kwargs)

    logger.info(
        "livekit_webhook_room_finished_ok",
        call_id=call_id,
        duration_seconds=duration_seconds,
        ended_reason=ended_reason,
    )

    # Signal Temporal workflow
    await _signal_temporal(call_id, workflow_id, duration_seconds, ended_reason)


async def _handle_egress_ended(event) -> None:
    """Finalize webhook metadata without exposing raw egress output."""
    egress = event.egress_info
    if not egress:
        return
    event_room = event.room.name if event.room else ""
    if event_room and egress.room_name and event_room != egress.room_name:
        return
    room_name = egress.room_name or event_room
    call_id = _extract_call_id(room_name)
    if not call_id and not room_name.startswith("sip_"):
        return
    if await CallExecutionRepository.update_egress_files(
        call_id, room_name=room_name, egress_id=egress.egress_id
    ):
        logger.info("livekit_webhook_egress_ended_ok", egress_id=egress.egress_id)


def _handle_participant_event(event, action: str) -> None:
    """Log participant join/leave events for debugging."""
    participant = event.participant
    room_name = event.room.name if event.room else ""
    logger.info(
        f"livekit_webhook_participant_{action}",
        room=room_name,
        identity=participant.identity if participant else "",
        kind=str(participant.kind) if participant else "",
    )


async def _signal_temporal(
    call_id: str,
    workflow_id: str,
    duration_seconds: int,
    ended_reason: str,
) -> None:
    """Send call_ended signal to the Temporal workflow."""
    from simulate.models.test_execution import CallExecution

    if not workflow_id:
        from simulate.temporal.constants import CALL_EXECUTION_WORKFLOW_ID_PREFIX

        workflow_id = f"{CALL_EXECUTION_WORKFLOW_ID_PREFIX}-{call_id}"
        logger.warning(
            "livekit_webhook_signal_fallback_workflow_id",
            call_id=call_id,
            workflow_id=workflow_id,
        )

    try:
        from tfc.temporal import get_client

        client = await get_client()
        handle = client.get_workflow_handle(workflow_id=workflow_id)
        await handle.signal(
            "call_ended",
            args=[
                CallExecution.CallStatus.COMPLETED,
                duration_seconds,
                ended_reason,
            ],
        )
        logger.info(
            "livekit_webhook_temporal_signal_sent",
            call_id=call_id,
            workflow_id=workflow_id,
        )
    except Exception:
        logger.exception(
            "livekit_webhook_temporal_signal_failed",
            call_id=call_id,
            workflow_id=workflow_id,
        )
