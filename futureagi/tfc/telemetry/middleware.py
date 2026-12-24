"""
Django middleware for OpenTelemetry context enrichment.

Provides rich context capture:
- Request/response bodies
- Query parameters with values
- Headers (filtered for security)
- User/organization context
- Database query details
- Performance timing

Add this middleware AFTER authentication middleware.

Usage in settings.py:
    MIDDLEWARE = [
        ...
        'django.contrib.auth.middleware.AuthenticationMiddleware',
        'tfc.telemetry.middleware.OTelContextMiddleware',  # After auth
        ...
    ]

Configuration in settings.py:
    OTEL_CAPTURE_REQUEST_BODY = True  # Capture request bodies
    OTEL_CAPTURE_RESPONSE_BODY = False  # Capture all response bodies
    OTEL_CAPTURE_RESPONSE_BODY_ON_ERROR = True  # Capture response body on 4xx/5xx
    OTEL_MAX_BODY_SIZE = 8192  # Max size for captured bodies
"""

import json
import re
import time
from collections.abc import Callable, Mapping
from typing import Any

import structlog
from django.http import HttpRequest, HttpResponse

from tfc.logging.checkout import scrub_checkout_payload
from tfc.logging.share_paths import redact_share_path
from tfc.utils.client_ip import get_client_ip
from tfc.utils.path_redaction import redact_token_path
from tfc.utils.private_paths import (
    INSIGHTS_PATH_PREFIXES,
    is_insights_path,
    sensitive_path_pattern,
)
from tfc.utils.redaction import redact_truncated_credential_urls
from tfc.utils.request_id import ensure_request_id

from .context import set_request_context, set_user_context

logger = structlog.get_logger(__name__)

# Defaults
DEFAULT_MAX_BODY_SIZE = 8192
DEFAULT_MAX_ITEMS = 50
WHY_COMPARE_PATH = "/tracer/why/compare/"
# Parameter names whose value is a private search phrase, matched as a substring
# of a lower-cased key. Masked in captured bodies here and kept out of MCP usage
# records (mcp_server.usage_helpers).
PRIVATE_SEARCH_PARAMS: tuple[str, ...] = ("content_search",)
# The one route an MCP tool call posts to, with its tool arguments under "params".
MCP_TOOL_CALL_PATH = "/mcp/internal/tool-call"
# Paths whose bodies are never recorded. A "*" stands for one path segment,
# such as an id.
# Paths whose query is never recorded: an OAuth callback's query carries the
# IdP authorization code and a one-time state.
QUERY_UNRECORDED_PATH_PREFIXES = ("/accounts/step-up/sso/callback/",)

