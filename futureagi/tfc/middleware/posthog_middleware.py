"""
PostHog API analytics middleware.

Automatically captures every API request as a PostHog event with:
- Endpoint, method, status code, response time (p50/p95/p99 tracking in PostHog)
- User & organization & workspace context (group analytics)
- No manual instrumentation needed per view

Only authenticated requests produce api_request. An unauthenticated request
refused with 401/403 produces a separate, anonymous api_request_rejected
event (route template, canonical method, status, latency, auth-scheme hint,
environment and a suppressed-event count only). Rejected events are
rate-limited per process by a token bucket keyed on (route template, status
code) and by a per-process global cap across all routes. Once the key table
is full, all new keys share one overflow bucket (route "__overflow__") across
both status codes. Each bucket reports its own dropped-event count as
suppressed_since_last on its next emitted event. Other unauthenticated
requests are not tracked.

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
import threading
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

# Unauthenticated requests the app refuses at authentication/authorisation are
# sent as their own event, never as api_request, so api_request keeps exactly
# its current meaning and counts.
REJECTED_EVENT_NAME = "api_request_rejected"
REJECTED_STATUS_CODES = frozenset({401, 403})
# One fixed id for every rejected request; it names no user, key or client.
ANONYMOUS_DISTINCT_ID = "anonymous-api"
UNRESOLVED_ROUTE = "unresolved"

# Per process, each bucket starts with 30 tokens and refills at 30/minute:
# up to 30 events immediately and 30 more by the end of the first 60 seconds
# (60 total including that endpoint). The overflow bucket has the same limits.
REJECTED_BUCKET_CAPACITY = 30
REJECTED_BUCKET_PERIOD_S = 60.0
# Keep the first max_keys (route template, status) buckets for the lifetime of
# the limiter. One additional bucket serves every other key, without eviction.
REJECTED_BUCKET_MAX_KEYS = 512
# Per process across all routes and statuses (including overflow), cap total
# rejected events so a wide multi-route burst stays bounded.
REJECTED_GLOBAL_CAPACITY = 600
REJECTED_GLOBAL_PERIOD_S = 60.0
OVERFLOW_ROUTE = "__overflow__"

# Methods reported as-is on api_request_rejected; anything else is "OTHER".
CANONICAL_METHODS = frozenset(
    {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
)
OTHER_METHOD = "OTHER"


def _canonical_method(method) -> str:
    """Map a request method to a fixed set of constants."""
    if not isinstance(method, str):
        return OTHER_METHOD
    upper = method.strip().upper()
    return upper if upper in CANONICAL_METHODS else OTHER_METHOD


class _Bucket:
    __slots__ = ("tokens", "updated", "suppressed")

    def __init__(self, tokens: float, updated: float):
        self.tokens = tokens
        self.updated = updated
        self.suppressed = 0


class RejectedEventLimiter:
    """Thread-safe per-key token bucket with a bounded key table.

    ``acquire(key)`` returns ``(allowed, suppressed_since_last)``. When a
    bucket is empty the call is refused and counted; the count is returned
    (and reset) on the next allowed call for the same bucket.

    The first ``max_keys`` keys keep their buckets. Every other key uses one
    shared overflow bucket, so rotating keys cannot create extra tokens or
    discard pending counts. ``acquire_key`` also returns the key charged so
    the caller can label overflow events.
    """

    def __init__(
        self,
        capacity: int = REJECTED_BUCKET_CAPACITY,
        period_s: float = REJECTED_BUCKET_PERIOD_S,
        max_keys: int = REJECTED_BUCKET_MAX_KEYS,
        clock=time.monotonic,
        global_capacity: int = REJECTED_GLOBAL_CAPACITY,
        global_period_s: float | None = None,
    ):
        self.capacity = float(capacity)
        self.period_s = float(period_s)
        self.max_keys = max(1, int(max_keys))
        self.global_capacity = float(max(1, int(global_capacity)))
        self.global_period_s = (
            float(global_period_s) if global_period_s is not None else self.period_s
        )
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[object, _Bucket] = {}
        now = self._clock()
        self._overflow = _Bucket(self.capacity, now)
        self._global = _Bucket(self.global_capacity, now)

    def __len__(self) -> int:
        """Number of per-key buckets (the shared overflow bucket is separate)."""
        with self._lock:
            return len(self._buckets)

    def _refill(
        self,
        bucket: _Bucket,
        now: float,
        *,
        capacity: float | None = None,
        period_s: float | None = None,
    ) -> None:
        cap = self.capacity if capacity is None else capacity
        period = self.period_s if period_s is None else period_s
        elapsed = max(0.0, now - bucket.updated)
        refill = elapsed * cap / period
        bucket.tokens = min(cap, bucket.tokens + refill)
        bucket.updated = now

    def acquire_key(self, key) -> tuple:
        """Return (allowed, suppressed_since_last, original key or OVERFLOW_ROUTE)."""
        with self._lock:
            # Read the clock under the lock so updates stay monotonic per key.
            now = self._clock()
            charged_key = key
            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) < self.max_keys:
                    bucket = self._buckets[key] = _Bucket(self.capacity, now)
                else:
                    charged_key = OVERFLOW_ROUTE
                    bucket = self._overflow
            self._refill(bucket, now)
            self._refill(
                self._global,
                now,
                capacity=self.global_capacity,
                period_s=self.global_period_s,
            )
            if bucket.tokens >= 1.0 and self._global.tokens >= 1.0:
                bucket.tokens -= 1.0
                self._global.tokens -= 1.0
                suppressed = bucket.suppressed
                bucket.suppressed = 0
                return True, suppressed, charged_key
            bucket.suppressed += 1
            return False, 0, charged_key

    def acquire(self, key) -> tuple:
        """Return ``(allowed, suppressed_since_last)``; see ``acquire_key``."""
        allowed, suppressed, _ = self.acquire_key(key)
        return allowed, suppressed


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


_REGION = re.compile(r"[A-Za-z0-9-]{1,32}")
# Machine codes in this app are both lower-case (DRF) and upper-case
# (e.g. FREE_TIER_LIMIT); still a bounded token, never free text.
_ERROR_CODE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_MAX_ERROR_JSON_BYTES = 16 * 1024


def _response_error_code(response: HttpResponse) -> str | None:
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
        # One middleware instance per process, so this limiter is per process.
        self._rejected_limiter = RejectedEventLimiter()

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

        # Only track if PostHog is enabled (user checks live in _capture_api_event)
        if not self.tracker.is_enabled:
            return response

        try:
            self._capture_api_event(request, response, duration_ms, request_id)
        except Exception:
            # Never let analytics break the request
            logger.debug("posthog_middleware_error", exc_info=True)

        return response

    def _capture_api_event(
        self, request, response, duration_ms, request_id: str | None = None
    ):
        if request_id is None:
            request_id = ensure_request_id(request)
        user = getattr(request, "user", None)
        if not user or not getattr(user, "is_authenticated", False):
            # Refused credentials get their own anonymous event; every other
            # unauthenticated request is still not tracked.
            if response.status_code in REJECTED_STATUS_CODES:
                self._capture_rejected_event(request, response, duration_ms)
            return

        from tfc.utils.path_redaction import redact_request_path

        # Build properties
        properties = {
            "method": request.method,
            "path": redact_request_path(request),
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

        # Attribute the response to the authenticated request, not a view's model scope.
        groups = {}
        organization, workspace = getattr(
            request, "_authenticated_request_scope", (None, None)
        )
        if organization is not None:
            org_id = organization.id
            groups["organization"] = str(org_id)
            properties["organization_id"] = str(org_id)
            if workspace is not None and workspace.organization_id == org_id:
                groups["workspace"] = str(workspace.id)
                properties["workspace_id"] = str(workspace.id)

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
        and no raw path or query string: only the route template, canonical
        method, status, latency, a coarse auth-scheme constant, the
        environment and the number of events dropped since this bucket last
        emitted. For overflow, that count spans all overflow routes and statuses.
        """
        route = _route_template(request)
        key = (route, response.status_code)
        allowed, suppressed, charged_key = self._rejected_limiter.acquire_key(key)
        if not allowed:
            return
        if charged_key == key:
            resolver_match = getattr(request, "resolver_match", None)
            view_name = getattr(resolver_match, "view_name", None) or ""
            url_name = getattr(resolver_match, "url_name", None) or ""
        else:
            # Charged to the shared overflow bucket: label the event with the
            # overflow route so suppressed_since_last belongs to that key.
            route, view_name, url_name = OVERFLOW_ROUTE, "", ""
        properties = {
            "method": _canonical_method(getattr(request, "method", None)),
            "route": route,
            "view_name": view_name,
            "url_name": url_name,
            "status_code": response.status_code,
            "duration_ms": duration_ms,
            "auth_scheme": _auth_scheme_hint(request),
            "environment": os.getenv("ENV_TYPE", "local"),
            "suppressed_since_last": int(suppressed),
            # A shared anonymous id must not grow a PostHog person profile.
            "$process_person_profile": False,
        }
        self.tracker.capture(
            user_id=ANONYMOUS_DISTINCT_ID,
            event_name=REJECTED_EVENT_NAME,
            properties=properties,
            groups={},
        )
