"""
PostHog API analytics middleware.

Automatically captures every API request as a PostHog event with:
- Endpoint, method, status code, response time (p50/p95/p99 tracking in PostHog)
- User & organization & workspace context (group analytics)
- No manual instrumentation needed per view

Only authenticated requests produce api_request. An unauthenticated request
refused with 401/403 produces a separate, anonymous api_request_rejected
event (route template, method, status, latency, auth-scheme hint and
environment only). Other unauthenticated requests are not tracked.

Add AFTER authentication middleware so user context is available.

Usage in settings.py:
    MIDDLEWARE = [
        ...
        'django.contrib.auth.middleware.AuthenticationMiddleware',
        ...
        'tfc.middleware.posthog_middleware.PostHogMiddleware',
    ]

Configuration via env vars:
    POSTHOG_API_KEY - required, your project API key
    POSTHOG_HOST - optional, defaults to https://us.i.posthog.com
"""

import os
import time

import structlog
from django.http import HttpRequest, HttpResponse

logger = structlog.get_logger(__name__)

# Paths to exclude from tracking (health checks, static, admin, docs, etc.)
EXCLUDED_PREFIXES = (
    "/health",
    "/ready",
    "/static/",
    "/admin/",
    "/favicon.ico",
    "/__debug__/",
    "/swagger/",
    "/redoc/",
)

# Unauthenticated requests the app refuses at authentication/authorisation are
# sent as their own event, never as api_request, so api_request keeps exactly
# its current meaning and counts.
REJECTED_EVENT_NAME = "api_request_rejected"
REJECTED_STATUS_CODES = frozenset({401, 403})
# One fixed id for every rejected request; it names no user, key or client.
ANONYMOUS_DISTINCT_ID = "anonymous-api"
UNRESOLVED_ROUTE = "unresolved"


def _auth_scheme_hint(request) -> str:
    """Coarse credential kind, from header presence and a known prefix only.

    Buckets by credential kind: Authorization present (basic / context /
    otherwise bearer), else X-Api-Key / X-Secret-Key present (api_key), else
    none. Returns one of a fixed set of constants and never any part of a
    header value.
    """
    meta = getattr(request, "META", None) or {}
    authorization = meta.get("HTTP_AUTHORIZATION") or ""
    if authorization.strip():
        prefix = authorization.strip().split(None, 1)[0].lower()
        if prefix == "basic":
            return "basic"
        if prefix == "context":
            return "context"
        return "bearer"
    if meta.get("HTTP_X_API_KEY") or meta.get("HTTP_X_SECRET_KEY"):
        return "api_key"
    return "none"


def _route_template(request) -> str:
    """The matched URL pattern, never the raw path (which holds ids)."""
    resolver_match = getattr(request, "resolver_match", None)
    route = (
        getattr(resolver_match, "route", None)
        or getattr(resolver_match, "url_name", None)
        or UNRESOLVED_ROUTE
    )
    return str(route)[:200]


class PostHogMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response
        # Lazy import to avoid circular imports at module level
        self._tracker = None

    @property
    def tracker(self):
        if self._tracker is None:
            from analytics.posthog_util import posthog_tracker

            self._tracker = posthog_tracker
        return self._tracker

    def __call__(self, request: HttpRequest) -> HttpResponse:
        # Skip excluded paths
        if request.path.startswith(EXCLUDED_PREFIXES):
            return self.get_response(request)

        start_time = time.time()
        response = self.get_response(request)
        duration_ms = round((time.time() - start_time) * 1000, 2)

        # The key-gated PostHog integration is optional.  The self-hosted
        # sales stream is independent and records only an allowlisted,
        # actor-aware request envelope with a durable local outbox.
        try:
            from tfc.deployment_telemetry.events import record_request_event

            record_request_event(request, response, duration_ms)
        except Exception:
            logger.debug("deployment_telemetry_request_event_failed", exc_info=True)

        # Only track if PostHog is enabled (user checks live in _capture_api_event)
        if not self.tracker.is_enabled:
            return response

        try:
            self._capture_api_event(request, response, duration_ms)
        except Exception:
            # Never let analytics break the request
            logger.debug("posthog_middleware_error", exc_info=True)

        return response

    def _capture_api_event(self, request, response, duration_ms):
        user = getattr(request, "user", None)
        if not user or not getattr(user, "is_authenticated", False):
            # Refused credentials get their own anonymous event; every other
            # unauthenticated request is still not tracked.
            if response.status_code in REJECTED_STATUS_CODES:
                self._capture_rejected_event(request, response, duration_ms)
            return

        # Build properties
        properties = {
            "method": request.method,
            "path": request.path,
            "status_code": response.status_code,
            "duration_ms": duration_ms,
            "content_type": response.get("Content-Type", ""),
            "environment": os.getenv("ENV_TYPE", "local"),
        }

        # Add query params count (not values, for privacy)
        if request.GET:
            properties["query_param_count"] = len(request.GET)

        # Resolve view name for cleaner grouping
        resolver_match = getattr(request, "resolver_match", None)
        if resolver_match:
            properties["view_name"] = resolver_match.view_name or ""
            properties["url_name"] = resolver_match.url_name or ""

        # Groups for org + workspace analytics
        groups = {}
        org = getattr(user, "organization", None)
        org_id = getattr(org, "id", None) or getattr(user, "organization_id", None)
        if org_id:
            groups["organization"] = str(org_id)
            properties["organization_id"] = str(org_id)

        workspace_id = getattr(request, "workspace_id", None) or getattr(
            user, "default_workspace_id", None
        )
        if workspace_id:
            groups["workspace"] = str(workspace_id)
            properties["workspace_id"] = str(workspace_id)

        # Capture the event — distinct_id is the user id, the same id the
        # frontend passes to posthog.identify(), so both land on one person
        self.tracker.capture(
            user_id=str(user.id),
            event_name="api_request",
            properties=properties,
            groups=groups,
        )

    def _capture_rejected_event(self, request, response, duration_ms):
        """Record a 401/403 for an unauthenticated request.

        Carries no user, organisation or workspace id, no credential material
        and no raw path or query string: only the route template, method,
        status, latency, a coarse auth-scheme constant and the environment.
        """
        resolver_match = getattr(request, "resolver_match", None)
        properties = {
            "method": request.method,
            "route": _route_template(request),
            "view_name": getattr(resolver_match, "view_name", None) or "",
            "url_name": getattr(resolver_match, "url_name", None) or "",
            "status_code": response.status_code,
            "duration_ms": duration_ms,
            "auth_scheme": _auth_scheme_hint(request),
            "environment": os.getenv("ENV_TYPE", "local"),
            # A shared anonymous id must not grow a PostHog person profile.
            "$process_person_profile": False,
        }
        self.tracker.capture(
            user_id=ANONYMOUS_DISTINCT_ID,
            event_name=REJECTED_EVENT_NAME,
            properties=properties,
            groups={},
        )