SENSITIVE_BODY_PATH_PREFIXES = (
    "/telemetry/",
    WHY_COMPARE_PATH,
    "/saml2_auth/",
    "/simulate/api/harness-jobs/sources/",
    "/simulate/api/harness-jobs/secret-values/",
    "/simulate/api/harness-jobs/secret-files/",
    # Carries plaintext secret values for typed build questions.
    "/simulate/api/harness-jobs/*/build-questions/",
    "/simulate/api/harness-jobs/sources/",
    "/simulate/api/harness-environment-designs/documents/",
    "/simulate/api/harness-environments/*/sources/",
    "/simulate/api/harness-source-reviews/",
    # Carries ephemeral private registry credentials on /inspect/.
    "/simulate/api/harness-image-worlds/",
    # Signed over its raw bytes and may carry committer emails; never read early.
    "/simulate/api/harness/github/webhook/",
    # A transcript import carries the raw transcript, before redaction.
    "/simulate/api/harness-environments/*/evidence-imports/",
    # Run notices carry the customer's webhook URL and context, are size-capped by the
    # route itself after the deployment is checked, and must not be buffered earlier.
    "/tracer/omega/deployments/",
    # A builder chat's guest calls carry chat text and tool results.
    "/simulate/api/harness/conversations/",
    # The fix engine's model calls and callbacks carry the agent's source and transcripts.
    "/simulate/api/agent-fix-engine/",
    # A reading or scenario-writer sandbox's model calls carry the customer's source.
    "/simulate/api/agent-reading-model/",
    # A coding agent's attempt carries the agent's source tree, refused by size before
    # the view reads it.
    "/simulate/api/agent-fix-runs/coding-agent-attempts/",
    # The recording view streams the file; do not read the multipart body here.
    "/simulate/api/alk-simulate/call-executions/*/recording/",
    # A Langfuse ingestion batch carries the raw trace input and output.
    "/api/public/ingestion",
    # A single-span ingest request carries raw span content, before PII redaction.
    "/tracer/observation-span/create_otel_span/",
    # Carries a single-use AWS Marketplace link code, read before authentication.
    "/accounts/aws-marketplace/launch-claim/",
    # Insights requests carry the customer's own trace text (see private_paths).
    *INSIGHTS_PATH_PREFIXES,
    # A bulk span create carries every span's raw content, before PII redaction.
    "/tracer/observation-span/bulk_create/",
    # A bulk trace create carries each trace's raw input, output and metadata.
    "/tracer/trace/bulk_create/",
    # An agent step's detail carries its raw port payloads and error message,
    # and is polled while the step runs.
    "/agent-playground/executions/*/nodes/",
    # A graph run's detail carries the run's input and output payloads and each
    # step's error message, nested sub-graph runs included, and is polled while
    # the run is in progress.
    "/agent-playground/graphs/*/executions/*/",
    "/tracer/instant-eval/recent/",
    # A change explanation's question and its saved copy carry filter values
    # taken from span attributes.
    "/tracer/why/explanations/",
    # A change explanation's example pair quotes two runs' transcripts.
    "/tracer/why/behaviour/",
    # Span and trace tag update routes carry user-defined tag payloads and responses.
    "/tracer/observation-span/update-tags/",
    "/tracer/trace/*/tags/",
    # Provider credential management routes carry API keys and stringified config JSON.
    "/model-hub/api-keys/",
    # Alert configuration routes carry delivery credentials (Slack and webhook
    # URLs and a PagerDuty routing key), at the root and inside a duplicate
    # definition.
    "/tracer/alerts/",
    "/tracer/user-alerts/",
    # Authentication token, password reset, and two-factor routes carry session
    # or recovery credentials in request and response bodies.
    "/accounts/token/",
    "/accounts/password-reset-confirm/",
    "/accounts/change-password/",
    "/accounts/2fa/",
    # Cloud billing webhook aliases carry signed event payloads and customer
    # billing details; exclude request and response bodies before reading.
    "/usage/webhook/",
    "/usage/v2/stripe-webhook/",
    "/usage/webhooks/stripe/",
    # Skills webhook settings: the destination URL can carry a receiver token,
    # and a create response returns the one-time signing secret.
    "/model-hub/skills/webhooks/",
    # Skills library search: request body carries typed search text and
    # response carries matching file excerpts.
    "/model-hub/skills/search/",
)
# Collection paths whose bodies are never recorded, matched as the path itself
# only: the list and query actions routed below each one are still recorded.
# Their detail routes are covered by method below (SENSITIVE_UPDATE_BODY_PATHS),
# so a detail read and every action keep their bodies.
SENSITIVE_BODY_EXACT_PATHS = (
    # A REST span create carries the span's raw input, output and metadata.
    "/tracer/observation-span/",
    # A REST trace create carries the trace's raw input, output and metadata.
    "/tracer/trace/",
)
UPDATE_METHODS = frozenset({"PUT", "PATCH"})
# Match the router's decoded path segment, including escaped '?' and '#'.
ANY_ID_SEGMENT = r"[^/.]+"
# A segment a UUID primary key accepts: 32 hex digits, with any hyphens, braces
# or "urn:"/"uuid:" prefix that uuid.UUID ignores. No action name has this shape.
UUID_ID_SEGMENT = r"(?i:(?:[{}-]|urn:|uuid:)*(?:[0-9a-f](?:[{}-]|urn:|uuid:)*){32})"


