"""
Span naming utilities for better trace readability.

Makes traces human-friendly by using descriptive span names like:
- "POST /api/v1/experiments/ → ExperimentViewSet.create" (instead of just "POST")
- "SELECT experiments_experiment" (instead of just "SELECT")
- "RunExperimentWorkflow.run" (for Temporal workflows)

Usage:
    # Applied automatically when using instrument_for_django()
    # Or manually:
    from tfc.telemetry.naming import django_request_hook, django_response_hook
    instrument_django(request_hook=django_request_hook, response_hook=django_response_hook)
"""

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Optional

from django.core.exceptions import SuspiciousOperation

from tfc.utils.path_redaction import redact_token_path

from .middleware import recorded_path

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse
    from opentelemetry.trace import Span


# =============================================================================
# Django HTTP Span Naming
# =============================================================================


def _recorded_url(request: "HttpRequest", path: str) -> str:
    """Return the redacted absolute URL for ``path``, falling back to ``path``.

    Falls back to ``path`` when Django cannot derive a host (for example
    ``DisallowedHost``) so ``http.url`` and ``url.full`` are still overwritten
    before an early error response exports the span.
    """
    try:
        raw_url: object = request.build_absolute_uri(path)
    except (SuspiciousOperation, ValueError, AttributeError, TypeError):
        return path
    return redact_token_path(raw_url) if isinstance(raw_url, str) else path


def _scrub_library_url(span: "Span", request: "HttpRequest") -> None:
    from .middleware import is_skill_library_path, is_skill_library_search_path

    # Match the collection and its search before parsing the query or validating
    # the Host. CORS and readiness can finish the request before context enrichment.
    path = request.path_info
    library = is_skill_library_path(path) or is_skill_library_search_path(path)
    if library and request.META.get("QUERY_STRING"):
        for attribute in ("http.target", "http.url", "url.full"):
            span.set_attribute(attribute, request.path)
        span.set_attribute("url.query", "[REDACTED]")


def _exported_text(text: str) -> str:
    """text with a checkout session or share bearer redacted.

    redact_token_path runs again after the share redaction, so a share link
    keeps its "[token]" placeholder.
    """
    # Imported on use: this module loads before Django is set up.
    from tfc.logging.checkout import scrub_checkout_payload
    from tfc.logging.share_paths import redact_share_path

    return redact_token_path(scrub_checkout_payload(redact_share_path(text)))


_URL_ATTRIBUTES = ("http.url", "url.full", "url.path")


def _redact_url_attributes(span: "Span") -> None:
    """Redact share bearers and clear raw ``url.query`` on span URL attributes.

    A request answered before OTelContextMiddleware (a CORS preflight, the
    origin check, schema readiness) keeps these as the instrumentor set them.
    Under OTel HTTP stable semconv, ``DjangoInstrumentor`` can also emit a raw
    ``url.query`` attribute containing callback query parameters.
    """
    from tfc.logging.share_paths import redact_share_path

    attributes = getattr(span, "attributes", None)
    if not isinstance(attributes, Mapping):
        return
    for key in _URL_ATTRIBUTES:
        value = attributes.get(key)
        safe = redact_share_path(value)
        if safe is not value:
            # A share link keeps redact_token_path's "[token]" placeholder.
            span.set_attribute(key, redact_token_path(safe))
    if "url.query" in attributes:
        span.set_attribute("url.query", "")


