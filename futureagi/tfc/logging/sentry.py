"""
Centralized Sentry configuration for all backend components.

Render logs for local handlers; let the SDK logging integration capture issues.

Usage:
    from tfc.logging.sentry import init_sentry

    # In Django settings.py
    init_sentry(component="django")

    # In celery.py
    init_sentry(component="celery")

    # In Temporal worker startup
    init_sentry(component="temporal", tags={"queue": "tasks_l"})
"""

import hashlib
import json
import logging
import os
import re
import weakref
from collections.abc import Callable
from datetime import datetime
from enum import Enum
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import unquote

from tfc.utils.path_redaction import redact_token_path

from .checkout import (
    find_checkout_values,
    scrub_checkout_event,
    scrub_checkout_payload,
)
from .credential_scrub import (
    _scrub_text_excluding as _mask_credentials_excluding,
)
from .credential_scrub import (
    scrub_text as _mask_credentials,
)
from .share_paths import redact_share_payload
from .ws_privacy import install_websocket_redaction, sanitize_websocket_text


def _sanitize_text(value: str) -> str:
    # Kept text still masks credential-shaped values while preserving ordinary
    # English uses of "bearer" checked by ``_has_bearer_value``.
    sanitized = redact_token_path(sanitize_websocket_text(value))
    if _has_bearer_value(sanitized.lower()):
        return cast(str, _mask_credentials(sanitized))
    return cast(str, _mask_credentials_excluding(sanitized, ("bearer-token",)))


if TYPE_CHECKING:
    from sentry_sdk.types import Event, Hint
    from structlog.typing import EventDict, Processor

# Environment detection
ENV_TYPE = os.getenv("ENV_TYPE", "local")
IS_PRODUCTION = ENV_TYPE in ("prod", "production")
IS_STAGING = ENV_TYPE == "staging"

# Sentry is enabled in staging/prod by default. An explicit SENTRY_ENABLED env
# var (also read by settings.py) always wins so the two never diverge.
_sentry_enabled_override = os.getenv("SENTRY_ENABLED")
if _sentry_enabled_override not in (None, ""):
    SENTRY_ENABLED = _sentry_enabled_override.lower() == "true"
else:
    SENTRY_ENABLED = ENV_TYPE in ("staging", "prod", "production")
SENTRY_DSN = os.getenv("SENTRY_DSN")


def _resolve_sentry_debug() -> bool:
    """Return True only when SDK debug logging is explicitly opted in."""
    return os.getenv("SENTRY_DEBUG", "").strip().lower() == "true"


SENTRY_DEBUG = _resolve_sentry_debug()

# Noise control
# Loggers whose records must NEVER become Sentry issues. These are pure
# infrastructure/SDK loggers that emit ERROR records for transient, expected
# conditions (e.g. the OTel exporter failing to reach its collector). Left
# unchecked, a single unreachable collector produced tens of millions of
# identical events. Real application exceptions never originate here.
#
# NOTE: Sentry's LoggingIntegration patches logging.Logger.callHandlers, so a
# logger's `propagate=False`/`level` in Django's LOGGING dict does NOT stop it
# from becoming an event. ignore_logger() (below) and the before_send logger
# checks are the only reliable levers. ignore_logger() also discards the
# record's breadcrumb, so loggers whose records are still useful context
# (EXPECTED_OUTCOME_LOGGERS) are dropped in before_send only.
NOISY_LOGGER_PREFIXES = (
    "opentelemetry",  # OTLP exporter/instrumentation export failures
    "saml2",
    "xmlschema",
)

# Exact names of third-party loggers that report an outcome our code handles at
# ERROR. before_send drops every event built from a record of one of these
# loggers, whatever its message; child and similarly named loggers, and
# exceptions captured directly, are kept. The record stays a breadcrumb, so it
# is still context on any genuine event captured later in the same scope.
EXPECTED_OUTCOME_LOGGERS = frozenset(
    {
        # Django answers a request with an invalid Host header with 400 and logs
        # it here at ERROR. That is scanner/bot traffic, not a fault. The other
        # django.security.* loggers (SuspiciousOperation, SuspiciousFileOperation,
        # RequestDataTooBig, csrf, ...) stay captured.
        "django.security.DisallowedHost",
    }
)

# The PostHog SDK logs a batch it drops after its own retries on its "posthog"
# logger at ERROR ("error uploading: %s"), from a background consumer thread.
# The client's on_error callback (analytics.posthog_util) logs each drop as a
# structured warning, so before_send drops only this record and backoff's
# give-up record for the same batch (below); both stay breadcrumbs. Other records on the "posthog" logger (e.g. feature-flag errors,
# should flags be adopted) and its child loggers remain issues.
_POSTHOG_SDK_LOGGER = "posthog"
_POSTHOG_UPLOAD_MESSAGE = "error uploading"
# The SDK sends each batch through a backoff-wrapped "send_request" function.
# When backoff gives up (retries exhausted or a fatal 4xx) it logs "Giving up
# send_request(...)" at ERROR on the "backoff" logger, just before the record
# above. Only that target is dropped; other libraries' give-ups stay issues.
_BACKOFF_LOGGER = "backoff"
_BACKOFF_GIVEUP_MESSAGE = "Giving up "
_POSTHOG_SEND_TARGET = "send_request"

# Exact logger names handed to sentry_sdk.integrations.logging.ignore_logger.
# Children are covered by the before_send prefix check as a backstop.
IGNORED_LOGGERS = (
    "opentelemetry",
    "opentelemetry.sdk.metrics._internal.export",
    "opentelemetry.sdk.trace.export",
    "opentelemetry.exporter.otlp.proto.grpc.exporter",
    "opentelemetry.exporter.otlp.proto.http.metric_exporter",
    "opentelemetry.exporter.otlp.proto.http.trace_exporter",
    "opentelemetry.exporter.otlp.proto.http._log_exporter",
    "saml2",
    "saml2.*",
    "xmlschema",
    "xmlschema.*",
)

# Suppress only log-only outcomes explicitly classified by their owning code.
# Exception events (including downstream 4xx and disconnects) are never classified
# from a generic exception name, status code, or message substring.
EXPECTED_LOG_OUTCOMES = frozenset(
    {
        (
            "ee.agenthub.explanation_agent.exp_agent",
            "explanation_summary_skipped",
            "insufficient_samples",
        ),
    }
)

# Keys whose values must be redacted before leaving the process. Matched
# case-insensitively as substrings against header/cookie/body/extra keys.
SENSITIVE_KEY_SUBSTRINGS = (
    "authorization",
    "cookie",
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "x-api-key",
    "access_key",
    "private_key",
    "vapi_public_key",
    "public_api_key",
    "csrf",
    # Form fields (SAMLResponse, RelayState) and the ACS view's locals for them.
    "samlresponse",
    "saml_response",
    "relaystate",
    "relay_state",
    "fai_saml_b",
    "candidate",
    # The AgentCC gateway header that carries an org's own provider key, such
    # as its TypeSafe key on a Jev eval (ee/jev/client.py). The scrubber below
    # matches whole names only, so it is listed in full.
    "x-agentcc-provider-key",
    # A rerun's changed credential values, and an agent version check's.
    "environment_values",
    "credential_values",
    # Monitor delivery credentials, listed in full for the whole-name scrubber.
    "webhook_url",
    "slack_webhook_url",
    "pagerduty_routing_key",
    "routing_key",
    # A saved provider key's hint (agentcc/services/provider_key_hint.py): the
    # reserved extra_config keys and the field name an Owner or Admin reads
    # (listed in full for the whole-name scrubber below).
    "key_hint",
    "_api_key_hint",
    "_key_hint",
)
# Names whose value is a map of values a user supplied for code to read, such
# as an agent's environment. MCP usage records apply the same rule
# (mcp_server.usage_helpers).
VALUE_MAP_NAMES = frozenset({"env", "environment"})


def is_value_map_key(key: object) -> bool:
    """Whether ``key`` names a map of user-supplied values: ``env``,
    ``environment`` or any ``*_values`` name, ignoring case and hyphens."""
    name = str(key).lower().replace("-", "_")
    return name in VALUE_MAP_NAMES or name.endswith("_values")


# LiteLLM caches by the full credential document, not by a digest. These
# aliases can hold a string or a tuple, neither of which has fields to scrub.
_CREDENTIAL_ALIASES = {
    "cache_credentials",
    "credential_cache_key",
    "resolved_cache_key",
}
_VERTEX_MODULE = "litellm.llms.vertex_ai.vertex_llm_base"
_VERTEX_LOAD_MESSAGE = (
    "Failed to load vertex credentials. Check to see if credentials "
    "containing partial/invalid information. Error: "
)
_VERTEX_SAFE_MESSAGE = "Vertex credential loading failed"
_REDACTED = "[Filtered]"

# Request paths whose body carries an MCP server's or a connector's secret in
# clear: the MCP credential vault's create and rotate, the catalogue add and
# the connection probe. The secret travels under names (``value``,
# ``credential``, ``auth``) the key scrubber above cannot tell from ordinary
# ones, so a report of such a request carries neither its body nor any frame's
# local variables. Matched as substrings of the request URL, as the telemetry
# paths are.
MCP_SECRET_PATH_MARKERS = (
    "/agentcc/mcp/credentials/",
    "/agentcc/connectors/apps/",
    "/agentcc/mcp/probe/",
)

# Exact names (case-insensitive) that hold an MCP or connector secret, or a
# raw gateway key, in clear in the app's own agentcc code: the vault's
# ``value`` (its writes and the push's assembly), the catalogue add's
# ``credential``, and a new gateway key as ``raw_key`` and as ``key`` in the
# gateway's answer to its create (auth_bridge.provision_key, which the API
# keys page and the Omega EE agent key mint both call), nested in a dict as
# well. Redacted in the variables of agentcc frames only, wherever the request
# came from (a push runs from many routes and from tasks); elsewhere these are
# ordinary names.
AGENTCC_SECRET_NAMES = frozenset(
    {"value", "credential", "credentials", "raw_key", "key"}
)
_AGENTCC_MODULE_PREFIX = "agentcc."