WHY_COMPARE_PATH_PATTERN = sensitive_path_pattern(WHY_COMPARE_PATH)


def sensitive_exact_path_pattern(path: str) -> re.Pattern[str]:
    """``path`` as a pattern for that path alone, never a path below it. Its
    routed forms are covered as for a prefix: with or without the trailing slash,
    with a format suffix such as ".json", and before a query."""
    stem = re.escape(path.rstrip("/"))
    return re.compile(stem + r"(?:\.[a-z0-9]+)?/?(?:[?#]|$)")


def sensitive_detail_path_pattern(collection: str, segment: str) -> re.Pattern[str]:
    """The detail path below ``collection``: one id matching the ``segment``
    pattern and nothing after it, in the routed forms an exact path has."""
    stem = "(?P<collection>" + re.escape(collection.rstrip("/")) + ")/" + segment
    return re.compile(stem + r"(?:\.[a-z0-9]+)?/?(?:[?#]|$)")


# Both as patterns: ``match`` a path, ``search`` a full URL.
SENSITIVE_BODY_PATHS = tuple(
    sensitive_path_pattern(prefix) for prefix in SENSITIVE_BODY_PATH_PREFIXES
) + tuple(sensitive_exact_path_pattern(path) for path in SENSITIVE_BODY_EXACT_PATHS)
# Detail routes whose bodies are never recorded for the listed methods only:
# (methods, pattern). A detail read keeps its own capture rules.
SENSITIVE_UPDATE_BODY_PATHS = (
    # A span update carries the span's raw input, output and metadata. A span id
    # is free text, so any segment counts; no span action takes PUT or PATCH.
    (
        UPDATE_METHODS,
        sensitive_detail_path_pattern("/tracer/observation-span/", ANY_ID_SEGMENT),
    ),
    # A trace update carries the trace's raw input, output and metadata.
    (UPDATE_METHODS, sensitive_detail_path_pattern("/tracer/trace/", UUID_ID_SEGMENT)),
)


def sensitive_body_patterns(method: str | None = None) -> tuple[re.Pattern[str], ...]:
    """The patterns that apply to a request with ``method``. An unknown method
    (``None``) gets every pattern, the method-bound ones included."""
    verb = method.upper() if method is not None else None
    return SENSITIVE_BODY_PATHS + tuple(
        pattern
        for methods, pattern in SENSITIVE_UPDATE_BODY_PATHS
        if verb is None or verb in methods
    )


def is_sensitive_body_path(path: str, method: str | None = None) -> bool:
    """Whether a ``method`` request to ``path`` must never have its body recorded.
    Without a method, a path that is sensitive for any method counts."""
    return any(pattern.match(path) for pattern in sensitive_body_patterns(method))


def recorded_path(request: HttpRequest) -> str:
    """Path for telemetry and request logs, without detail IDs on updates. A
    change comparison is its bare route, whatever its mount or format suffix."""
    if WHY_COMPARE_PATH_PATTERN.match(request.path_info):
        return WHY_COMPARE_PATH
    for methods, pattern in SENSITIVE_UPDATE_BODY_PATHS:
        if request.method in methods and (match := pattern.match(request.path_info)):
            prefix = request.META.get("SCRIPT_NAME", "").rstrip("/")
            return f"{prefix}{match['collection']}/:id/"
    return request.path


def is_skill_library_path(path: str) -> bool:
    return path.rstrip("/") == "/model-hub/skills"


def is_skill_library_search_path(path: str) -> bool:
    return path.rstrip("/") == "/model-hub/skills/search"


