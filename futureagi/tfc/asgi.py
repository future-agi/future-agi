"""
ASGI config for tfc project.

It exposes the ASGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/4.2/howto/deployment/asgi/
"""

import asyncio
import gc
import json
import logging
import os

# Must set DJANGO_SETTINGS_MODULE before any Django or telemetry imports
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")


def _asgi_telemetry_enabled() -> bool:
    """Keep ASGI import-time telemetry off under test settings."""
    if os.environ.get("DJANGO_SETTINGS_MODULE") == "tfc.settings.test":
        return False
    from django.conf import settings as django_settings

    if django_settings.configured:
        if not getattr(django_settings, "ASGI_TELEMETRY_ENABLED", True):
            return False
        if getattr(django_settings, "TESTING", False):
            return False
    return True


def _init_asgi_telemetry() -> None:
    """Initialize OpenTelemetry instrumentation before Django starts."""
    if not _asgi_telemetry_enabled():
        return
    try:
        from tfc.telemetry import init_telemetry, instrument_for_django

        provider = init_telemetry(component="django-asgi")
        if provider:
            instrument_for_django()
    except ImportError as e:
        import logging

        logging.getLogger(__name__).warning(f"Failed to initialize telemetry: {e}")


# OpenTelemetry instrumentation - must be initialized before Django
# This enables distributed tracing including LLM spans
_init_asgi_telemetry()

import django  # noqa: E402 - DJANGO_SETTINGS_MODULE and telemetry init run first

from tfc.utils.request_redis import this_process_answers_requests  # noqa: E402 - must mark process before django.setup()

this_process_answers_requests()
django.setup()

from channels.routing import ProtocolTypeRouter, URLRouter  # noqa: E402 - requires django.setup()
from django.conf import settings  # noqa: E402 - requires django.setup()

# Import necessary modules AFTER setting up Django
from django.core.asgi import get_asgi_application  # noqa: E402 - requires django.setup()

from mcp_server.oauth_body_limit import OAuthBodyLimit  # noqa: E402 - requires django.setup()
from model_hub.services.dataset_csv_asgi import DatasetCSVDownloads  # noqa: E402
from model_hub.views.skills_uploads_asgi import SkillsImportBodyLimit  # noqa: E402 - requires django.setup()
from omega_hub.body_limit import HubBodyLimit  # noqa: E402 - requires django.setup()
from simulate.views.alk_recording_upload_asgi import RecordingBodyLimit  # noqa: E402 - requires django.setup()
from sockets.routing import websocket_urlpatterns  # noqa: E402 - requires django.setup()
from tfc.asgi_startup import warm_http_urlconf, warm_migration_modules  # noqa: E402 - requires django.setup()
from tfc.middleware.jwt_auth import JWTAuthMiddleware  # noqa: E402 - requires django.setup()
from tfc.temporal.embedded import get_embedded_worker  # noqa: E402 - requires django.setup()
from tfc.utils.api_errors import build_error_envelope  # noqa: E402 - requires django.setup()
from tfc.utils.client_ip import is_trusted_proxy_peer  # noqa: E402 - requires django.setup()

# Django ASGI app for standard HTTP requests
_django_app = DatasetCSVDownloads(
    HubBodyLimit(SkillsImportBodyLimit(RecordingBodyLimit(get_asgi_application())))
)
# Granian constructs the middleware stack while importing this module, but
# Django leaves ROOT_URLCONF lazy until the first HTTP request. Materialize the
# complete route graph now so a newly spawned worker cannot charge broad view
# imports to its first customer request.
warm_http_urlconf()
if settings.STARTUP_SCHEMA_GUARD_ENABLED:
    warm_migration_modules()
if not getattr(settings, "TESTING", False) and hasattr(gc, "freeze"):
    # Exclude immortalized Django/URLconf startup objects from future cyclic GC
    # sweeps so generation-2 collections do not stall the GIL under load.
    gc.collect()
    gc.freeze()

# MCP Streamable HTTP app - lazy loaded to avoid import errors if mcp not installed
_mcp_app = None
_mcp_starlette_app = None


def _get_mcp_app():
    global _mcp_app
    if _mcp_app is None:
        try:
            from mcp_server.mcp_app import mcp_streamable_with_auth

            _mcp_app = mcp_streamable_with_auth
        except ImportError:
            import logging

            logging.getLogger(__name__).warning(
                "MCP SDK not installed, Streamable HTTP transport disabled"
            )
            _mcp_app = _django_app  # Fallback to Django
    return _mcp_app