def _default_sample_rate(
    env_var: str,
    *,
    is_production: bool,
    is_staging: bool,
    prod_default: str,
    staging_default: str,
    local_default: str = "1.0",
) -> float:
    raw = os.getenv(env_var)
    if raw is not None and raw != "":
        return float(raw)
    if is_production:
        return float(prod_default)
    if is_staging:
        return float(staging_default)
    return float(local_default)


# Sample rates - configurable via env, bounded in staging and production to avoid
# unnecessary tracing/profiling overhead.
TRACES_SAMPLE_RATE = _default_sample_rate(
    "SENTRY_TRACES_SAMPLE_RATE",
    is_production=IS_PRODUCTION,
    is_staging=IS_STAGING,
    prod_default="0.1",
    staging_default="0.1",
)
PROFILES_SAMPLE_RATE = _default_sample_rate(
    "SENTRY_PROFILES_SAMPLE_RATE",
    is_production=IS_PRODUCTION,
    is_staging=IS_STAGING,
    prod_default="0.1",
    staging_default="0.05",
)

_initialized_components: set = set()
_feed_django_client_ref = None


# The SDK caps serialized strings at this size too. Hooks may also be called
# before serialization, so check sizes before scanning, copying or decoding.
_MAX_TEXT = 8192
_MAX_ITEMS = 128
_MAX_FRAMES = 512
_HTTP_METHODS = frozenset({"GET", "POST", "PATCH", "PUT", "DELETE", "HEAD", "OPTIONS"})
_INGESTION_FRAMES = (
    ("tracer.utils.trace_ingestion", "bulk_create_observation_span_task"),
    ("tracer.utils.otel", "bulk_convert_otel_spans_to_observation_spans"),
)
_HEADER_MEDIA_TYPES = frozenset(
    {
        "application/json",
        "application/x-protobuf",
        "application/grpc",
        "text/html",
        "text/plain",
        "*/*",
    }
)
_SPAN_STATUSES = frozenset(
    "ok cancelled unknown_error invalid_argument deadline_exceeded not_found "
    "already_exists permission_denied resource_exhausted failed_precondition aborted "
    "out_of_range unimplemented internal_error unavailable data_loss "
    "unauthenticated".split()
)
_USAGE_FIELDS = frozenset(
    {
        "input_tokens",
        "output_tokens",
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "max_tokens",
        "token_count",
    }
)
# Hosted-harness failure correlation (simulate.services.harness_failure_attribution).
# Copied, not imported, to keep this module free of app imports;
# simulate/tests/test_harness_failure_attribution.py pins them to the source.
# Validated by key and exact format across events (never free text);
# _diagnostic_fields / structlog records still drop correlation IDs.
_HARNESS_ATTRIBUTIONS = frozenset(
    {"outside_scope", "user_actionable", "platform_internal"}
)
_HARNESS_PUBLIC_CODES = frozenset(
    "agent_crashed_on_start agent_postgres_role_missing "
    "chat_ingress_unsupported compose_unsupported "
    "credentials_missing credentials_rejected cua_endpoint_auth_failed "
    "cua_endpoint_protocol_error cua_endpoint_timeout cua_endpoint_unreachable "
    "dependency_exited dependency_install_failed design_unfinished "
    "service_schema_change_refused "
    "design_waiting egress_blocked endpoint_key_refused entrypoint_ambiguous "
    "env_var_missing "
    "internal_error language_unsupported lockfile_out_of_sync "
    "provider_endpoint_invalid python_extra_missing python_version_unsupported "
    "question_unanswered secret_in_repo source_folder_unusable "
    "source_schema_unsupported source_unreachable surface_mismatch "
    "tool_not_bound voice_transport_unsupported world_seed_failed".split()
)
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_INCIDENT_REF = re.compile(r"HX-[0-9A-HJKMNP-TV-Z]{8}")
_EXIT_CODE = re.compile(r"none|0|-?[1-9][0-9]{0,2}")
_USAGE_ASSIGNMENT = r"(?<![\w.-])(?:" + "|".join(sorted(_USAGE_FIELDS)) + r")="
_USAGE_COUNT = re.compile(_USAGE_ASSIGNMENT + r"[0-9]{1,18}(?=$|[ )])")
# Match every percent sign so unsupported directives cannot shift argument indices.
_LOG_DIRECTIVE = re.compile(_USAGE_ASSIGNMENT + r"%d(?=$|[ )])|%[sd]|%")
_SENSITIVE_NAMES = (*SENSITIVE_KEY_SUBSTRINGS, *_CREDENTIAL_ALIASES)
_SENSITIVE_TEXT = (*_SENSITIVE_NAMES, "credential", "<saml:", "<samlp:")
# A Bearer scheme value carries no sensitive name of its own ("Bearer abc123",
# a `"bearer": "x"` key, a header tuple's repr, a URL- or form-encoded
# `Bearer%20x` / `Bearer+x`). The lookahead captures the separator and the run
# after it without consuming them, so a label such as "bearer: Bearer x" does
# not swallow the real scheme: each occurrence is inspected on its own.
_BEARER_SCHEME = re.compile(
    r"(?<![a-z0-9])bearer(?=[\"'`\u2018\u2019\u201c\u201d]?([\s:=,;(|/+%]+)(\S*))"
)
_BEARER_PLAIN_SEPARATOR = re.compile(r"[\s:,]+")
_BEARER_TRAILING = ".,;:!?)]\"'`\u2018\u2019\u201c\u201d"
_MAX_DECODE_ROUNDS = 3


def _has_bearer_value(probe: str) -> bool:
    # Keep only a short plain word after a space, colon or comma ("the bearer
    # of the news", "bearer bonds") or a bare prefix literal
    # (`startswith("Bearer ")`). Any other separator (`=`, `;`, `(`, `|`, `/`,
    # `+`, `%`), an opening quote, digits, punctuation, directives and long
    # runs can all be credentials, so they redact the whole text.
    for match in _BEARER_SCHEME.finditer(probe):
        word = match[2].rstrip(_BEARER_TRAILING)
        if word and (
            not _BEARER_PLAIN_SEPARATOR.fullmatch(match[1])
            or not (word.isalpha() and len(word) < 20)
        ):
            return True
    return False


def _is_sensitive_key(key: Any) -> bool:
    if type(key) is not str or len(key) > 128:
        return True
    lowered = key.lower()
    return is_value_map_key(lowered) or any(s in lowered for s in _SENSITIVE_NAMES)


def _scrub_text(value: Any) -> str:
    if type(value) is not str or len(value) > _MAX_TEXT:
        return _REDACTED
    probe = _USAGE_COUNT.sub("", value).lower()
    if any(s in probe for s in _SENSITIVE_TEXT) or _has_bearer_value(probe):
        return _REDACTED
    # A percent-escape next to the scheme hides it from the check above
    # ("%20Bearer%20x", "B%65arer%20x", "%2520Bearer%2520x"). Inspect a decoded
    # copy for a few rounds; text that keeps decoding past them is redacted.
    # Kept text is always the original spelling, never the decoded copy.
    decoded = probe
    for _ in range(_MAX_DECODE_ROUNDS):
        if "%" not in decoded or (step := unquote(decoded).lower()) == decoded:
            return _sanitize_text(value)
        decoded = step
        if _has_bearer_value(decoded):
            return _REDACTED
    # Still escaped after the bounded rounds, so it was never fully inspected.
    if "%" in decoded and unquote(decoded) != decoded:
        return _REDACTED
    return _sanitize_text(value)


def _scrub(value: Any) -> Any:
    """Bound the whole walk, not just the width of each branch."""
    slots = 512
    characters = 32_768

    def visit(item: Any, depth: int) -> Any:
        nonlocal slots, characters
        if depth > 6:
            raise ValueError
        if type(item) is str:
            characters -= len(item)
            if characters < 0:
                raise ValueError
            return _scrub_text(item)
        if item is None or type(item) in (bool, float):
            return item
        if type(item) is int and item.bit_length() <= 64:
            return item
        if type(item) in (list, tuple, dict) and len(item) <= min(_MAX_ITEMS, slots):
            # Reserve all children, including opaque/redacted ones.
            slots -= len(item)
            if type(item) is dict:
                if any(
                    k in item for k in ("private_key", "client_secret", "refresh_token")
                ):
                    return _REDACTED
                result: dict[str, Any] = {}
                for key, val in item.items():
                    if type(key) is not str or len(key) > 128:
                        raise ValueError
                    if key in _USAGE_FIELDS and type(val) is int and 0 <= val < 2**63:
                        result[key] = val
                    elif _is_sensitive_key(key):
                        result[key] = _REDACTED
                    else:
                        result[key] = visit(val, depth + 1)
                return result
            return [visit(v, depth + 1) for v in item]
        raise ValueError

    try:
        return visit(value, 0)
    except ValueError:
        return _REDACTED


def _vertex_log_message(logger: object, message: object) -> bool:
    return (
        type(logger) is str
        and logger == "LiteLLM"
        and type(message) is str
        and message.startswith(
            (_VERTEX_LOAD_MESSAGE, "Failed to load vertex credentials: ")
        )
    )


def _vertex_auth_frame(module: object, function: object) -> bool:
    if type(module) is not str or type(function) is not str:
        return False
    return module == _VERTEX_MODULE and function in (
        "load_auth",
        "get_access_token",
        "get_access_token_async",
        "refresh_auth",
    )


def _is_timestamp(value: Any) -> bool:
    return type(value) is datetime or (
        type(value) is str
        and len(value) <= 40
        and re.fullmatch(r"[0-9T:.+Z-]+", value) is not None
    )


def _http_status_code(data: dict) -> int | None:
    status = data.get("status_code")
    return status if type(status) is int and 100 <= status <= 599 else None


def _http_status_tag(value: object) -> str | None:
    # Span.set_http_status writes the code as a tag string ("200").
    if type(value) is str and re.fullmatch(r"[1-5][0-9]{2}", value):
        return value
    return None


def _exit_code_tag(value: str) -> bool:
    # POSIX exit codes / signal codes in [-255, 255] or "none"; out-of-range
    # values fail closed.
    return bool(_EXIT_CODE.fullmatch(value)) and (
        value == "none" or abs(int(value)) <= 255
    )