def is_skill_library_query(request: HttpRequest) -> bool:
    """A query on the skills collection or search route, whatever its parameter
    names: any of them may carry a private search phrase, so none is recorded."""
    path = request.path_info
    return (is_skill_library_path(path) or is_skill_library_search_path(path)) and bool(
        request.META.get("QUERY_STRING")
    )


def _is_private_search_key(key: object) -> bool:
    return any(name in str(key).lower() for name in PRIVATE_SEARCH_PARAMS)


def is_private_tool_search(request: HttpRequest) -> bool:
    """Whether this is an MCP tool call carrying a private search phrase.

    The phrase sits in the body, not the query, so its answer is private too.
    The result is kept on the request: the view may consume the body stream
    before the response is captured, and an unreadable body counts as private.
    """
    if request.path_info.rstrip("/") != MCP_TOOL_CALL_PATH:
        return False
    cached: bool | None = getattr(request, "_otel_private_tool_search", None)
    if cached is not None:
        return cached
    try:
        body = json.loads(request.body)
        params = body.get("params") if isinstance(body, dict) else None
        private = isinstance(params, dict) and any(
            _is_private_search_key(key) for key in params
        )
    except Exception:  # noqa: BLE001 - an unreadable body counts as private
        private = True
    request._otel_private_tool_search = private  # type: ignore[attr-defined]
    return private


def _safe_json(value: Any, max_size: int = DEFAULT_MAX_BODY_SIZE) -> str:
    """Safely serialize value to JSON string, truncating if needed."""
    try:
        if value is None:
            return "null"
        if isinstance(value, (str, int, float, bool)):
            s = str(value)
        elif isinstance(value, bytes):
            s = value.decode("utf-8", errors="replace")
        elif isinstance(value, dict):
            # Limit items and serialize
            truncated = dict(list(value.items())[:DEFAULT_MAX_ITEMS])
            s = json.dumps(truncated, default=str, ensure_ascii=False)
        elif isinstance(value, (list, tuple)):
            truncated = list(value[:DEFAULT_MAX_ITEMS])
            s = json.dumps(truncated, default=str, ensure_ascii=False)
        else:
            s = repr(value)

        if len(s) > max_size:
            return s[:max_size] + "...[truncated]"
        return s
    except Exception:
        return f"<{type(value).__name__}>"


def _parse_json_body(body: bytes, max_size: int = DEFAULT_MAX_BODY_SIZE) -> dict | None:
    """Parse JSON body, return None on failure."""
    try:
        if len(body) > max_size * 2:  # Allow some headroom for parsing
            return {"__truncated__": True, "__size__": len(body)}
        return json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None


def _mask_body(body: Any) -> Any:
    if isinstance(body, list):
        return [_mask_sensitive(item, 0) for item in body[:DEFAULT_MAX_ITEMS]]
    return _mask_sensitive(body)


def _exported(text: Any) -> Any:
    """text with a trace share bearer and a checkout session redacted.

    Applied before redact_token_path, so a share link written in a form
    redact_token_path also matches keeps its "[token]" placeholder.
    """
    return scrub_checkout_payload(redact_share_path(text))


def _share_redacted(value: Any) -> Any:
    """value with share bearers redacted in every nested string.

    A changed string is passed through redact_token_path too, so a share link
    keeps the "[token]" placeholder every other sink here writes. Unchanged
    containers and nontext values keep their identity.
    """
    if type(value) is str:
        safe = redact_share_path(value)
        return value if safe is value else redact_token_path(safe)
    if type(value) is dict:
        safe_map = {key: _share_redacted(item) for key, item in value.items()}
        if all(safe_map[key] is item for key, item in value.items()):
            return value
        return safe_map
    if type(value) in (list, tuple):
        safe_seq = [_share_redacted(item) for item in value]
        if all(new is old for new, old in zip(safe_seq, value, strict=True)):
            return value
        return safe_seq if type(value) is list else tuple(safe_seq)
    return value