def _get_mcp_starlette_app():
    """Get the MCP Starlette app for lifespan forwarding."""
    global _mcp_starlette_app
    if _mcp_starlette_app is None:
        try:
            from mcp_server.mcp_app import get_mcp_streamable_app

            _mcp_starlette_app = get_mcp_streamable_app()
        except ImportError:
            pass
    return _mcp_starlette_app


# Exact RFC 8414 / OIDC discovery paths owned by agentcc's MCP OAuth AS.
# Handed to Django (agentcc.urls_mcp_wellknown); all other /.well-known/oauth-*
# paths stay with the platform's own MCP server.
_AGENTCC_MCP_OAUTH_WELLKNOWN_PATHS = {
    "/.well-known/oauth-authorization-server/agentcc/mcp-oauth",
    "/.well-known/openid-configuration/agentcc/mcp-oauth",
}


# OAuth paths that the MCP SDK client expects at the server root
_OAUTH_PATHS = {
    "/.well-known/oauth-authorization-server",
    "/register",
    "/authorize",
    "/token",
    "/revoke",
}

_oauth_app = None


def _get_oauth_app():
    global _oauth_app
    if _oauth_app is None:
        try:
            from mcp_server.mcp_app import get_mcp_oauth_app

            _oauth_app = get_mcp_oauth_app()
        except ImportError:
            import logging

            logging.getLogger(__name__).warning("MCP OAuth routes not available")
            _oauth_app = _django_app  # Fallback to Django
        # GHSA-82w8-qh3p-5jfq: these root paths are unauthenticated, so a body over
        # MCP_OAUTH_MAX_BODY_BYTES gets 413 before Starlette parses it.
        _oauth_app = OAuthBodyLimit(_oauth_app)
    return _oauth_app


async def _send_unhealthy_embedded_worker(send) -> bool:
    """Answer /health/ with 503 when this process's embedded Temporal worker
    is fatal or has been down too long (see EmbeddedTemporalWorker.health).

    The API process also runs the worker in the standalone install, so the
    container is not healthy while evals, trace ingestion and schedules have
    stopped. Returns False (Django answers) when embedded mode is off or the
    worker is healthy. The route is unauthenticated, so the body is the status
    only; the worker logs its error and state.
    """
    embedded_worker = get_embedded_worker()
    if embedded_worker is None:
        return False
    if embedded_worker.health()["healthy"]:
        return False
    body = json.dumps(
        build_error_envelope("Temporal worker is not running", status_code=503)
    ).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 503,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
    return True


def _forwarded_proto(headers) -> str:
    """Return the rightmost non-empty X-Forwarded-Proto header value, lowercased."""
    proto = ""
    for raw_name, raw_value in headers or ():
        name = (
            raw_name.decode("latin-1").lower()
            if isinstance(raw_name, (bytes, bytearray))
            else str(raw_name).lower()
        )
        if name != "x-forwarded-proto":
            continue
        value = (
            raw_value.decode("latin-1")
            if isinstance(raw_value, (bytes, bytearray))
            else str(raw_value)
        )
        for part in value.split(","):
            token = part.strip().lower()
            if token:
                proto = token
    return proto


def _apply_trusted_proxy_scheme(scope):
    """Upgrade HTTP scope scheme to https when a trusted proxy sends X-Forwarded-Proto: https."""
    if scope.get("type") != "http" or scope.get("scheme") == "https":
        return scope
    client = scope.get("client")
    peer_host = client[0] if isinstance(client, (list, tuple)) and client else None
    if not is_trusted_proxy_peer(peer_host):
        return scope
    if _forwarded_proto(scope.get("headers")) == "https":
        return {**scope, "scheme": "https"}
    return scope