_CORRELATION_TAGS: dict[str, Callable[[str], object]] = {
    "attribution": _HARNESS_ATTRIBUTIONS.__contains__,
    "code": _HARNESS_PUBLIC_CODES.__contains__,
    "exit_code": _exit_code_tag,
    "incident_ref": _INCIDENT_REF.fullmatch,
}
_CORRELATION_EXTRA: dict[str, Callable[[str], object]] = {
    "job_id": _UUID.fullmatch,
    "attempt_id": _UUID.fullmatch,
}


def _correlation_fields(
    fields: object, rules: dict[str, Callable[[str], object]]
) -> dict:
    if type(fields) is not dict:
        return {}
    return {
        key: fields[key]
        for key, valid in rules.items()
        if type(fields.get(key)) is str
        and len(fields[key]) <= 64
        and valid(fields[key])
    }


def _is_grpc_framework_logger(name: Any) -> bool:
    return type(name) is str and (
        name == "django_socio_grpc" or name.startswith("django_socio_grpc.")
    )


def _grpc_status_name(value: object) -> str | None:
    # Scope breadcrumbs see the live enum; serialized error extras and restored
    # breadcrumbs may contain its repr. Never render a supplied request/object.
    from grpc import StatusCode

    status_codes: type[Enum] = StatusCode
    if type(value) is status_codes:
        return value.name
    if type(value) is str and len(value) <= 96:
        for code in status_codes:
            if value == code.name or value == repr(code):
                return code.name
    return None


def _vertex_breadcrumb(crumb: dict, hint: dict) -> bool:
    message = crumb.get("message")
    if type(message) is str and (
        message == _VERTEX_SAFE_MESSAGE
        or _vertex_log_message(crumb.get("category"), message)
    ):
        return True
    exc_info = getattr(hint.get("log_record"), "exc_info", None)
    if not isinstance(exc_info, tuple) or len(exc_info) != 3:
        return False
    tb = exc_info[2]
    for _ in range(_MAX_FRAMES):
        if not isinstance(tb, TracebackType):
            break
        frame = tb.tb_frame
        if _vertex_auth_frame(frame.f_globals.get("__name__"), frame.f_code.co_name):
            return True
        tb = tb.tb_next
    return False


def _before_breadcrumb(crumb: dict, hint: dict) -> dict | None:
    # Called at scope ingestion and again on retained/restored trails. Rebuild
    # from bounded fields without mutating the record shared with later events.
    data = crumb.get("data")
    grpc_logger = _is_grpc_framework_logger(crumb.get("category"))
    if grpc_logger and "data" in crumb and type(data) is not dict:
        return None
    result: dict[str, Any] = {}
    timestamp = crumb.get("timestamp")
    if _is_timestamp(timestamp):
        result["timestamp"] = timestamp
    for key in ("category", "type", "level"):
        if key in crumb:
            result[key] = _scrub_text(crumb[key])
    if _vertex_breadcrumb(crumb, hint):
        result["message"] = _VERTEX_SAFE_MESSAGE
        return result
    if type(data) is dict:
        fields: dict[str, Any] = {}
        method = data.get("method")
        if type(method) is str and len(method) <= 7 and method in _HTTP_METHODS:
            fields["method"] = method
        if grpc_logger:
            code = _grpc_status_name(data.get("status_code"))
            if code is not None:
                fields["status_code"] = code
                # Keep only the known framework summary for our Export RPC, not
                # arbitrary exception text or a path supplied by a caller.
                label = "OK" if code == "OK" else code.title().replace("_", "")
                summary = f"{label} : ObservationSpan/Export"
                message = crumb.get("message")
                if type(message) is str and message == summary:
                    result["message"] = summary
        else:
            status = _http_status_code(data)
            if status is not None:
                fields["status_code"] = status
        result["data"] = fields
    # Checkout values never survive in a retained breadcrumb.
    result = scrub_checkout_payload(result)
    return result


def _window(items: object, limit: int, *, tail: bool) -> tuple[list | tuple, bool]:
    """Slice before inspection. Never iterate an opaque or unbounded collection."""
    if type(items) not in (list, tuple):
        return (), False
    seq = cast("list | tuple", items)
    if len(seq) <= limit:
        return seq, True
    return (seq[-limit:] if tail and limit else seq[:limit]), False


_FRAME_TEXT_LIMIT = 256
_FRAME_CONTEXT_LINES = 3


def _bounded_frame(frame: dict) -> dict:
    # Read only location and short source excerpts. A supplied frame can
    # otherwise carry arbitrary trees, even with local-variable capture off.
    clean: dict[str, Any] = {}
    text_limit = min(_FRAME_TEXT_LIMIT, _MAX_TEXT)
    for key in ("filename", "abs_path", "module", "function"):
        value = frame.get(key)
        if type(value) is str and len(value) <= text_limit:
            clean[key] = _sanitize_text(value)
    for key in ("lineno", "colno"):
        value = frame.get(key)
        if type(value) is int and 0 <= value < 2**31:
            clean[key] = value
    if type(frame.get("in_app")) is bool:
        clean["in_app"] = frame["in_app"]
    # Jinja rewrites a traceback with the template's source and block name.
    # The line number is useful; neither the function nor the source is code
    # owned by this application.
    location = (clean.get("module"), clean.get("filename"), clean.get("abs_path"))
    if "<template>" in location:
        clean.pop("function", None)
        return clean
    line = frame.get("context_line")
    if type(line) is str and len(line) <= text_limit:
        clean["context_line"] = _scrub_text(line)
    width = min(_FRAME_CONTEXT_LINES, _MAX_ITEMS)
    for key in ("pre_context", "post_context"):
        lines = frame.get(key)
        if lines is None or type(lines) not in (list, tuple) or not width:
            continue
        excerpt = lines[-width:] if key == "pre_context" else lines[:width]
        if all(type(line) is str and len(line) <= text_limit for line in excerpt):
            clean[key] = [_scrub_text(line) for line in excerpt]
    return clean


def _scrub_frames(event: dict) -> str | None:
    """Return a safe replacement for text from sensitive or incomplete stacks."""
    remaining = _MAX_FRAMES
    complete = True
    replacement: str | None = None

    def inspect_stack(owner: dict) -> None:
        nonlocal remaining, complete, replacement
        # Restored events can carry a second, unsymbolicated copy of the stack.
        # Do not traverse it or forward its locals outside the frame budget.
        if "raw_stacktrace" in owner:
            owner.pop("raw_stacktrace")
            complete = False
        if "stacktrace" not in owner:
            return
        stack = owner["stacktrace"]
        if type(stack) is not dict:
            owner.pop("stacktrace")
            complete = False
            return
        # SDK frames are ordered caller -> callee. Keep the failing site, even
        # on overflow, and charge every inspected slot to the shared budget.
        frames, whole = _window(
            stack.get("frames"), min(_MAX_ITEMS, remaining), tail=True
        )
        complete &= whole
        owner["stacktrace"] = {}
        if not frames:
            return
        remaining -= len(frames)
        bounded = []
        for frame in frames:
            if type(frame) is not dict:
                complete = False
                continue
            bounded.append(_bounded_frame(frame))
            module, function = frame.get("module"), frame.get("function")
            if _vertex_auth_frame(module, function):
                replacement = _VERTEX_SAFE_MESSAGE
            elif replacement is None and type(module) is str and type(function) is str:
                # Both the task logger and the Temporal interceptor capture this
                # traceback. The latter has no logger; neither needs its text.
                if (module, function) in _INGESTION_FRAMES:
                    replacement = _REDACTED
        owner["stacktrace"]["frames"] = bounded

    def inspect_values(section: str) -> None:
        nonlocal complete
        if section not in event:
            return
        container = event[section]
        if type(container) is not dict:
            raise ValueError("Malformed Sentry stack container")
        # In both chains and groups the SDK emits the root last. Allocate its
        # frame budget first, without changing the wire order or mechanism IDs.
        is_exception = section == "exception"
        items, whole = _window(container.get("values"), _MAX_ITEMS, tail=is_exception)
        kept = [item for item in items if type(item) is dict]
        container["values"] = kept
        complete &= whole and len(kept) == len(items)
        labels = ("type", "module", "thread_id") if is_exception else ("name", "id")
        for item in reversed(kept) if is_exception else kept:
            for key in labels:
                label = item.get(key)
                if type(label) is str:
                    item[key] = (
                        _sanitize_text(label) if len(label) <= _MAX_TEXT else _REDACTED
                    )
            inspect_stack(item)

    inspect_values("exception")
    inspect_stack(event)
    inspect_values("threads")
    return replacement or (None if complete else _REDACTED)