def _redact_span_share_paths(span) -> None:
    """Rewrite span URL attributes (the instrumentor's included) naming a share
    bearer; every other attribute is left as it is. A span that exposes no
    attribute mapping (a non-recording or stand-in span) is left alone."""
    attributes = getattr(span, "attributes", None)
    if not isinstance(attributes, Mapping):
        return
    for key, value in dict(attributes).items():
        safe = _share_redacted(value)
        if safe is not value:
            span.set_attribute(key, safe)


def _mask_sensitive(data: Any, depth: int = 0) -> Any:
    """Recursively mask sensitive fields and credential URLs in captured bodies."""
    if isinstance(data, str):
        # _safe_json records at most DEFAULT_MAX_BODY_SIZE characters, so
        # nothing past that is ever kept; cutting first bounds the regex work.
        return redact_truncated_credential_urls(data, DEFAULT_MAX_BODY_SIZE)

    if isinstance(data, list):
        if depth > 3:
            return ["[TRUNCATED]"]
        return [_mask_sensitive(v, depth + 1) for v in data[:10]]

    if not isinstance(data, dict):
        return data
    if depth > 3:
        return {"__truncated__": True}

    sensitive = {
        "password",
        "token",
        "secret",
        "key",
        "auth",
        "credential",
        "api_key",
        "apikey",
        "authorization",
        "_values",
        *PRIVATE_SEARCH_PARAMS,
        "email",
        "full_name",
        "fullname",
        "environment_values",
        "credential_values",
        "webhook",
        "routing_key",
        "refresh",
    }
    masked: dict[str, Any] = {}

    for key, value in data.items():
        normalized_key = key.lower().replace("-", "_")
        if normalized_key in ("env", "environment") or any(
            s in normalized_key for s in sensitive
        ):
            masked[key] = "[REDACTED]"
        elif isinstance(value, (dict, list, str)):
            masked[key] = _mask_sensitive(value, depth + 1)
        else:
            masked[key] = value

    return masked