async def http_router(scope, receive, send):
    """Route HTTP requests to the appropriate ASGI app.

    - OAuth discovery/registration paths -> MCP OAuth Starlette app
    - /mcp -> MCP Streamable HTTP app (with auth middleware)
    - /health/ -> 503 while the embedded Temporal worker is down, else Django
    - Everything else -> Django ASGI app
    """
    scope = _apply_trusted_proxy_scheme(scope)
    path = scope.get("path", "")
    # Some clients may request endpoints with a trailing slash.
    # Normalize for exact-path comparisons only (keep original for prefix checks).
    normalized_path = path.rstrip("/") or "/"

    if normalized_path == "/health" and await _send_unhealthy_embedded_worker(send):
        return

    if normalized_path in _AGENTCC_MCP_OAUTH_WELLKNOWN_PATHS:
        await _django_app(scope, receive, send)
        return

    # OAuth routes -> MCP OAuth Starlette app
    # Note: MCP clients use RFC 8414 path-aware discovery, e.g.
    # /.well-known/oauth-authorization-server/mcp
    if (
        normalized_path in _OAUTH_PATHS
        or path.startswith("/.well-known/oauth-authorization-server")
        or path.startswith("/.well-known/oauth-protected-resource")
        or path.startswith("/.well-known/openid-configuration")
    ):
        oauth_app = _get_oauth_app()
        # RFC 8414 path-aware discovery: client may request e.g.
        # /.well-known/oauth-authorization-server/mcp
        # The SDK only registers the exact path for auth-server metadata,
        # so strip the suffix. Protected-resource routes already include
        # the full path (e.g. /.well-known/oauth-protected-resource/mcp).
        oauth_scope = dict(scope)
        auth_server_prefix = "/.well-known/oauth-authorization-server"
        if path.startswith(auth_server_prefix) and len(path) > len(auth_server_prefix):
            oauth_scope["path"] = auth_server_prefix
        await oauth_app(oauth_scope, receive, send)
    # MCP Streamable HTTP endpoint -> only the exact /mcp path
    # All sub-paths (/mcp/config/, /mcp/sessions/, /mcp/oauth/, etc.)
    # are Django REST API routes and must go through Django.
    elif path == "/mcp" or path == "/mcp/":
        app = _get_mcp_app()
        await app(scope, receive, send)
    elif path.startswith("/mcp/"):
        await _django_app(scope, receive, send)
    else:
        await _django_app(scope, receive, send)


async def _startup_async_clients() -> None:
    from tfc.utils.litellm_session import register_litellm_asgi_loop

    register_litellm_asgi_loop()


async def _shutdown_async_clients() -> None:
    from simulate.services.agent_fix_models import close_async_clients
    from tfc.utils.litellm_session import close_litellm_async_clients

    await close_async_clients()
    await close_litellm_async_clients()


async def _send_unsent_usage() -> None:
    """Send the usage that waits for Redis, or report it as lost. The server ends
    its worker processes without running their exit handlers."""
    try:
        from ee.usage.services.emitter import close_unsent_usage

        await asyncio.to_thread(close_unsent_usage)
    except ImportError:
        pass  # a build without billing
    except Exception:  # noqa: BLE001 - metering must never hold up the shutdown
        logging.getLogger(__name__).exception("unsent_usage_close_failed")


async def lifespan_handler(scope, receive, send):
    """Handle ASGI lifespan events.

    Forwards lifespan startup/shutdown to the MCP Starlette app so its
    StreamableHTTP session manager gets properly initialized. This prevents
    the 'Task group is not initialized' error.

    With FI_EMBEDDED_TEMPORAL_WORKER=true (the standalone install) the Temporal
    worker is started on its own thread/loop at startup and drained at
    shutdown; see tfc/temporal/embedded.py.
    """

    async def _closing_send(message):
        if message["type"] == "lifespan.startup.complete":
            await _startup_async_clients()
        elif message["type"] == "lifespan.shutdown.complete":
            await _send_unsent_usage()
            await _shutdown_async_clients()
        await send(message)

    embedded_worker = get_embedded_worker()
    if embedded_worker is not None:
        inner_receive = receive

        async def _worker_receive():
            message = await inner_receive()
            if message["type"] == "lifespan.startup":
                embedded_worker.start()
            elif message["type"] == "lifespan.shutdown":
                # Usually draining since SIGTERM already; stop() blocks until
                # in-flight activities finish.
                await asyncio.to_thread(embedded_worker.stop)
            return message

        lifespan_receive = _worker_receive
    else:
        lifespan_receive = receive

    mcp_app = _get_mcp_starlette_app()
    try:
        if mcp_app is not None:
            # Forward lifespan to MCP Starlette app
            await mcp_app(scope, lifespan_receive, _closing_send)
        else:
            # No MCP app, just acknowledge lifespan
            while True:
                message = await lifespan_receive()
                if message["type"] == "lifespan.startup":
                    await _closing_send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await _closing_send({"type": "lifespan.shutdown.complete"})
                    return
    finally:
        await _shutdown_async_clients()


# Channels ProtocolTypeRouter for http + websocket
_channels_app = ProtocolTypeRouter(
    {
        "http": http_router,
        "websocket": JWTAuthMiddleware(URLRouter(websocket_urlpatterns)),
    }
)


async def application(scope, receive, send):
    """Root ASGI application that handles lifespan + delegates to channels."""
    if scope["type"] == "lifespan":
        await lifespan_handler(scope, receive, send)
    else:
        await _channels_app(scope, receive, send)