def _span_structure(span: dict) -> dict:
    # Span descriptions, tags, data and exception events can contain copies
    # of an exception's text. The separate transaction has no exception hint
    # to identify those copies. Rebuild it from structural fields only.
    result: dict[str, Any] = {}
    for key, pattern in (
        ("trace_id", r"[0-9a-fA-F]{32}"),
        ("span_id", r"[0-9a-fA-F]{16}"),
        ("parent_span_id", r"[0-9a-fA-F]{16}"),
        ("op", r"[\w.-]+"),
        ("origin", r"[\w.-]+"),
    ):
        value = span.get(key)
        if type(value) is str and len(value) <= 128 and re.fullmatch(pattern, value):
            if not key.endswith("_id"):
                result[key] = _scrub_text(value)
            elif int(value, 16):
                result[key] = value
    # SDK child spans carry status as a tag; the root trace uses a field.
    for owner in (span, span.get("tags")):
        if type(owner) is dict:
            status = owner.get("status")
            if type(status) is str and len(status) <= 32 and status in _SPAN_STATUSES:
                if owner is span:
                    result["status"] = status
                else:
                    result["tags"] = {"status": status}
    tags = span.get("tags")
    if type(tags) is dict:
        code = _http_status_tag(tags.get("http.status_code"))
        if code is not None:
            result.setdefault("tags", {})["http.status_code"] = code
    for key in ("start_timestamp", "timestamp"):
        value = span.get(key)
        if (
            _is_timestamp(value)
            or type(value) is float
            or (type(value) is int and value.bit_length() <= 64)
        ):
            result[key] = value
    # The SDK moves these identifiers to the envelope header after the hook.
    sampling = span.get("dynamic_sampling_context")
    if type(sampling) is dict:
        dsc = {}
        for key, pattern in (
            ("trace_id", r"[0-9a-fA-F]{32}"),
            ("public_key", r"[0-9a-fA-F]{32}"),
            ("org_id", r"[0-9]+"),
            ("sample_rate", r"0(?:\.[0-9]+)?|1(?:\.0+)?"),
            ("sample_rand", r"0(?:\.[0-9]+)?"),
            ("sampled", r"true|false"),
        ):
            value = sampling.get(key)
            if type(value) is str and len(value) <= 32 and re.fullmatch(pattern, value):
                if key != "trace_id" or int(value, 16):
                    dsc[key] = value
        if "trace_id" in dsc:
            # Incoming baggage may describe an entirely different service. Do
            # not let it choose deployment labels or relabel an upstream trace.
            from sentry_sdk import get_client

            options = get_client().options
            for key in ("release", "environment"):
                local = options.get(key)
                incoming = sampling.get(key)
                if (
                    type(local) is str
                    and 0 < len(local) <= 200
                    and type(incoming) is str
                    and incoming == local
                ):
                    dsc[key] = local
            result["dynamic_sampling_context"] = dsc
    data = span.get("data")
    if type(data) is dict:
        error_type = data.get("exception.type")
        if (
            type(error_type) is str
            and len(error_type) <= 128
            and re.fullmatch(r"[\w.]+", error_type)
        ):
            result["data"] = {"exception.type": _scrub_text(error_type)}
        # The SDK's http.server transactions and http.client spans record the
        # response code here. An integer in range carries no request text.
        status_code = _http_status_code(
            {"status_code": data.get("http.response.status_code")}
        )
        if status_code is not None:
            result.setdefault("data", {})["http.response.status_code"] = status_code
    return result


def _has_span_ids(clean: dict) -> bool:
    # _span_structure only keeps well-formed, nonzero IDs.
    return "trace_id" in clean and "span_id" in clean


def _feed_root_fields(event: dict, trace: dict, clean: dict, *, early: bool) -> dict:
    from tfc.logging import feed_stages as feed

    if not (
        feed.exact(event.get("type"), "transaction")
        and feed.exact(event.get("transaction"), feed.ROUTE)
        and type(event.get("transaction_info")) is dict
        and clean.get("op") == "http.server"
        and _has_span_ids(clean)
        and (trace.get("parent_span_id") is None or "parent_span_id" in clean)
    ):
        return {}
    # PayloadBounds runs before WSGI supplies the request. Inspect the original
    # field here: the generic request projection omits malformed method values.
    request = event.get("request", {})
    if type(request) is not dict or not (
        (early and "method" not in request) or feed.exact(request.get("method"), "GET")
    ):
        return {}
    if feed.active_client() is None or not feed.route_source(
        event["transaction_info"].get("source")
    ):
        return {}
    return feed.project_tuple(trace.get("data"))


def _scrub_trace_and_tags(event: dict, *, feed_pass: str | None = None) -> None:
    if "spans" in event:
        spans, _ = _window(event["spans"], _MAX_ITEMS, tail=False)
        children = (_span_structure(span) for span in spans if type(span) is dict)
        event["spans"] = [child for child in children if _has_span_ids(child)]
    # Scope tags reach errors as well as transactions. Never forward arbitrary
    # correlation identifiers (including Temporal workflow IDs) on either; only
    # closed-vocabulary and strictly format-validated correlation tags pass.
    if "tags" in event:
        tags = event["tags"]
        event["tags"] = {
            key: _scrub_text(tags[key])
            for key in ("component", "region", "cloud_deployment")
            if type(tags) is dict and key in tags
        }
        if type(tags) is dict:
            code = _http_status_tag(tags.get("http.status_code"))
            if code is not None:
                event["tags"]["http.status_code"] = code
            event["tags"].update(_correlation_fields(tags, _CORRELATION_TAGS))
    if "contexts" in event:
        # set_context accepts arbitrary text, including on the root transaction.
        # Read trace independently: Profile.to_json needs its ID even when an
        # unrelated scope or transaction context exceeds the scrubber budget.
        contexts = event["contexts"]
        event["contexts"] = {}
        if type(contexts) is dict:
            trace = contexts.get("trace")
            if type(trace) is dict:
                clean = _span_structure(trace)
                if feed_pass is not None:
                    fields = _feed_root_fields(
                        event, trace, clean, early=feed_pass == "early"
                    )
                    if fields:
                        clean.setdefault("data", {}).update(fields)
                event["contexts"]["trace"] = clean
            response = contexts.get("response")
            if type(response) is dict:
                status = _http_status_code(response)
                if status is not None:
                    event["contexts"]["response"] = {"status_code": status}


def _log_params(params: Any, message: str) -> dict | list | None:
    # The serializer can already have turned an arbitrary object into text.
    # Unlabelled string arguments are opaque (including bare credentials);
    # counts, flags and nulls have a representation we can check directly.
    def scalar(value: Any) -> Any:
        if value is None or type(value) in (bool, float):
            return value
        if type(value) is str and len(value) <= 7 and value in _HTTP_METHODS:
            return value
        if type(value) is int and value.bit_length() <= 64:
            return value
        return _REDACTED

    if type(params) not in (tuple, list, dict) or len(params) > _MAX_ITEMS:
        return None
    if type(params) is dict:
        result = {}
        for key, value in params.items():
            if _is_sensitive_key(key) or f"%({key})" not in message:
                return None
            result[key] = scalar(value)
        return result
    return [scalar(value) for value in params]


def _usage_log_params(template: str, params: Any) -> list | None:
    """Allow exact usage-field=%d assignments without rendering any arguments."""
    if type(params) not in (list, tuple) or not 0 < len(params) <= _MAX_ITEMS:
        return None
    safe: list = []
    literals = []
    start = 0
    for directive in _LOG_DIRECTIVE.finditer(template):
        if len(safe) >= len(params) or directive[0] == "%":
            return None  # Unsupported directive or inconsistent arity.
        if directive[0].startswith("%"):
            safe.append(_REDACTED)
        else:
            count = params[len(safe)]
            if type(count) is not int or not 0 <= count < 2**63:
                return None
            safe.append(count)
            literals.append(template[start : directive.start()])
            start = directive.end()
    if not start or len(safe) != len(params):
        return None
    # Only the validated assignments are exempt from the sensitive-text check.
    literals.append(template[start:])
    return safe if _scrub_text(" ".join(literals)) != _REDACTED else None


def _parameterized_logentry(entry: dict, log_record: object) -> dict:
    template = entry.get("message")
    if type(template) is not str or len(template) > _MAX_TEXT or "%" not in template:
        return {"message": _REDACTED}
    # Validate the original template, not the SDK's rendering of record.msg.
    if log_record is not None:
        original = getattr(log_record, "msg", None)
        if type(original) is not str or original != template:
            return {"message": _REDACTED}
    formatted = entry.get("formatted")
    if type(formatted) is str and template == formatted:
        return {"message": _REDACTED}  # No distinct template to retain.
    message = _scrub_text(template)
    if _sanitize_text(template) != template:
        return {"message": message}  # The remaining slots no longer match the args.
    if (
        type(formatted) is str
        and len(formatted) <= _MAX_TEXT
        and _sanitize_text(formatted) != formatted
    ):
        # The path and query may be assembled from both the template and the
        # arguments. Neither half alone is a reliable diagnostic.
        return {"message": _REDACTED}
    if message == _REDACTED:
        counts = _usage_log_params(template, entry["params"])
        if counts is not None:
            return {"message": template, "params": counts}
    elif "formatted" not in entry or _scrub_text(formatted) != _REDACTED:
        params = _log_params(entry["params"], message)
        if params is not None:
            return {"message": message, "params": params}
    return {"message": message}


def _scrub_request(event: dict) -> None:
    request = event.get("request")
    info = event.get("transaction_info")
    source = info.get("source") if type(info) is dict else None
    name = event.get("transaction")
    # DjangoIntegration(url) labels resolver templates 'route'; its unresolved
    # fallback and the ASGI middleware label the literal path 'url'. Never
    # re-resolve a path/import URLconf from an error hook during bootstrap.
    route = None
    if (
        source == "route"
        and type(name) is str
        and len(name) <= 1024
        and re.fullmatch(r"/(?!/)[\w./{}:-]*", name)
    ):
        route = name
    if source == "url" or (type(request) is dict and name is not None and not route):
        # A profiled transaction requires a name, even without a matched route.
        event["transaction"] = "unresolved request"
        event["transaction_info"] = {"source": "url"}
    elif name is not None and not route:
        # A socket transaction need not have an HTTP request attached.
        event["transaction"] = (
            _sanitize_text(name)
            if type(name) is str and len(name) <= _MAX_TEXT
            else _REDACTED
        )
    if type(request) is not dict:
        event.pop("request", None)
        return

    clean: dict[str, Any] = {}
    if route:
        clean["url"] = route
    method = request.get("method")
    if type(method) is str and len(method) <= 7 and method in _HTTP_METHODS:
        clean["method"] = method
    for key in ("cookies", "query_string"):
        if key in request:
            clean[key] = _REDACTED
    # The validated method only: an unknown one counts as sensitive.
    url, verb = request.get("url"), clean.get("method")
    if "data" in request and not _is_telemetry_url(url, verb):
        clean["data"] = _REDACTED
    headers = request.get("headers")
    if type(headers) is dict and len(headers) <= _MAX_ITEMS:
        safe_headers = {}
        for key, value in headers.items():
            if (
                type(key) is str
                and len(key) <= 12
                and key.lower() in ("accept", "content-type")
                and type(value) is str
                and len(value) <= 128
            ):
                media_type = value.partition(";")[0].strip().lower()
                if media_type in _HEADER_MEDIA_TYPES:
                    safe_headers[key.title()] = media_type
        clean["headers"] = safe_headers
    event["request"] = clean