class OTelContextMiddleware:
    """
    Middleware that enriches OpenTelemetry spans AND structlog context.

    Captures:
    - Request body (JSON/form data)
    - Query parameters
    - Headers (safe ones only)
    - User context (id, org)
    - Response body (on errors)
    - Timing information
    """

    # Headers safe to capture
    CAPTURE_HEADERS = {
        "content-type",
        "content-length",
        "accept",
        "accept-language",
        "user-agent",
        "referer",
        "origin",
        "x-request-id",
        "x-correlation-id",
        "x-forwarded-for",
        "x-real-ip",
        "x-forwarded-proto",
    }

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]):
        self.get_response = get_response

        # Load config from Django settings
        from django.conf import settings

        self.capture_request_body = getattr(settings, "OTEL_CAPTURE_REQUEST_BODY", True)
        self.capture_response_body = getattr(
            settings, "OTEL_CAPTURE_RESPONSE_BODY", False
        )
        self.capture_response_on_error = getattr(
            settings, "OTEL_CAPTURE_RESPONSE_BODY_ON_ERROR", True
        )
        self.max_body_size = getattr(
            settings, "OTEL_MAX_BODY_SIZE", DEFAULT_MAX_BODY_SIZE
        )

    def __call__(self, request: HttpRequest) -> HttpResponse:
        request_id = ensure_request_id(request)
        with structlog.contextvars.bound_contextvars(request_id=request_id):
            return self._trace_request(request, request_id)

    def _trace_request(self, request: HttpRequest, request_id: str) -> HttpResponse:
        from opentelemetry import trace

        start_time = time.time()

        # Bind context to structlog (flows through all logs in this request).
        # Some link paths carry a token, logged as "[token]".
        structlog.contextvars.bind_contextvars(
            http_method=request.method,
            http_path=redact_token_path(_exported(recorded_path(request))),
        )

        # Set OTel span context
        set_request_context(
            request_id=request_id,
            correlation_id=request.META.get("HTTP_X_CORRELATION_ID"),
        )

        span = trace.get_current_span()

        # Capture request context in span
        if span.is_recording():
            self._capture_request(span, request)

        # Process request
        response = self.get_response(request)

        duration_ms = (time.time() - start_time) * 1000

        # Capture response context
        if span.is_recording():
            self._capture_response(span, request, response, duration_ms)

        # Bind response info to structlog
        structlog.contextvars.bind_contextvars(
            http_status=response.status_code,
            duration_ms=round(duration_ms, 2),
        )

        # Add headers for client correlation
        response["X-Request-ID"] = request_id

        return response

    def _capture_request(self, span, request: HttpRequest) -> None:
        """Capture request details in span."""
        try:
            # Route/path, with a link token in the path shown as "[token]".
            # A checkout session or share bearer is redacted too, and so are
            # the instrumentor's URL attributes.
            _redact_span_share_paths(span)
            path = redact_token_path(_exported(recorded_path(request)))
            span.set_attribute("http.route", path)
            span.set_attribute("http.target", path)
            span.set_attribute("url.path", path)
            # Without the query: it can hold a signed link token (unsubscribe
            # links). The masked parameters are recorded just below.
            url: str = redact_token_path(request.build_absolute_uri(path))
            span.set_attribute("http.url", url)
            span.set_attribute("url.full", url)

            # A file-search phrase and the excerpts it finds are private text.
            # Also overwrite URL attributes populated by HTTP instrumentation.
            file_search = is_skill_library_query(request)
            # An MCP tool call's phrase is in its body: decide now, while the body
            # can still be read, so the response check below does not depend on it.
            is_private_tool_search(request)
            if file_search:
                span.set_attribute("http.target", request.path)
                span.set_attribute("url.full", url)
                span.set_attribute("url.query", "[REDACTED]")
            # Query parameters (masked). An Insights query carries filter values,
            # split labels and topic names, so none of it is recorded.
            elif (
                path != WHY_COMPARE_PATH
                and request.GET
                and not request.path_info.startswith(QUERY_UNRECORDED_PATH_PREFIXES)
                and not is_insights_path(request.path_info)
            ):
                params = _mask_sensitive(dict(request.GET.items()))
                span.set_attribute(
                    "http.query_params", _safe_json(_share_redacted(params))
                )

            # Headers (safe ones)
            # A share page Referer loses its bearer.
            headers = _share_redacted(self._extract_headers(request))
            if headers:
                span.set_attribute("http.request.headers", _safe_json(headers))

            # Request body; the route-relative path, so a deployment mounted
            # under a script prefix is matched too.
            if (
                self.capture_request_body
                and not file_search
                and not is_sensitive_body_path(request.path_info, request.method)
                and request.body
            ):
                self._capture_request_body(span, request)

            # Client IP
            client_ip = self._get_client_ip(request)
            if client_ip:
                span.set_attribute("http.client_ip", client_ip)

        except Exception as e:
            logger.debug("otel_request_capture_error", error=str(e))

    def _capture_request_body(self, span, request: HttpRequest) -> None:
        """Capture request body based on content type."""
        content_type = request.content_type or ""

        if "application/json" in content_type:
            body = _parse_json_body(request.body, self.max_body_size)
            if body:
                span.set_attribute("http.request.body", _safe_json(_mask_body(body)))

        elif (
            "application/x-www-form-urlencoded" in content_type
            or "multipart/form-data" in content_type
        ):
            # Form data
            form_data = _mask_sensitive(dict(request.POST.items()))
            span.set_attribute("http.request.body", _safe_json(form_data))

            # Log file uploads (names only, not content)
            if request.FILES:
                files = {name: f.name for name, f in request.FILES.items()}
                span.set_attribute("http.request.files", _safe_json(files))

    def _capture_response(
        self,
        span,
        request: HttpRequest,
        response: HttpResponse,
        duration_ms: float,
    ) -> None:
        """Capture response details in span."""
        try:
            _redact_span_share_paths(span)
            span.set_attribute("http.status_code", response.status_code)
            span.set_attribute("http.duration_ms", round(duration_ms, 2))

            # Response headers
            response_headers = {}
            for h in ["content-type", "content-length"]:
                if h in response:
                    response_headers[h] = response[h]
            if response_headers:
                span.set_attribute(
                    "http.response.headers", _safe_json(response_headers)
                )

            # User context (captured here after auth middleware ran)
            self._capture_user_context(span, request)

            # Response body; a sensitive path's error can echo its request.
            # Matched on the route-relative path, as for the request body.
            is_error = response.status_code >= 400
            should_capture = (
                (
                    self.capture_response_body
                    or (is_error and self.capture_response_on_error)
                )
                and not is_sensitive_body_path(request.path_info, request.method)
                and not is_skill_library_query(request)
                and not is_private_tool_search(request)
            )

            if should_capture and hasattr(response, "content"):
                self._capture_response_body(span, response, is_error)

        except Exception as e:
            logger.debug("otel_response_capture_error", error=str(e))

    def _capture_response_body(
        self, span, response: HttpResponse, is_error: bool
    ) -> None:
        """Capture response body."""
        content_type = response.get("Content-Type", "")

        if "application/json" in content_type:
            body = _parse_json_body(response.content, self.max_body_size)
            if body:
                span.set_attribute("http.response.body", _safe_json(_mask_body(body)))
        elif is_error:
            # For errors, capture text
            try:
                text = response.content.decode("utf-8", errors="replace")[
                    : self.max_body_size
                ]
                span.set_attribute("http.response.body", text)
            except Exception:
                pass

    def _capture_user_context(self, span, request: HttpRequest) -> None:
        """Capture authenticated user context."""
        if not hasattr(request, "user") or not request.user.is_authenticated:
            return

        user = request.user

        span.set_attribute("enduser.id", str(user.id))

        # Organization context
        org_id = None
        org_name = None

        if hasattr(user, "organization_id"):
            org_id = user.organization_id
        if hasattr(user, "organization") and user.organization:
            org_id = getattr(user.organization, "id", org_id)
            org_name = getattr(user.organization, "name", None)

        if org_id:
            span.set_attribute("organization.id", str(org_id))
            # Also bind to structlog
            structlog.contextvars.bind_contextvars(organization_id=str(org_id))
        if org_name:
            span.set_attribute("organization.name", org_name)

        # Also set via helper for consistency
        set_user_context(
            user_id=user.id,
            organization_id=org_id,
            organization_name=org_name,
        )

        # Bind to structlog (account id only, never email)
        structlog.contextvars.bind_contextvars(user_id=str(user.id))

    def _extract_headers(self, request: HttpRequest) -> dict:
        """Extract safe headers from request."""
        headers = {}

        for header in self.CAPTURE_HEADERS:
            # Django converts headers to META format
            meta_key = f"HTTP_{header.upper().replace('-', '_')}"
            if meta_key in request.META:
                headers[header] = request.META[meta_key]
        if "referer" in headers:
            # The page a browser came from: its query can hold a signed link
            # token (an unsubscribe page posting its own form), and its path
            # can carry a capability-link token, as http.url can.
            referer = headers["referer"].split("?", 1)[0].split("#", 1)[0]
            headers["referer"] = redact_token_path(referer)

        # Direct META keys
        if "CONTENT_TYPE" in request.META:
            headers["content-type"] = request.META["CONTENT_TYPE"]
        if "CONTENT_LENGTH" in request.META:
            headers["content-length"] = request.META["CONTENT_LENGTH"]

        return headers

    def _get_client_ip(self, request: HttpRequest) -> str:
        return str(get_client_ip(request)[0])


__all__ = ["OTelContextMiddleware", "recorded_path"]