def django_request_hook(span: "Span", request: "HttpRequest") -> None:
    """
    Hook called at the start of each Django request.

    Sets initial span attributes. The span name will be updated in response_hook
    once we have access to the resolved view.
    """
    if not span.is_recording():
        return

    try:
        # Overwrite request path and URL attributes set by OTel's Django
        # middleware before any middleware can answer early (for example CORS
        # preflight or schema-readiness 503). A link token in the path is
        # shown as "[token]".
        path = redact_token_path(recorded_path(request))
        # A checkout session or share bearer in the path is redacted too.
        path = _exported_text(path)
        url = _recorded_url(request, path)
        span.set_attribute("http.target", path)
        span.set_attribute("http.url", url)
        span.set_attribute("url.path", path)
        span.set_attribute("url.full", url)
        _redact_url_attributes(span)

        from .redaction import capture_span_values

        # Keep values until the outer instrumentor ends this span, even after
        # the logging middleware resets its scope and these URLs are scrubbed.
        capture_span_values(span, request)

        _scrub_library_url(span, request)

        # Add query string if present (masked)
        if request.GET:
            # Just indicate query params exist, don't log values here
            span.set_attribute("http.query_params_count", len(request.GET))

    except Exception:
        pass  # Don't fail the request if hook fails


def django_response_hook(
    span: "Span",
    request: "HttpRequest",
    response: "HttpResponse",
) -> None:
    """
    Hook called at the end of each Django request.

    Updates the span name to include the view name for better readability.
    Examples:
    - "POST /api/v1/experiments/ → ExperimentViewSet.create"
    - "GET /api/v1/users/me/ → UserViewSet.me"
    - "GET /health/ → health_check"
    """
    if not span.is_recording():
        return

    try:
        # Also protect the final span if instrumentation reapplies HTTP attributes.
        _scrub_library_url(span, request)
        # Get the resolved view name
        view_name = _get_view_name(request)

        if view_name:
            # Update span name to be more descriptive
            method = request.method or "HTTP"
            # Before truncating, so no part of a link token is kept.
            path = redact_token_path(recorded_path(request))
            # Nor of a checkout session or share bearer.
            path = _exported_text(path)

            # Truncate long paths
            if len(path) > 50:
                path = path[:47] + "..."

            # Format: "POST /api/v1/experiments/ → ExperimentViewSet.create"
            span.update_name(f"{method} {path} → {view_name}")

            # Also set as attribute for searching
            span.set_attribute("http.view_name", view_name)

        # Add response info
        span.set_attribute("http.status_code", response.status_code)

        # Add user info if authenticated (after auth middleware)
        if hasattr(request, "user") and request.user.is_authenticated:
            span.set_attribute("enduser.id", str(request.user.id))

        _redact_url_attributes(span)
        # A library query keeps the "[REDACTED]" marker OTelContextMiddleware
        # records, not the empty url.query left by the redaction above.
        _scrub_library_url(span, request)

    except Exception:
        pass  # Don't fail the request if hook fails


def _get_view_name(request: "HttpRequest") -> Optional[str]:
    """
    Extract a human-readable view name from the request.

    Returns names like:
    - "ExperimentViewSet.create" (for DRF viewsets)
    - "UserViewSet.list" (for DRF viewsets)
    - "health_check" (for function-based views)
    - "MyView.get" (for class-based views)
    """
    # Try resolver_match first (set by Django URL routing)
    if hasattr(request, "resolver_match") and request.resolver_match:
        match = request.resolver_match

        # Get view name from resolver
        view_name = match.view_name
        if view_name:
            # Clean up DRF-style names like "experiment-list" → "experiment.list"
            view_name = view_name.replace("-", ".")

        # Try to get the actual view class/function name
        func = match.func

        # Handle DRF ViewSets (most common case)
        if hasattr(func, "cls"):
            cls = func.cls
            cls_name = cls.__name__

            # Get the action name (create, list, retrieve, etc.)
            if hasattr(func, "actions"):
                # For ViewSets, actions maps HTTP methods to action names
                method = request.method.lower() if request.method else "get"
                action = func.actions.get(method, method)
                return f"{cls_name}.{action}"

            return cls_name

        # Handle class-based views
        if hasattr(func, "view_class"):
            cls_name = func.view_class.__name__
            method = request.method.lower() if request.method else "get"
            return f"{cls_name}.{method}"

        # Handle function-based views
        if hasattr(func, "__name__"):
            return func.__name__

        # Fall back to URL name
        if view_name:
            return view_name

    return None