# Safe channel misconfiguration codes (accounts.host_events.config).
# Copied, not imported, to keep this module free of app imports;
# tfc/tests/test_sentry_message_scrubbing.py pins them to the source.
_HOST_EVENTS_PROBLEM_CODES = frozenset(
    {
        "ca_file_unreadable",
        "ca_path_not_absolute",
        "issuer_missing",
        "key_id_invalid",
        "secret_file_unreadable",
        "secret_file_unsafe",
        "secret_length",
        "secret_path_not_absolute",
        "url_invalid",
        "url_missing",
        "url_not_https",
        "url_path_invalid",
    }
)

# Keep these literals in sync with the localizer without importing app code
# during logging setup. Never forward arbitrary exception messages.
_LOCALIZATION_FAILURE_CODES = frozenset(
    {
        "api_error",
        "budget_exhausted",
        "ffmpeg_unavailable",
        "max_turns",
        "missing_findings",
        "missing_terminal",
        "terminal_error",
        "timeout",
        "unexpected_error",
        "unexpected_subtype",
        "unexpected_terminal_reason",
    }
)


def _diagnostic_fields(fields: object, grpc_logger: bool) -> dict:
    if type(fields) is not dict:
        return {}
    result: dict[str, Any] = {
        k: fields[k]
        for k in (*_USAGE_FIELDS, "count", "retry_count", "backlog_seconds")
        if type(fields.get(k)) is int and 0 <= fields[k] < 2**63
    }
    status = (
        _grpc_status_name(fields.get("status_code"))
        if grpc_logger
        else _http_status_code(fields)
    )
    if status is not None:
        result["status_code"] = status
    problem = fields.get("problem")
    if type(problem) is str and problem in _HOST_EVENTS_PROBLEM_CODES:
        result["problem"] = problem
    failure_code = fields.get("failure_code")
    if type(failure_code) is str and failure_code in _LOCALIZATION_FAILURE_CODES:
        result["failure_code"] = failure_code
    return result


def _scrub_extra(event: dict, grpc_logger: bool) -> None:
    if "extra" in event:
        extra = event["extra"]
        event["extra"] = {
            **_diagnostic_fields(extra, grpc_logger),
            **_correlation_fields(extra, _CORRELATION_EXTRA),
        }


_REQUEST_EVENTS = ("request_started", "request_finished", "request_failed")
# Literal error events from tracer.utils.observability_provider. A structlog
# event can also be free text, so never use an arbitrary value for grouping.
_PROVIDER_ERRORS = (
    "authentication_failed_for_provider",
    "process_and_store_logs: logs is NOT a list/tuple",
    "provider_collector_export_failed",
    "provider_log_fetch_failed",
    "provider_log_id_missing",
    "provider_log_normalization_failed",
    "provider_log_processing_failed",
    "provider_manual_run_rejected",
    "provider_observation_span_creation_failed",
    "provider_pii_scrub_failed",
    "provider_poll_state_write_skipped",
    "retell_auth_failed",
    "retell_bootstrap_stuck",
    "retell_configuration_error",
    "retell_page_abandoned",
    "retell_page_unstable",
    "retell_poll_stalled",
    "retell_window_offset_mode",
    "retell_window_stuck",
    "vapi_configuration_error",
)
_HOST_EVENTS_RELAY_EVENTS = (
    "omega_host_events_channel_misconfigured",
    "omega_host_events_delivery_failed",
    "omega_host_events_backlog",
    "omega_host_purge_overdue",
)
_STRUCTURED_EVENTS = (
    *_PROVIDER_ERRORS,
    *_HOST_EVENTS_RELAY_EVENTS,
    "vapi_api_error",
    "error_localizer_failed",
    "insight_stage_failed",
    "model_check_failed",
    "monitor_slack_failed",
    "retell_poll_backoff",
    "retell_store_incomplete",
    "retell_watermark_stale",
    "omega_hub_email_dead",
    # Sign-in callback failures (saml2_auth.views), titled by stage.
    "oauth_callback_failed",
    "oauth_token_exchange_failed",
    "oauth_identity_rejected",
    "oauth_profile_exchange_failed",
    "oauth_id_token_missing",
    "oauth_authorize_failed",
    "oauth_marketplace_onboarding_check_failed",
)
_WORKER_LOG_FIELDS = "_tfc_sentry_log_fields"


def with_sentry_log_fields(
    renderer: "Callable[[Any, str, EventDict], str | bytes]",
) -> "Processor":
    """Pass worker diagnostics via logging.extra, separate from the rendered line."""
    if not SENTRY_ENABLED or not SENTRY_DSN:
        return renderer

    def render(logger: Any, method: str, fields: "EventDict") -> tuple:
        # ConsoleRenderer consumes fields. Take the projection first, without
        # putting it into the event dict or rewriting a handler's LogRecord.
        try:
            safe = _diagnostic_fields(fields, _is_grpc_framework_logger(logger.name))
            name = fields.get("event")
            if type(name) is str and (
                name in _STRUCTURED_EVENTS or name in _REQUEST_EVENTS
            ):
                safe["event"] = name
            code = fields.get("code")
            if type(code) is int and 100 <= code <= 599:
                safe["code"] = code
        except Exception:  # noqa: BLE001 - telemetry must not break local logging
            safe = {}  # Still identify it as structured; never reuse the rendered text.
        message = renderer(logger, method, fields)
        return (message,), {"extra": {_WORKER_LOG_FIELDS: safe}}

    return render


def _structured_fields(payload: object) -> dict | None:
    if type(payload) is dict:
        return payload
    if type(payload) is not str:
        return None
    # Also support records supplied as serialized JSON without the worker fields.
    # A malformed, oversized or already repr'd object has no trusted fields.
    if len(payload) > _MAX_TEXT:
        return {} if payload.startswith("{") else None
    if not payload.lstrip().startswith("{"):
        return None
    try:
        decoded = json.loads(payload)
    except (ValueError, RecursionError):
        return {}
    return decoded if type(decoded) is dict else {}


def _record_title(event: dict, record: object, grpc_logger: bool) -> str | None:
    """Project the original record, never the SDK's stringification of a dict."""
    original = getattr(record, "msg", None)
    fields = getattr(record, _WORKER_LOG_FIELDS, None)
    if type(fields) is not dict:
        fields = _structured_fields(original)
    entry = event.get("logentry")
    if record is None and type(entry) is dict:
        fields = _structured_fields(entry.get("message", entry.get("formatted")))
    if event.get("logger") == "django_structlog.middlewares.request":
        name = fields.get("event") if fields is not None else None
        label = (
            name if type(name) is str and name in _REQUEST_EVENTS else "HTTP request"
        )
        status = fields.get("code") if fields is not None else None
        if type(status) is int and 100 <= status <= 599:
            event.setdefault("extra", {})["status_code"] = status
        route = event.get("request", {}).get("url", "unresolved request")
        return f"{label}: {route}"
    if fields is not None:
        event.setdefault("extra", {}).update(_diagnostic_fields(fields, grpc_logger))
        name = fields.get("event")
        if type(name) is str and name in _STRUCTURED_EVENTS:
            return name
        return "Structured log"
    if event.get("logger") == "temporalio.activity":
        # The Temporal adapter may append run identifiers to its rendered title.
        # Use only the wrapper's code-owned name and exception class instead.
        activity = getattr(record, "tfc_failed_activity", None)
        error = getattr(record, "tfc_error_type", None)
        if all(
            type(v) is str and len(v) <= 128 and v.isidentifier()
            for v in (activity, error)
        ):
            return f"Activity '{activity}' FAILED ({error})"
        return "Temporal activity log"
    if record is not None and type(original) is not str:
        return "Log entry"  # Never copy the SDK rendering of an opaque object.
    return None


# Literal diagnostics only: a class like ValueError can carry an entire body.
# Keep this policy independent of Django, Temporal and optional EE imports.
_SAFE_EXCEPTION_TEXT = {
    "ValueError": ("Could not deserialize key data.",),
    "ApplicationError": (
        "Insights couldn't load in this build.",
        "InsightsPipelineImportError: Insights couldn't load in this build.",
    ),
}


def _exception_text(error: dict) -> str:
    kind, text = error.get("type"), error.get("value")
    if type(kind) is str and len(kind) <= 128 and type(text) is str:
        if text in _SAFE_EXCEPTION_TEXT.get(kind, ()):
            return text
    return _REDACTED


_BACKEND_SOURCE_PREFIX = str(Path(__file__).parents[2]) + os.sep


def _group_stackless_log(event: dict, record: object) -> None:
    if not isinstance(record, logging.LogRecord):
        return
    if event.get("stacktrace", {}).get("frames") or any(
        thread.get("stacktrace", {}).get("frames")
        for thread in event.get("threads", {}).get("values", [])
    ):
        return  # Leave SDK stack grouping alone.

    # Replace supplied grouping only for the final stackless fallback.
    event.pop("fingerprint", None)
    # findCaller supplies these reserved LogRecord fields; logging.extra cannot
    # override them. Logger names, SDK extras and rendered messages aren't sites.
    path, function, line = record.pathname, record.funcName, record.lineno
    if not (
        type(path) is str
        and 0 < len(path) <= 4096
        and type(function) is str
        and 0 < len(function) <= 256
        and type(line) is int
        and 0 < line < 2**31
    ):
        return
    # Application and installed-package locations are independent of the checkout
    # or venv. Never export a path, including for code outside either root.
    source = path.removeprefix(_BACKEND_SOURCE_PREFIX).rsplit(
        f"{os.sep}site-packages{os.sep}", 1
    )[-1]
    site = f"{source}\0{function}\0{line}".encode("utf-8", "surrogatepass")
    event["fingerprint"] = ["log-callsite", hashlib.sha256(site).hexdigest()]


def _scrub_names(value: Any, names: frozenset, depth: int = 0) -> Any:
    """Recursively redact values under keys named exactly as one of ``names``."""
    if depth > 6:
        return value
    if isinstance(value, dict):
        return {
            k: (
                _REDACTED
                if isinstance(k, str) and k.lower() in names
                else _scrub_names(v, names, depth + 1)
            )
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_scrub_names(v, names, depth + 1) for v in value]
    return value


