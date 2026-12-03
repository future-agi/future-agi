"""
Custom structlog processors for context injection.

Following internal structured logging conventions with
OpenTelemetry log-trace correlation best practices.

References:
    - OTel Logs Data Model: https://opentelemetry.io/docs/specs/otel/logs/data-model/
"""

import logging
import os
import sys
import threading

from opentelemetry import trace

from .error_fields import format_exception_without_messages

# Cache service name to avoid repeated env lookups
_cached_service_name: str | None = None


def _get_service_name() -> str:
    """Get cached service name for log entries."""
    global _cached_service_name
    if _cached_service_name is None:
        _cached_service_name = os.getenv("OTEL_SERVICE_NAME", "futureagi-backend")
    return _cached_service_name


def add_pid_and_tid(logger, method_name: str, event_dict: dict) -> dict:
    """
    Add process ID and thread ID to log entries.

    Useful for debugging multi-process and multi-threaded issues
    (e.g., Celery workers, gunicorn).
    """
    event_dict["pid"] = os.getpid()
    event_dict["tid"] = threading.get_ident()
    return event_dict


_cached_region: str | None = None

SAML_SECURITY_ALLOWED_KEYS = frozenset(
    {
        "event",
        "logger",
        "level",
        "timestamp",
        "pid",
        "tid",
        "region",
        "attempt_id",
        "org_id",
        "idp_id",
        "user_id",
        "token_id",
        "reason",
        "detail",
        "exc_type",
        "transport",
        "consumer",
        "stage",
        "candidate_count",
        "pending_cookies",
        "bound_org_id",
        "requested_org_id",
        "requested_workspace_id",
        "requested_resource",
        "actor_id",
        "row_id",
        "target_id",
        "method",
        "changed_fields",
        "generation",
        "otel_trace_id",
        "otel_span_id",
    }
)


def _is_saml_dependency_logger(name: str) -> bool:
    return (
        name == "saml2"
        or name.startswith("saml2.")
        or name == "xmlschema"
        or name.startswith("xmlschema.")
    )


def scrub_saml_event(logger, method_name: str, event_dict: dict) -> dict:
    """Keep SAML diagnostics useful without allowing protocol data to escape."""

    del logger, method_name
    name = str(event_dict.get("logger", ""))
    if name == "saml2_auth.security":
        scrubbed = {
            key: str(value)[:128]
            for key, value in event_dict.items()
            if key in SAML_SECURITY_ALLOWED_KEYS
        }
        for meta_key in ("_record", "_from_structlog"):
            if meta_key in event_dict:
                scrubbed[meta_key] = event_dict[meta_key]
        return scrubbed
    if not _is_saml_dependency_logger(name):
        return event_dict

    event = str(event_dict.get("event", ""))
    dep_message_class = "".join(
        character for character in event if character.isalnum()
    )[:24]
    scrubbed = {
        "event": "saml_dependency_event",
        "logger": name,
        "level": event_dict.get("level", ""),
        "timestamp": event_dict.get("timestamp", ""),
        "dep_message_class": dep_message_class,
        "pid": event_dict.get("pid", ""),
        "tid": event_dict.get("tid", ""),
        "region": event_dict.get("region", ""),
    }
    for meta_key in ("_record", "_from_structlog"):
        if meta_key in event_dict:
            scrubbed[meta_key] = event_dict[meta_key]
    return scrubbed


