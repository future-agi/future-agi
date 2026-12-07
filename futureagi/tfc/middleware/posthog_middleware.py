"""
PostHog API analytics middleware.

Automatically captures every API request as a PostHog event with:
- Endpoint, method, status code, response time (p50/p95/p99 tracking in PostHog)
- User & organization & workspace context (group analytics)
- No manual instrumentation needed per view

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

import json
import os
import re
import time
from collections.abc import Callable
from typing import Any

import structlog
from django.http import HttpRequest, HttpResponse

from tfc.utils.request_id import ensure_request_id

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

_REGION = re.compile(r"[A-Za-z0-9-]{1,32}")
# Machine codes in this app are both lower-case (DRF) and upper-case
# (e.g. FREE_TIER_LIMIT); still a bounded token, never free text.
_ERROR_CODE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_MAX_ERROR_JSON_BYTES = 16 * 1024


def _response_error_code(response):
    data = getattr(response, "data", None)  # DRF retains ErrorDetail.code here.
    if data is None:
        media_type = response.get("Content-Type", "").partition(";")[0].strip().lower()
        if response.streaming or not (
            media_type == "application/json" or media_type.endswith("+json")
        ):
            return None
        body = response.content
        if len(body) > _MAX_ERROR_JSON_BYTES:
            return None
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            return None

    if not isinstance(data, dict):
        return None
    for value in (
        data.get("error_code"),
        data.get("code"),
        getattr(data.get("detail"), "code", None),
    ):
        # ErrorDetail is a str subclass whose text is a message, not a code.
        code = getattr(value, "code", value)
        if isinstance(code, str) and _ERROR_CODE.fullmatch(code):
            return code
    return None


class PostHogMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]):
        self.get_response = get_response
        # Lazy import to avoid circular imports at module level
        self._tracker: Any = None

    @property
    def tracker(self):
        if self._tracker is None:
            from analytics.posthog_util import posthog_tracker

            self._tracker = posthog_tracker
        return self._tracker

    def process_exception(self, request, exception):
        # Django converts exceptions escaping the view into responses before
        # get_response returns. Retain only the class name, never the exception.
        request._posthog_exception_class = type(exception).__name__

    def __call__(self, request: HttpRequest) -> HttpResponse:
        request_id = ensure_request_id(request)
        with structlog.contextvars.bound_contextvars(request_id=request_id):
            response = self._track_request(request, request_id)
            response["X-Request-ID"] = request_id
            return response

    def _track_request(self, request: HttpRequest, request_id: str) -> HttpResponse:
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

        # Only track if PostHog is enabled and user is authenticated
        if not self.tracker.is_enabled:
            return response

        try:
            self._capture_api_event(request, response, duration_ms, request_id)
        except Exception:
            # Never let analytics break the request
            logger.debug("posthog_middleware_error", exc_info=True)

        return response

    def _capture_api_event(self, request, response, duration_ms, request_id):
        user = getattr(request, "user", None)
        if not user or not getattr(user, "is_authenticated", False):
            return

        # Build properties
        properties = {
            "method": request.method,
            "path": request.path,
            "status_code": response.status_code,
            "duration_ms": duration_ms,
            "content_type": response.get("Content-Type", ""),
            "environment": os.getenv("ENV_TYPE", "local"),
            "request_id": request_id,
        }
        region = os.environ.get("REGION", "")  # settings.REGION defaults to "us".
        if _REGION.fullmatch(region):
            properties["region"] = region.lower()

        if response.status_code >= 400:
            error_code = _response_error_code(response)
            if error_code is not None:
                properties["error_code"] = error_code
            exception_class = getattr(request, "_posthog_exception_class", None)
            if exception_class is not None:
                properties["exception_class"] = exception_class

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