def _stack_frames(event: dict):
    """Every stack frame an event carries: its exceptions' and, with
    attach_stacktrace on, its threads' (a logged error's stack)."""
    for section in ("exception", "threads"):
        container = event.get(section)
        if not isinstance(container, dict):
            continue
        for value in container.get("values") or []:
            if not isinstance(value, dict):
                continue
            stacktrace = value.get("stacktrace")
            if not isinstance(stacktrace, dict):
                continue
            for frame in stacktrace.get("frames") or []:
                if isinstance(frame, dict):
                    yield frame


def _is_mcp_secret_url(url: object) -> bool:
    """True when ``url`` is one of the routes whose body carries an MCP or
    connector secret (``MCP_SECRET_PATH_MARKERS``)."""
    if not url:
        return False
    return any(marker in str(url) for marker in MCP_SECRET_PATH_MARKERS)


def _strip_mcp_secret_request(event: dict) -> dict:
    """Drop the request body and every frame's variables from a report of a
    request to an MCP secret route; any other event is left as it is."""
    request = event.get("request")
    if not isinstance(request, dict) or not _is_mcp_secret_url(request.get("url")):
        return event
    request.pop("data", None)
    for frame in _stack_frames(event):
        frame.pop("vars", None)
    return event


def _scrub_deployment_telemetry_event(event: dict) -> dict:
    breadcrumbs = event.get("breadcrumbs") or []
    if isinstance(breadcrumbs, dict):
        breadcrumbs = breadcrumbs.get("values") or []
    if not isinstance(breadcrumbs, (list, tuple)):
        breadcrumbs = []

    for breadcrumb in breadcrumbs:
        if not isinstance(breadcrumb, dict):
            continue
        data = breadcrumb.get("data") or {}
        if not isinstance(data, dict):
            continue
        if _is_telemetry_url(data.get("url")):
            for key in ("body", "data", "http.request.body", "request_body"):
                data.pop(key, None)
            breadcrumb["data"] = data

    # A malformed event (a non-mapping request or stack) is left to the
    # bounded scrub that follows; it is never read here.
    request = event.get("request")
    if not isinstance(request, dict) or not _is_telemetry_url(request.get("url")):
        return event

    request.pop("data", None)
    for frame in _stack_frames(event):
        frame.pop("vars", None)
    return event


def _scrub_event(
    event: dict,
    *,
    vertex_log: bool = False,
    log_record: object = None,
    final_error: bool = False,
    feed_pass: str | None = None,
) -> dict:
    grpc_logger = _is_grpc_framework_logger(event.get("logger"))
    _scrub_breadcrumbs(event)
    event.pop("user", None)  # Also omit explicit scope users and late framework users.
    _scrub_trace_and_tags(event, feed_pass=feed_pass)
    for key in ("logger", "level"):
        if key in event:
            event[key] = _scrub_text(event[key])
    _scrub_request(event)
    _scrub_extra(event, grpc_logger)

    replacement = _scrub_frames(event)
    if vertex_log:
        replacement = _VERTEX_SAFE_MESSAGE
    elif (
        grpc_logger
        or event.get("logger") == "tracer.services.grpc"
        or event.get("type") == "transaction"
    ):
        replacement = replacement or _REDACTED
    for value in event.get("exception", {}).get("values", []):
        if "value" in value:
            value["value"] = replacement or _exception_text(value)
        mechanism = value.get("mechanism")
        if type(mechanism) is dict:
            # The SDK can attach an independent description and arbitrary data
            # here. Keep how the error was captured and its place in the chain.
            safe_mechanism: dict[str, Any] = {"type": "generic"}
            for key in ("handled", "synthetic", "is_exception_group"):
                if type(mechanism.get(key)) is bool:
                    safe_mechanism[key] = mechanism[key]
            for key in ("exception_id", "parent_id"):
                if type(mechanism.get(key)) is int and 0 <= mechanism[key] < 2**63:
                    safe_mechanism[key] = mechanism[key]
            capture_type = mechanism.get("type")
            if type(capture_type) is str and capture_type in (
                "generic",
                "logging",
                "excepthook",
                "threading",
                "asyncio",
                "django",
                "celery",
                "asgi",
                "wsgi",
            ):
                safe_mechanism["type"] = capture_type
            value["mechanism"] = safe_mechanism
        else:
            value.pop("mechanism", None)
    title = _record_title(event, log_record, grpc_logger) or replacement
    if (
        final_error
        and "logentry" in event
        and "exception" not in event
        and title in _PROVIDER_ERRORS
    ):
        # The SDK may attach the same logging stack to several event types.
        # Keep explicit scope grouping and group ordinary failures by event.
        event.setdefault("fingerprint", ["structured-log", title])
    if title is None and log_record is not None:
        # Without arguments a literal and an f-string containing a response look alike.
        args = getattr(log_record, "args", None)
        if args is None or (type(args) in (tuple, list, dict) and not args):
            title = "Log entry"
    if (
        title == "Log entry"
        and log_record is not None
        and final_error
        and "logentry" in event
        and "exception" not in event
    ):
        # Both opaque records and unclassified text use this generic title.
        # Only the final pass knows whether the SDK attached a message stack.
        _group_stackless_log(event, log_record)
    if "message" in event:
        event["message"] = title or _scrub_text(event["message"])
    if "logentry" in event:
        entry = event["logentry"]
        # Never replay a format string, stringify parameters, or guess which
        # argument produced part of a rendered message.
        if title:
            event["logentry"] = {"message": title}
        elif type(entry) is not dict:
            event.pop("logentry")
        else:
            params = entry.get("params")
            # A formatted string may include a repr or an unlabelled secret;
            # never send it alongside parameters. Keep the static title.
            has_params = params is not None and not (
                type(params) in (list, tuple, dict) and not params
            )
            if has_params:
                event["logentry"] = _parameterized_logentry(entry, log_record)
            else:
                message = _scrub_text(entry.get("message"))
                formatted = _scrub_text(entry.get("formatted"))
                if "formatted" in entry and (
                    "message" not in entry or message != formatted
                ):
                    event["logentry"] = {"message": _REDACTED}
                else:
                    event["logentry"] = {
                        k: v
                        for k, v in (("message", message), ("formatted", formatted))
                        if k in entry
                    }

    # SDK annotations describe the original values (including arbitrary keys),
    # not the rebuilt event. They aren't diagnostic fields we can validate.
    event.pop("_meta", None)
    return event


def _event_scrubber() -> Any:
    """The denylist scrubber installed by init_sentry.

    It redacts values under denylisted names in the request, extras,
    breadcrumbs, spans and stack-frame local variables, but it matches whole
    names only (case-insensitively), not the substrings `_scrub` matches.
    """
    from sentry_sdk.scrubber import DEFAULT_DENYLIST, EventScrubber

    denylist = (
        list(DEFAULT_DENYLIST)
        + sorted(_CREDENTIAL_ALIASES)
        + [k for k in SENSITIVE_KEY_SUBSTRINGS if k not in DEFAULT_DENYLIST]
        + sorted(VALUE_MAP_NAMES | {"env_values", "secret_values"})
    )

    class FrameworkScrubber(EventScrubber):
        def scrub_request(self, event: "Event") -> None:
            # Request-local SDK processors can attach the HTTP request *after*
            # the application processor. Bound it before the recursive walk.
            try:
                _scrub_request(cast(dict, event))
            except Exception:  # noqa: BLE001 - never serialize uninspectable HTTP metadata
                event.pop("request", None)
                if "transaction" in event:
                    event["transaction"] = "unresolved request"
                event.pop("transaction_info", None)
            super().scrub_request(event)

        def scrub_frames(self, event: "Event") -> None:
            # attach_stacktrace may have just built a message stack. Its capture
            # and in-app marking have already happened; bound the remaining SDK
            # walk and serialization, including the task logger's fallback stack.
            if (
                "threads" in event
                and "exception" not in event
                and "stacktrace" not in event
            ):
                try:
                    replacement = _scrub_frames(cast(dict, event))
                except ValueError:
                    event.pop("threads", None)
                    replacement = _REDACTED
                if replacement:
                    if "message" in event:
                        event["message"] = replacement
                    if "logentry" in event:
                        event["logentry"] = {"message": replacement}
            super().scrub_frames(event)

        def scrub_extra(self, event: "Event") -> None:
            # Celery's request-local processor can add task arguments here too.
            _scrub_extra(
                cast(dict, event), _is_grpc_framework_logger(event.get("logger"))
            )
            super().scrub_extra(event)

    return FrameworkScrubber(denylist=denylist, recursive=True)


def _expected_feature_denial(hint: dict) -> bool:
    """Keep entitlement lookup faults even though they use a denial type."""
    exc_info = hint.get("exc_info")
    if not isinstance(exc_info, (tuple, list)) or len(exc_info) != 3:
        return False
    # Keep Sentry initialization independent of Django/DRF module loading.
    try:
        from tfc.ee_gating import FeatureUnavailable, entitlements_unavailable
    except ImportError:
        return False
    error = exc_info[1]
    return isinstance(error, FeatureUnavailable) and not entitlements_unavailable(error)


def _expected_log_outcome(event: dict, hint: dict) -> bool:
    """Normalize structlog dicts and Temporal JSON without interpreting text.

    Malformed/unknown payloads and any exception capture fail open. Source-level
    INFO/WARNING logging is the primary control; this is a log-only backstop.
    """
    if hint.get("exc_info") or event.get("exception"):
        return False
    record = hint.get("log_record")
    logentry = event.get("logentry")
    candidates = [
        getattr(record, "msg", None),
        event.get("message"),
    ]
    if isinstance(logentry, dict):
        candidates.extend([logentry.get("formatted"), logentry.get("message")])
    for payload in candidates:
        fields = _structured_fields(payload)
        if fields is None:
            continue
        identity = (event.get("logger"), fields.get("event"), fields.get("reason"))
        if not (
            all(type(value) is str and len(value) <= 128 for value in identity)
            and fields.get("outcome") == "handled"
        ):
            continue
        if identity in EXPECTED_LOG_OUTCOMES:
            return True
    return False