class SamlDependencyRedactFilter(logging.Filter):
    """Remove SAML dependency messages before a handler can render them."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if record.exc_info and record.exc_info[0] is not None:
            dep_class = record.exc_info[0].__name__
        else:
            dep_class = "".join(
                character for character in message if character.isalnum()
            )[:24]
        record.msg = "saml dependency event"
        record.args = ()
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        record.saml_dep_class = dep_class
        return True


# Personal fields that never belong in a log line. user_id stays: it links a
# line to an account without carrying the person's details.
PERSONAL_LOG_KEYS = frozenset({"user_email", "email", "ip", "client_ip", "remote_addr"})
# Any key with this suffix (operator_email, target_email, ...) is dropped too.
PERSONAL_LOG_KEY_SUFFIX = "_email"


def _is_personal_key(key) -> bool:
    if key in PERSONAL_LOG_KEYS:
        return True
    return isinstance(key, str) and key.endswith(PERSONAL_LOG_KEY_SUFFIX)


def drop_personal_fields(logger, method_name: str, event_dict: dict) -> dict:
    """Remove personal fields, wherever they were bound or passed.

    The last step before rendering, so context bound by any library or call
    site is covered. Values in the message text itself are not visible here
    and must be kept out at the call site.
    """
    for key in [key for key in event_dict if _is_personal_key(key)]:
        del event_dict[key]
    return event_dict


# Loggers whose exception is rendered as frames and class names only, without
# the error text. Each logs an exception raised elsewhere, and that text can
# carry personal data (an address in a mail or database error):
# - "temporalio": the Temporal SDK's failed-activity lines; this entry also
#   covers its child loggers (temporalio.activity, temporalio.worker, ...).
# - "django.request": Django's "Internal Server Error: ..." lines.
# - "django_structlog.middlewares.request": django-structlog's request_failed.
# The two request loggers match by exact name only. Every other logger keeps
# the standard rendering, with the error text.
MESSAGE_FREE_EXCEPTION_LOGGERS = frozenset(
    {"temporalio", "django.request", "django_structlog.middlewares.request"}
)
# Child loggers of the "temporalio" entry only, as listed above.
MESSAGE_FREE_EXCEPTION_LOGGER_PREFIXES = ("temporalio.",)


def _renders_exception_without_messages(name: object) -> bool:
    if not isinstance(name, str):
        return False
    if name in MESSAGE_FREE_EXCEPTION_LOGGERS:
        return True
    return name.startswith(MESSAGE_FREE_EXCEPTION_LOGGER_PREFIXES)


def _source_logger_name(logger, event_dict: dict) -> object:
    # A stdlib record carries its logger's name; a structlog event is handed
    # the stdlib logger it will be written to.
    record = event_dict.get("_record")
    if record is not None:
        return getattr(record, "name", None)
    return getattr(logger, "name", None)


def render_exc_info_without_messages(
    logger, method_name: str, event_dict: dict
) -> dict:
    """Render the exception of the loggers above as frames and class names.

    For MESSAGE_FREE_EXCEPTION_LOGGERS only, in both the stdlib and the
    structlog chain. Runs before format_exc_info, which renders the exception
    of every other record as before.
    """
    del method_name
    if not _renders_exception_without_messages(_source_logger_name(logger, event_dict)):
        return event_dict
    exc_info = event_dict.pop("exc_info", None)
    if exc_info is True:
        exc_info = sys.exc_info()
    if exc_info:
        rendered = format_exception_without_messages(exc_info)
        if rendered:
            event_dict["exception"] = rendered
    return event_dict


def add_region_context(logger, method_name: str, event_dict: dict) -> dict:
    """Add deployment region to log entries for multi-region filtering."""
    global _cached_region
    if _cached_region is None:
        _cached_region = os.getenv("REGION", "us")
    event_dict["region"] = _cached_region
    return event_dict


def add_otel_context(logger, method_name: str, event_dict: dict) -> dict:
    """
    Inject OpenTelemetry trace context into log entries for log-trace correlation.

    This enables correlation between logs and distributed traces in observability
    tools supporting OpenTelemetry trace context.

    Adds the following fields (compatible with most backends):
        - trace_id: 32-character hex string (W3C format)
        - span_id: 16-character hex string
        - trace_flags: Trace flags (01 = sampled)
        - service.name: Service name for filtering
        - otel.trace_id: Duplicate for backends expecting this format
        - otel.span_id: Duplicate for backends expecting this format

    The LoggingInstrumentor also injects otelTraceID/otelSpanID into stdlib
    log records - this processor reads those for stdlib logs routed through structlog.
    """
    try:
        span = trace.get_current_span()
        span_context = span.get_span_context() if span else None

        if span_context and span_context.is_valid:
            # W3C trace context format (32-char hex trace ID, 16-char hex span ID)
            trace_id = format(span_context.trace_id, "032x")
            span_id = format(span_context.span_id, "016x")
            trace_flags = format(span_context.trace_flags, "02x")

            # Standard field names (used by most backends)
            event_dict["trace_id"] = trace_id
            event_dict["span_id"] = span_id
            event_dict["trace_flags"] = trace_flags

            # OpenTelemetry-prefixed fields (alternate casing for backend compatibility)
            event_dict["traceID"] = trace_id
            event_dict["spanID"] = span_id

            # Service context (critical for multi-service correlation)
            event_dict["service.name"] = _get_service_name()

            # Check if trace is sampled (useful for debugging sampling issues)
            is_sampled = span_context.trace_flags & trace.TraceFlags.SAMPLED
            event_dict["trace_sampled"] = bool(is_sampled)

    except Exception:
        pass  # Don't break logging if OTEL fails

    return event_dict


def add_otel_context_from_record(logger, method_name: str, event_dict: dict) -> dict:
    """
    Extract OpenTelemetry context from stdlib LogRecord attributes.

    The OpenTelemetry LoggingInstrumentor injects trace context into LogRecords
    as otelTraceID, otelSpanID, otelServiceName. This processor reads those
    for stdlib logs that go through structlog's ProcessorFormatter.

    Use this in foreign_pre_chain for stdlib logger integration.
    """
    try:
        # Get the LogRecord if available (from stdlib logging integration)
        record: logging.LogRecord | None = event_dict.get("_record")

        if record:
            # Read OTel-injected attributes from LogRecord
            otel_trace_id = getattr(record, "otelTraceID", None)
            otel_span_id = getattr(record, "otelSpanID", None)
            otel_service = getattr(record, "otelServiceName", None)

            # Only add if not already present (avoid overwriting)
            if otel_trace_id and otel_trace_id != "0" and "trace_id" not in event_dict:
                event_dict["trace_id"] = otel_trace_id
                event_dict["traceID"] = otel_trace_id

            if otel_span_id and otel_span_id != "0" and "span_id" not in event_dict:
                event_dict["span_id"] = otel_span_id
                event_dict["spanID"] = otel_span_id

            if otel_service and "service.name" not in event_dict:
                event_dict["service.name"] = otel_service

    except Exception:
        pass  # Don't break logging if extraction fails

    # Always call the main otel context function to get current span context
    # This handles structlog loggers that don't have a LogRecord
    return add_otel_context(logger, method_name, event_dict)
