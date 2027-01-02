"""The model endpoint of the agent reading and scenario-writer sandboxes.

A sandbox calls it with its run's token (``reading_model_credentials``) at the paths a
gateway client builds from its base URL: Anthropic Messages, its token count, and OpenAI
chat completions. Each call is checked against the token's model allow-list and spend
cap, then forwarded to the platform's model gateway with the platform key, which never
leaves the server. Streamed replies are relayed as they come; a call counts the cost the
gateway reports for it against the run's cap.
"""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import AsyncIterator

import httpx
import structlog
from asgiref.sync import sync_to_async
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.negotiation import BaseContentNegotiation
from rest_framework.permissions import IsAuthenticated

from simulate.services import reading_model_credentials as credentials
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import platform_model_gateway
from tfc.utils.async_views import AsyncAPIView

logger = structlog.get_logger(__name__)

# The gateway paths a sandbox may call, by the URL's ``endpoint`` name.
ENDPOINTS = {
    "messages": "/v1/messages",
    "count_tokens": "/v1/messages/count_tokens",
    "chat_completions": "/v1/chat/completions",
}
# A token count costs nothing, so it holds no spend.
_UNMETERED = frozenset({"count_tokens"})
# The request headers a gateway client sends that the gateway needs; never its auth.
_FORWARDED_HEADERS = ("anthropic-version", "anthropic-beta")
# The gateway's cost rides on the stream's last event; keep this much of the end.
_TAIL_BYTES = 65536
_TIMEOUT = httpx.Timeout(connect=10.0, read=600.0, write=60.0, pool=10.0)
_LIMITS = httpx.Limits(max_connections=200, max_keepalive_connections=50)
_CLIENTS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = (
    weakref.WeakKeyDictionary()
)


def _client() -> httpx.AsyncClient:
    """A shared client for the running event loop."""
    loop = asyncio.get_running_loop()
    client = _CLIENTS.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(timeout=_TIMEOUT, limits=_LIMITS)
        _CLIENTS[loop] = client
    return client


class ReadingModelUser:
    is_authenticated = True
    is_reading_model_token = True

    def __init__(self, grant: credentials.Grant) -> None:
        self.grant = grant
        self.organization_id = grant.organization_id


class ReadingModelAuthentication(BaseAuthentication):
    """A run's model token, as a bearer (Anthropic auth token, OpenAI key) or ``x-api-key``.
    Every refusal is a 401, which a gateway client does not retry."""

    def authenticate(self, request):
        parts = get_authorization_header(request).split()
        token = ""
        if len(parts) == 2 and parts[0].lower() == b"bearer":
            token = parts[1].decode("utf-8", errors="replace")
        elif not parts:
            token = str(request.headers.get("x-api-key") or "").strip()
        if not token:
            raise HostedHarnessError(
                "authentication_required",
                "the run's model token is required",
                status_code=401,
            )
        grant = credentials.authorize(token)
        return ReadingModelUser(grant), grant


class _GatewayReply(BaseContentNegotiation):
    """The reply is the gateway's bytes as sent, so the Accept header is not negotiated."""

    def select_parser(self, request, parsers):
        return parsers[0]

    def select_renderer(self, request, renderers, format_suffix=None):
        return renderers[0], renderers[0].media_type


async def _settle(reservation: credentials.Reservation, charge_micro: int) -> None:
    await sync_to_async(credentials.settle, thread_sensitive=False)(
        reservation, charge_micro
    )


def _unreachable(exc: Exception) -> HostedHarnessError:
    logger.warning("reading_model_gateway_unreachable", error_type=type(exc).__name__)
    return HostedHarnessError(
        "reading_model_gateway_unreachable",
        "the model gateway could not be reached",
        status_code=502,
        retryable=True,
    )