def _is_telemetry_url(url: object, method: str | None = None) -> bool:
    """True when a ``method`` request to ``url`` has a body that must never reach
    Sentry. Without a method, a path that is sensitive for any method counts.

    Reads the middleware's ``sensitive_body_patterns`` (every prefix, exact and
    method-bound detail path, as patterns), so the OTel middleware and the
    Sentry scrubber agree on which requests are sensitive.
    """
    if type(url) is not str or len(url) > _MAX_TEXT:
        return True  # Unknown target: discard its body.
    from tfc.telemetry.middleware import sensitive_body_patterns

    return any(pattern.search(url) for pattern in sensitive_body_patterns(method))


def _scrub_breadcrumbs(event: dict) -> None:
    # Construct new records at send time, even for SDK-retained or restored
    # scope breadcrumbs that never passed through our ingestion hook.
    if "breadcrumbs" in event:
        crumbs = event["breadcrumbs"]
        wrapped = type(crumbs) is dict
        items = crumbs.get("values") if wrapped else crumbs
        clean = []
        if type(items) in (list, tuple) and len(items) <= _MAX_ITEMS:
            for crumb in items:
                if type(crumb) is dict:
                    safe = _before_breadcrumb(crumb, {})
                    if safe is not None:
                        clean.append(safe)
        event["breadcrumbs"] = {"values": clean} if wrapped else clean


def _url_origin(url: Any) -> Any:
    """``scheme://host[:port]`` of an outbound URL. Delivery URLs carry their
    secret in the path (Slack webhooks), query or userinfo, so only the origin
    is kept. Non-string or unparsable values are returned unchanged."""
    if not isinstance(url, str):
        return url
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return "[Filtered]"
    if not parts.scheme or not host:
        return url
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme}://{host}{f':{port}' if port else ''}"


_OUTBOUND_URL_DATA_KEYS = ("http.query", "http.fragment")


def _scrub_outbound_http_data(data: Any) -> None:
    if not isinstance(data, dict):
        return
    if "url" in data:
        data["url"] = _url_origin(data["url"])
    for key in _OUTBOUND_URL_DATA_KEYS:
        data.pop(key, None)


def _scrub_outbound_http_spans(event: dict) -> None:
    for span in event.get("spans") or []:
        if not isinstance(span, dict) or not str(span.get("op") or "").startswith(
            "http.client"
        ):
            continue
        _scrub_outbound_http_data(span.get("data"))
        description = span.get("description")
        if isinstance(description, str):
            method, _, url = description.partition(" ")
            span["description"] = (
                f"{method} {_url_origin(url)}" if url else _url_origin(method)
            )


def _before_send_transaction(event: "Event", hint: "Hint") -> "Event | None":
    try:
        # A transaction carries its request's body too, so the telemetry and
        # MCP secret routes lose it here as well, and outbound HTTP spans keep
        # only their destination origin. Checkout values are collected before
        # any field that carries them is removed.
        checkout_values = find_checkout_values(event)
        event = cast("Event", _scrub_deployment_telemetry_event(cast(dict, event)))
        event = cast("Event", _strip_mcp_secret_request(cast(dict, event)))
        _scrub_outbound_http_spans(cast(dict, event))
        # The request URL, Referer and breadcrumbs of a share route, before
        # the text scrub below so a share link keeps its "[token]" placeholder.
        event = redact_share_payload(event)
        clean = _scrub_event(cast(dict, event), feed_pass="final")
        if clean.get("type") == "transaction":
            trace = clean.get("contexts", {}).get("trace", {})
            if not _has_span_ids(trace):
                return None  # Never hand a malformed trace to profile serialization.
        event = scrub_checkout_payload(event, values=checkout_values)
    except Exception:  # noqa: BLE001 - drop SDK transactions on any scrubbing failure
        return None
    return event


def _expected_vertex_credential_error(error: object) -> bool:
    # Import only for the matching LiteLLM record; Sentry startup does not
    # require the optional provider SDK.
    try:
        from google.auth.exceptions import MalformedError, RefreshError
    except ImportError:
        return False

    if isinstance(error, RefreshError):
        # google.oauth2._client attaches the token endpoint's decoded response
        # as the second argument. Never infer a refusal from its free-form text.
        response = error.args[1] if len(error.args) > 1 else None
        return (
            not error.retryable
            and isinstance(response, dict)
            and response.get("error") in ("invalid_grant", "invalid_client")
        )

    if isinstance(error, MalformedError):
        message = error.args[0] if len(error.args) == 1 else None
        if type(message) is not str or len(message) > _MAX_TEXT:
            return False
        return (
            message.startswith(
                "Service account info was not in the expected format, missing fields "
            )
            or message
            == "The private_key field was not found in the service account info."
        )

    # The key loader, credential-shape validation and token-response parser all
    # raise plain ValueError. Match only known credential validation diagnostics.
    if type(error) is not ValueError or len(error.args) != 1:
        return False
    message = error.args[0]
    return type(message) is str and message.startswith(
        (
            "Unable to load PEM file.",
            "Could not deserialize key data.",
            "Authorized user info was not in the expected format, missing fields ",
            "Invalid credentials type: <class '",
        )
    )


def _get_before_send() -> Callable:
    """
    Create the before_send hook that runs on every error event.

    Responsibilities, in order:
    1. Drop pure-infrastructure logger noise (OTel exporter, etc.) and records
       of the third-party loggers in EXPECTED_OUTCOME_LOGGERS, plus the PostHog
       SDK's dropped-batch records (its own and backoff's give-up).
    2. Drop typed feature refusals and explicitly classified log-only outcomes.
    3. Scrub secrets/PII from whatever remains.
    """

    def before_send(event: dict, hint: dict) -> dict | None:
        # 1. Infrastructure logger noise - never actionable as an issue.
        logger_name = event.get("logger") or ""
        # Match on a dot boundary: "saml2" must not swallow "saml2_auth".
        if isinstance(logger_name, str) and any(
            logger_name == p or logger_name.startswith(f"{p}.")
            for p in NOISY_LOGGER_PREFIXES
        ):
            return None
        # A third-party logger's record of an outcome our code handles, matched
        # by the record's exact logger name. Dedupe has already remembered the
        # record's exception; the SDK forgets it again when before_send drops
        # an exception event, so our own report of that same exception object
        # (LiteLLM raises it to our code) is still sent.
        record = hint.get("log_record")
        record_name = getattr(record, "name", None)
        if (
            type(record_name) is str
            and len(record_name) <= 128
            and record_name in EXPECTED_OUTCOME_LOGGERS
        ):
            return None
        if record_name == _POSTHOG_SDK_LOGGER:
            msg = getattr(record, "msg", None)
            if isinstance(msg, str) and msg.startswith(_POSTHOG_UPLOAD_MESSAGE):
                return None
        if record_name == _BACKOFF_LOGGER:
            msg = getattr(record, "msg", None)
            args = getattr(record, "args", None)
            if (
                isinstance(msg, str)
                and msg.startswith(_BACKOFF_GIVEUP_MESSAGE)
                and isinstance(args, tuple)
                and args
                and args[0] == _POSTHOG_SEND_TARGET
            ):
                return None
        # VertexBase.get_access_token logs and re-raises *all* load_auth
        # failures. Only malformed credentials and known refusals are expected.
        if record_name == "LiteLLM":
            msg = getattr(record, "msg", None)
            exc_info = getattr(record, "exc_info", None)
            if (
                isinstance(msg, str)
                and msg.startswith(_VERTEX_LOAD_MESSAGE)
                and isinstance(exc_info, tuple)
                and len(exc_info) == 3
                and _expected_vertex_credential_error(exc_info[1])
            ):
                return None

        # 2. A handled exception is not necessarily harmless. Only typed feature
        # refusals qualify; generic HTTP errors, lookup outages, disconnects and
        # text that merely resembles a skip remain actionable.
        if _expected_feature_denial(hint) or _expected_log_outcome(event, hint):
            return None

        # 3. Use the same bounded frame walk for all surviving events.
        try:
            # Snapshot before body/local removal can delete the only URL carrier.
            # Discovery reads original names without rewriting schema-sensitive keys.
            checkout_values = find_checkout_values(event)
            event = _scrub_deployment_telemetry_event(event)
            event = _strip_mcp_secret_request(event)
            # A share route's bearer (request URL, Referer, breadcrumbs). Before
            # the text scrub below, so a share link keeps its "[token]" placeholder.
            event = redact_share_payload(event)
            _scrub_event(
                event,
                log_record=record,
                final_error=True,
                vertex_log=_vertex_log_message(
                    record_name, getattr(record, "msg", None)
                ),
            )
            # 4. Checkout values, after the schema-sensitive scrubbing above.
            event = scrub_checkout_event(None, None, event, values=checkout_values)
        except Exception:  # noqa: BLE001 - fail closed at the SDK hook boundary
            # Never emit the original payload after a partial scrub.
            return None

        return event

    return before_send


def _get_traces_sampler() -> Callable:
    """
    Create a traces_sampler function for intelligent sampling.

    This allows different sample rates for different transaction types.
    """

    from tfc.logging.feed_stages import forced_request

    def traces_sampler(sampling_context: dict) -> float:
        if forced_request(sampling_context):
            return 1.0
        # Get the transaction context
        transaction_context = sampling_context.get("transaction_context", {})
        transaction_name = transaction_context.get("name", "")
        op = transaction_context.get("op", "")

        # Always sample error-related transactions
        if "error" in transaction_name.lower():
            return 1.0

        # Lower sample rate for health checks and static files
        if any(
            path in transaction_name
            for path in ["/health", "/ready", "/metrics", "/static", "/favicon"]
        ):
            return 0.0  # Don't trace health checks

        # Temporal workflow and activity transactions - use configured rate
        if op.startswith("temporal."):
            return TRACES_SAMPLE_RATE

        # Higher sample rate for API endpoints
        if "/api/" in transaction_name:
            return TRACES_SAMPLE_RATE

        # Default sample rate
        return TRACES_SAMPLE_RATE

    return traces_sampler