# =============================================================================
# Database Span Naming
# =============================================================================


def get_db_span_name(query: str, operation: Optional[str] = None) -> str:
    """
    Create a descriptive span name for database queries.

    Examples:
    - "SELECT experiments_experiment" (instead of just "SELECT")
    - "INSERT accounts_user"
    - "UPDATE tracer_trace"
    """
    if not query:
        return operation or "DB"

    query_upper = query.strip().upper()

    # Extract operation
    if not operation:
        for op in ["SELECT", "INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "ALTER"]:
            if query_upper.startswith(op):
                operation = op
                break
        else:
            operation = "QUERY"

    # Extract table name
    table_name = _extract_table_name(query)

    if table_name:
        return f"{operation} {table_name}"
    return operation


def _extract_table_name(query: str) -> Optional[str]:
    """Extract the main table name from a SQL query."""
    query = query.strip()

    # Patterns for different query types
    patterns = [
        # SELECT ... FROM table_name
        r"FROM\s+[\"']?(\w+)[\"']?",
        # INSERT INTO table_name
        r"INSERT\s+INTO\s+[\"']?(\w+)[\"']?",
        # UPDATE table_name
        r"UPDATE\s+[\"']?(\w+)[\"']?",
        # DELETE FROM table_name
        r"DELETE\s+FROM\s+[\"']?(\w+)[\"']?",
    ]

    for pattern in patterns:
        match = re.search(pattern, query, re.IGNORECASE)
        if match:
            return match.group(1)

    return None


# =============================================================================
# Temporal Span Naming
# =============================================================================


def get_workflow_span_name(workflow_type: str, workflow_id: str) -> str:
    """
    Create a descriptive span name for Temporal workflows.

    Example: "RunExperimentWorkflow [exp-123]"
    """
    # Clean up workflow type name
    if "." in workflow_type:
        workflow_type = workflow_type.split(".")[-1]

    # Truncate long workflow IDs
    if len(workflow_id) > 20:
        workflow_id = workflow_id[:17] + "..."

    return f"{workflow_type} [{workflow_id}]"


def get_activity_span_name(activity_type: str) -> str:
    """
    Create a descriptive span name for Temporal activities.

    Example: "run_single_datapoint"
    """
    # Clean up activity type name
    if "." in activity_type:
        activity_type = activity_type.split(".")[-1]

    return activity_type


# =============================================================================
# HTTP Client Span Naming
# =============================================================================


def get_http_client_span_name(method: str, url: str) -> str:
    """
    Create a descriptive span name for outgoing HTTP requests.

    Examples:
    - "POST api.openai.com/v1/chat/completions"
    - "GET api.anthropic.com/v1/messages"
    """
    try:
        from urllib.parse import urlsplit

        from tfc.utils.redaction import redact_http_client_url_for_current_scope

        sanitized = redact_http_client_url_for_current_scope(url)
        parsed = urlsplit(sanitized)
        host = parsed.netloc.rpartition("@")[2] or "unknown"
        path = parsed.path or "/"

        # Truncate long paths
        if len(path) > 40:
            path = path[:37] + "..."

        # Remove common prefixes for cleaner names
        host = host.removeprefix("www.")

        return f"{method} {host}{path}"
    except Exception:
        return f"{method} HTTP"


# =============================================================================
# Utility Functions
# =============================================================================


def sanitize_span_name(name: str, max_length: int = 100) -> str:
    """
    Sanitize and truncate a span name.

    - Removes newlines and excessive whitespace
    - Truncates to max_length
    - Ensures it's a valid string
    """
    if not name:
        return "unknown"

    # Clean up whitespace
    name = " ".join(name.split())

    # Truncate
    if len(name) > max_length:
        name = name[: max_length - 3] + "..."

    return name


__all__ = [
    "django_request_hook",
    "django_response_hook",
    "get_db_span_name",
    "get_workflow_span_name",
    "get_activity_span_name",
    "get_http_client_span_name",
    "sanitize_span_name",
]