async def _relay(
    upstream: httpx.Response, reservation: credentials.Reservation | None
) -> AsyncIterator[bytes]:
    """The gateway's stream as it comes. However it ends (done, cut off, or the sandbox
    gone), the call is settled once: its reported cost, else its hold."""
    tail = b""
    try:
        async for chunk in upstream.aiter_bytes():
            tail = (tail + chunk)[-_TAIL_BYTES:]
            yield chunk
    except httpx.HTTPError as exc:
        logger.warning("reading_model_stream_cut_off", error_type=type(exc).__name__)
    finally:
        try:
            await upstream.aclose()
        finally:
            if reservation is not None:
                await _settle(
                    reservation,
                    credentials.charge_for(
                        upstream.status_code,
                        credentials.stream_cost(tail),
                        reservation.hold_micro,
                    ),
                )


class AgentReadingModelView(AsyncAPIView):
    """Model calls from a reading or scenario-writer sandbox, on its run's token. The
    bodies are the gateway's protocols, not this API's, so the route is not in the schema."""

    authentication_classes = [ReadingModelAuthentication]
    permission_classes = [IsAuthenticated]
    content_negotiation_class = _GatewayReply
    swagger_schema = None

    def handle_exception(self, exc):
        if isinstance(exc, HostedHarnessError):
            response = JsonResponse(exc.as_dict(), status=exc.status_code)
            if exc.status_code == 429:
                response["Retry-After"] = "1"
            return response
        return super().handle_exception(exc)

    async def post(self, request, endpoint: str):
        grant: credentials.Grant = request.auth
        # A long conversation is a large body; parse it off the event loop.
        payload, model = await sync_to_async(
            credentials.checked_body, thread_sensitive=False
        )(grant, request.body)
        # Logs once per marked reading reaching the backend (including spend-refused,
        # one-off unreadable-budget, or older-kit calls), hence "used the backend route".
        if await sync_to_async(
            credentials.claim_direct_route_backend_log, thread_sensitive=False
        )(grant):
            logger.info(
                "reading_model_used_backend_route",
                detail="used the backend route",
                label=grant.label,
                organization_id=grant.organization_id,
                model=model,
                endpoint=endpoint,
            )
        gateway_url, gateway_key = platform_model_gateway(for_sandbox=True)
        reservation = None
        if endpoint not in _UNMETERED:
            reservation = await sync_to_async(
                credentials.reserve, thread_sensitive=False
            )(grant)
        headers = {
            name: request.headers[name]
            for name in _FORWARDED_HEADERS
            if request.headers.get(name)
        }
        headers.update(
            {
                "Authorization": f"Bearer {gateway_key}",
                "Content-Type": "application/json",
                # Cost tracking reads the reply as sent.
                "Accept-Encoding": "identity",
                "x-agentcc-include-metadata": "true",
            }
        )
        client = _client()
        try:
            upstream = await client.send(
                client.build_request(
                    "POST",
                    f"{gateway_url}{ENDPOINTS[endpoint]}",
                    content=payload,
                    headers=headers,
                ),
                stream=True,
            )
        except BaseException as exc:
            # No reply: nothing was spent.
            if reservation is not None:
                await _settle(reservation, 0)
            if isinstance(exc, httpx.TransportError):
                raise _unreachable(exc) from exc
            raise
        content_type = upstream.headers.get("content-type", "application/json")
        if content_type.startswith("text/event-stream"):
            response = StreamingHttpResponse(
                _relay(upstream, reservation),
                status=upstream.status_code,
                content_type=content_type,
            )
            response["Cache-Control"] = "no-cache"
            response["X-Accel-Buffering"] = "no"
            return response
        try:
            body = await upstream.aread()
        except BaseException as exc:
            await upstream.aclose()
            if reservation is not None:
                await _settle(
                    reservation,
                    credentials.charge_for(
                        upstream.status_code, None, reservation.hold_micro
                    ),
                )
            if isinstance(exc, httpx.HTTPError):
                raise _unreachable(exc) from exc
            raise
        await upstream.aclose()
        if reservation is not None:
            await _settle(
                reservation,
                credentials.charge_for(
                    upstream.status_code,
                    credentials.usd_to_micro(
                        upstream.headers.get("x-agentcc-cost", "")
                    ),
                    reservation.hold_micro,
                ),
            )
        logger.info(
            "reading_model_call",
            label=grant.label,
            model=model,
            endpoint=endpoint,
            status=upstream.status_code,
        )
        return HttpResponse(
            body, status=upstream.status_code, content_type=content_type
        )