def _profiles_sampler(sampling_context: dict) -> float:
    from tfc.logging.feed_stages import forced_request

    return 0.0 if forced_request(sampling_context) else PROFILES_SAMPLE_RATE


_SENTRY_RELEASE_ENV_VARS = (
    "SENTRY_RELEASE",
    "APP_VERSION",
    "FUTURE_AGI_VERSION",
    "SERVICE_VERSION",
    "GIT_SHA",
)
_SENTRY_RELEASE_PLACEHOLDERS = frozenset({"", "unknown", "latest"})


def _resolve_sentry_release() -> str:
    """Resolve the Sentry release tag from runtime or image metadata env vars.

    Skips empty values and non-release placeholders (``unknown``, ``latest``),
    and prefers a concrete release/SHA over the unversioned ``dev`` default.
    """
    dev_fallback: str | None = None
    for name in _SENTRY_RELEASE_ENV_VARS:
        value = (os.getenv(name) or "").strip()
        lowered = value.lower()
        if lowered in _SENTRY_RELEASE_PLACEHOLDERS:
            continue
        if lowered == "dev":
            if dev_fallback is None:
                dev_fallback = value
            continue
        return value
    return dev_fallback or "unknown"


def init_sentry(
    component: str = "django",
    tags: dict | None = None,
) -> bool:
    """
    Initialize Sentry for a specific component.

    Args:
        component: Component name ("django", "celery", "temporal")
        tags: Additional tags to add to all events from this component

    Returns:
        True if Sentry was initialized, False otherwise
    """
    # Process-approved client identity, not request state.
    global _feed_django_client_ref  # noqa: PLW0603

    install_websocket_redaction()

    # Prevent double initialization
    if component in _initialized_components:
        return True

    if not SENTRY_ENABLED or not SENTRY_DSN:
        return False

    try:
        import sentry_sdk
        from sentry_sdk.integrations.httpx import HttpxIntegration
        from sentry_sdk.integrations.logging import (
            LoggingIntegration,
            ignore_logger,
        )

        from tfc.logging.sentry_payloads import PayloadBoundsIntegration

        # Suppress pure-infrastructure loggers at the source. This is the
        # single most important noise lever: it stops the OTel exporter's
        # transient "failed to reach collector" ERRORs from becoming issues.
        for logger_name in IGNORED_LOGGERS:
            ignore_logger(logger_name)

        import logging as _logging

        # Level at/above which a log record becomes a Sentry event. ERROR by
        # default; overridable via SENTRY_LOG_LEVEL (e.g. WARNING, CRITICAL).
        _event_level = getattr(
            _logging, os.getenv("SENTRY_LOG_LEVEL", "ERROR").upper(), _logging.ERROR
        )

        integrations = [
            # The ONLY path that turns ERROR logs into Sentry events. The
            # redundant Django EventHandler was removed from logging/config.py
            # so events are captured exactly once and Temporal/Celery (which do
            # not use the Django LOGGING dict) are covered too.
            LoggingIntegration(
                level=_logging.INFO,  # capture INFO+ as breadcrumbs
                event_level=_event_level,  # send ERROR+ as events
            ),
            HttpxIntegration(),  # Track outgoing HTTP requests via httpx
            PayloadBoundsIntegration(),
        ]

        # Add component-specific integrations
        if component == "django":
            import django.db.models.signals
            from sentry_sdk.integrations.django import DjangoIntegration

            integrations.append(
                DjangoIntegration(
                    transaction_style="url",
                    middleware_spans=True,
                    signals_spans=True,
                    signals_denylist=[
                        django.db.models.signals.pre_init,
                        django.db.models.signals.post_init,
                    ],
                    cache_spans=True,
                    http_methods_to_capture=("GET", "POST", "PUT", "DELETE", "PATCH"),
                )
            )

        if component in ("django", "celery"):
            from sentry_sdk.integrations.celery import CeleryIntegration

            integrations.append(
                CeleryIntegration(
                    monitor_beat_tasks=True,
                    propagate_traces=True,
                )
            )

        # Build default tags
        default_tags = {"component": component}
        if tags:
            default_tags.update(tags)

        # The SDK scrubber runs before serialization; send hooks are the final boundary.
        event_scrubber = _event_scrubber()

        sentry_sdk.init(
            dsn=SENTRY_DSN,
            integrations=integrations,
            # Environment and release
            environment=ENV_TYPE,
            release=_resolve_sentry_release(),
            # Tracing configuration
            enable_tracing=True,
            traces_sampler=_get_traces_sampler(),
            # Profiling configuration
            profiles_sample_rate=PROFILES_SAMPLE_RATE,
            # A callable enables the SDK profiler even when the ordinary rate is zero.
            profiles_sampler=(
                _profiles_sampler
                if component == "django" and PROFILES_SAMPLE_RATE > 0
                else None
            ),
            # Neither framework identities nor explicit scope users belong on issues.
            send_default_pii=False,
            event_scrubber=event_scrubber,
            # Keep stack frames and request values readable without bloating events.
            max_value_length=_MAX_TEXT,
            max_request_body_size="never",  # Do not collect what the hook discards.
            max_breadcrumbs=100,
            attach_stacktrace=True,  # Attach stack traces to all messages
            include_source_context=True,  # Include source code context
            include_local_variables=False,  # Never ask the SDK to render arbitrary locals
            # In-app marking for better stack traces
            in_app_include=[
                "tfc",
                "accounts",
                "agentic_eval",
                "simulate",
                "tracer",
                "prompts",
            ],
            in_app_exclude=["celery", "kombu", "temporalio", "django"],
            # Hooks
            before_send=_get_before_send(),
            before_breadcrumb=_before_breadcrumb,
            before_send_transaction=_before_send_transaction,
            # Debug mode is explicit opt-in via SENTRY_DEBUG=true only.
            debug=_resolve_sentry_debug(),
            # Session tracking
            auto_session_tracking=True,
            # DB query source tracking
            enable_db_query_source=True,
            db_query_source_threshold_ms=100,  # Add source for queries > 100ms
        )

        # Set default tags for this component
        sentry_sdk.set_tags(default_tags)
        # Tag events with region for multi-region observability
        sentry_sdk.set_tag("region", os.getenv("REGION", "us"))
        sentry_sdk.set_tag(
            "cloud_deployment", os.getenv("CLOUD_DEPLOYMENT", "") or "self-hosted"
        )

        if component == "django":
            _feed_django_client_ref = weakref.ref(sentry_sdk.get_global_scope().client)
        _initialized_components.add(component)
        return True

    except Exception as e:
        print(f"Failed to initialize Sentry for {component}: {e}")
        return False


def set_user_context(user_id: str, email: str = "", username: str = "") -> None:
    """Compatibility shim: Sentry does not collect account identities."""


def capture_exception_with_context(
    exception: Exception,
    context: dict | None = None,
    tags: dict | None = None,
) -> str | None:
    """
    Capture an exception with additional context.

    Args:
        exception: The exception to capture
        context: Additional context data (e.g., {"activity": {...}})
        tags: Additional tags for filtering (e.g., {"workflow": "experiment"})

    Returns:
        The Sentry event ID if captured, None otherwise
    """
    if not SENTRY_ENABLED:
        return None

    try:
        import sentry_sdk

        with sentry_sdk.push_scope() as scope:
            if context:
                for key, value in context.items():
                    scope.set_context(key, value)
            if tags:
                for key, value in tags.items():
                    scope.set_tag(key, value)
            return sentry_sdk.capture_exception(exception)
    except Exception:
        return None


def capture_message(
    message: str,
    level: str = "info",
    context: dict | None = None,
    tags: dict | None = None,
    fingerprint: list[str] | None = None,
    extra: dict | None = None,
) -> str | None:
    """
    Capture a message to Sentry.

    Args:
        message: The message to capture
        level: Log level ("debug", "info", "warning", "error", "fatal")
        context: Additional context data
        tags: Additional tags for filtering
        fingerprint: Optional custom Sentry issue grouping fingerprint
        extra: Optional additional key/value metadata attached to the scope

    Returns:
        The Sentry event ID if captured, None otherwise
    """
    if not SENTRY_ENABLED:
        return None

    try:
        import sentry_sdk

        with sentry_sdk.push_scope() as scope:
            if context:
                for key, value in context.items():
                    scope.set_context(key, value)
            if tags:
                for key, value in tags.items():
                    scope.set_tag(key, value)
            if fingerprint is not None:
                scope.fingerprint = list(fingerprint)
            if extra:
                for key, value in extra.items():
                    scope.set_extra(key, value)
            return sentry_sdk.capture_message(message, level=level)
    except Exception:
        return None


def add_breadcrumb(
    message: str,
    category: str = "custom",
    level: str = "info",
    data: dict | None = None,
) -> None:
    """
    Add a breadcrumb for debugging.

    Breadcrumbs are a trail of events that happened before an error.

    Args:
        message: Description of what happened
        category: Category for grouping (e.g., "http", "query", "user")
        level: Severity ("debug", "info", "warning", "error", "critical")
        data: Additional data to attach
    """
    if not SENTRY_ENABLED:
        return

    try:
        import sentry_sdk

        sentry_sdk.add_breadcrumb(
            message=message,
            category=category,
            level=level,
            data=data or {},
        )
    except Exception:
        pass


def start_transaction(
    name: str,
    op: str = "task",
    description: str = "",
) -> Any:
    """
    Start a new Sentry transaction for performance monitoring.

    Usage:
        with start_transaction(name="process_experiment", op="workflow") as txn:
            # ... do work ...
            txn.set_tag("experiment_id", exp_id)

    Args:
        name: Transaction name (e.g., "process_experiment")
        op: Operation type (e.g., "http.server", "task", "workflow")
        description: Optional description

    Returns:
        Transaction context manager (or no-op if Sentry disabled)
    """
    if not SENTRY_ENABLED:
        from contextlib import nullcontext

        return nullcontext()

    try:
        import sentry_sdk

        return sentry_sdk.start_transaction(
            name=name,
            op=op,
            description=description,
        )
    except Exception:
        from contextlib import nullcontext

        return nullcontext()
