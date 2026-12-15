"""Mask credentials in log lines, error text and telemetry.

Always on, with no setting to turn it off. A masked credential keeps a short
prefix that says what kind it was, and the rest becomes ``***``:

- ``sk-proj-abc...`` becomes ``sk-proj-***`` and ``Bearer eyJ...`` becomes
  ``Bearer ***``;
- a Stripe checkout session id ``cs_live_a1b2...`` becomes ``cs_live_***``;
- ``OPENAI_API_KEY=abc`` and ``"api_key": "abc"`` become
  ``OPENAI_API_KEY=***`` and ``"api_key": "***"``;
- URL userinfo and credential query parameters are masked by
  :func:`tfc.utils.redaction.redact_credential_urls`
  (``redis://[REDACTED]@redis:6379``), the linear-time URL redactor.

Every pattern is linear: fixed prefixes and bounded character classes, so a
long or hostile line costs one pass per pattern.

This module imports only the standard library and ``tfc.utils.redaction``,
so the Temporal workflow sandbox and early settings code can load it.
"""

import copy
import logging
import re
from collections.abc import Mapping

from tfc.utils.redaction import redact_credential_urls

MASK = "***"
# Marker template used by callers (such as omega_hub.services.demo_excerpt)
# that display a named placeholder rather than a prefix mask.
MARKER_FORMAT = "[hidden: {}]"
# What ``redact_credential_urls`` writes; a value already masked by it is kept.
_URL_MASK = "[REDACTED"

# How deep a structured value is walked, and how many values in all. A walk
# past either bound masks what is left (``***``) rather than pass it on
# unchecked; ordinary log fields (thousands of ids, ten levels) are far below.
_MAX_DEPTH = 32
_MAX_NODES = 200_000
# What a container that holds itself becomes, as the WebSocket scrubber writes it.
_CYCLE = "[Cycle]"

# Named token shapes used when a caller requests ``marker_format`` placeholders.
_NAMED_TOKEN_SHAPES = tuple(
    (kind, re.compile(pattern))
    for kind, pattern in (
        (
            "private-key-block",
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)",
        ),
        (
            "openai-key",
            r"(?<![A-Za-z0-9_-])sk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{32,}",
        ),
        ("anthropic-key", r"(?<![A-Za-z0-9_-])sk-ant-[A-Za-z0-9_-]{20,}"),
        (
            "github-token",
            r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{30,})",
        ),
        ("aws-access-key-id", r"(?<![A-Z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![0-9A-Z])"),
        ("bearer-token", r"(?i)(?<![A-Za-z0-9_])Bearer\s+[A-Za-z0-9._~+/=-]{16,}"),
    )
)

# Token shapes: (pattern, replacement). Group 1 is the prefix that is kept.
_TOKEN_SHAPES = tuple(
    (re.compile(pattern), r"\1" + MASK)
    for pattern in (
        # OpenAI project, service-account and admin keys, Anthropic and
        # OpenRouter keys.
        r"(?<![A-Za-z0-9_-])(sk-(?:proj|svcacct|admin|ant|or)-)[A-Za-z0-9_-]{8,}",
        # Older OpenAI and compatible keys: sk- and at least 20 letters or digits.
        r"(?<![A-Za-z0-9_-])(sk-)[A-Za-z0-9]{20,}[A-Za-z0-9_-]*",
        # Stripe secret and restricted keys, and checkout session ids.
        r"(?<![A-Za-z0-9])((?:sk|rk|cs)_(?:live|test)_)[A-Za-z0-9]{8,}",
        # Stripe webhook signing secrets.
        r"(?<![A-Za-z0-9])(whsec_)[A-Za-z0-9+/=]{16,}",
        # GitHub tokens.
        r"(?<![A-Za-z0-9_])(gh[pousr]_)[A-Za-z0-9]{30,}",
        r"(?<![A-Za-z0-9_])(github_pat_)[A-Za-z0-9_]{30,}",
        # Slack tokens.
        r"(?<![A-Za-z0-9-])(xox[abprs]-)[A-Za-z0-9-]{10,}",
        # Hugging Face tokens.
        r"(?<![A-Za-z0-9_])(hf_)[A-Za-z0-9]{30,}",
        # Google API keys.
        r"(?<![A-Za-z0-9_-])(AIza)[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])",
        # AWS access key ids.
        r"(?<![A-Z0-9])(AKIA|ASIA)[0-9A-Z]{16}(?![0-9A-Z])",
        # JSON web tokens: three base64url parts.
        r"(?<![A-Za-z0-9_-])(eyJ)[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*",
    )
)

# An HTTP auth scheme and its value. The value is masked unless it is a short
# plain word (``Bearer scheme rejected``, ``the bearer of the news``): the
# same rule as Sentry's ``_has_bearer_value``.
_AUTH_SCHEME = re.compile(
    r"(?<![A-Za-z0-9_])(?P<scheme>[Bb]earer|BEARER|[Bb]asic|BASIC)"
    r"(?P<sep>[ \t]+|[ \t]*[:=][ \t]*)"
    # The whole run, then padding, then a character that cannot continue it:
    # ``plan=basic seats=5`` names no credential, so nothing there is masked.
    r"(?P<value>[A-Za-z0-9\-._~+/]+=*)(?![A-Za-z0-9\-._~+/=])"
)

# ``name=value`` and ``name="value"`` (environment variables, keyword
# arguments) and ``"name": "value"`` / ``'name': 'value'`` (JSON, a dict's
# repr). An unquoted ``name: value`` is prose as often as not ("password:
# This field may not be blank."), so it is left alone. The name is checked by
# :func:`is_credential_name` in the replacement.
_ASSIGNMENT = re.compile(
    r"(?<![A-Za-z0-9_.\-])(?:"
    r"(?P<nq>[\"'])(?P<qname>[A-Za-z_][A-Za-z0-9_.\-]{0,63})(?P=nq)"
    r"(?P<qsep>[ \t]*:[ \t]*)(?P<vq>[\"'])(?P<qvalue>[^\"'\r\n]{0,1024})(?P=vq)"
    r"|(?P<name>[A-Za-z_][A-Za-z0-9_.\-]{0,63})(?P<sep>[ \t]*=[ \t]*)"
    r"(?:(?P<evq>[\"'])(?P<eqvalue>[^\"'\r\n]{0,1024})(?P=evq)"
    r"|(?P<value>[^\s\"',;&}\])]{1,1024}))"
    r")"
)

# Names whose value is a credential, after ``_normal_name``.
_CREDENTIAL_NAMES = frozenset(
    {
        "access_token",
        "api_key",
        "api_secret",
        "apikey",
        "auth_token",
        "authorization",
        "aws_secret_access_key",
        "aws_session_token",
        "bearer_token",
        "client_secret",
        "id_token",
        "passwd",
        "password",
        "private_key",
        "proxy_authorization",
        "refresh_token",
        "secret",
        "secret_key",
        "session_token",
        "x_api_key",
    }
)
_CREDENTIAL_SUFFIXES = (
    "_access_token",
    "_api_key",
    "_apikey",
    "_auth_token",
    "_passwd",
    "_password",
    "_private_key",
    "_refresh_token",
    "_secret",
    "_secret_key",
    "_session_token",
)
# A value that only names an auth scheme belongs to ``_AUTH_SCHEME``.
_SCHEME_WORDS = frozenset({"bearer", "basic", "token"})
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _normal_name(name: str) -> str:
    leaf = name.strip().rsplit(".", 1)[-1]
    snake = _CAMEL_BOUNDARY.sub("_", leaf).lower()
    return snake.replace("-", "_").replace(" ", "_")


def is_credential_name(name: object) -> bool:
    """Whether ``name`` names a credential: ``api_key``, ``Authorization``,
    ``OPENAI_API_KEY``, ``clientSecret``, ``x-api-key`` and the like.

    Read on the last dotted part, in any case, with camelCase and ``-`` read
    as snake case. Plain ``key`` and ``token`` do not count: in logs they
    are usually a cache key or a token count.
    """
    if not isinstance(name, str) or not name or len(name) > 128:
        return False
    normal = _normal_name(name)
    return normal in _CREDENTIAL_NAMES or normal.endswith(_CREDENTIAL_SUFFIXES)


# Punctuation that ends a sentence after a plain word ("the bearer is.").
_TRAILING = ".,;:!?)]"


def _mask_auth_scheme(match: re.Match[str]) -> str:
    whole: str = match[0]
    word = match["value"].rstrip(_TRAILING)
    if word.isalpha() and len(word) < 20 and "=" not in match["sep"]:
        return whole
    return f"{match['scheme']}{match['sep']}{MASK}"


def _mask_assignment(match: re.Match[str]) -> str:
    whole: str = match[0]
    if match["qname"] is not None:
        name, value, quote = match["qname"], match["qvalue"], match["vq"]
        head = f"{match['nq']}{name}{match['nq']}{match['qsep']}"
    else:
        name = match["name"]
        if match["evq"] is not None:
            value, quote = match["eqvalue"], match["evq"]
        else:
            value, quote = match["value"], ""
        head = f"{name}{match['sep']}"
    if not is_credential_name(name):
        return whole
    if (
        not value
        or value == MASK
        or value.startswith(_URL_MASK)
        or value.lower() in _SCHEME_WORDS
    ):
        return whole
    return f"{head}{quote}{MASK}{quote}"


def scrub_text(text: str, *, marker_format: str | None = None) -> str:
    """Return ``text`` with every credential it carries masked."""
    if not isinstance(text, str) or len(text) < 8:
        return text
    if marker_format is not None:
        for kind, pattern in _NAMED_TOKEN_SHAPES:
            text = pattern.sub(marker_format.format(kind), text)
        return redact_credential_urls(text)
    text = redact_credential_urls(text)
    for pattern, replacement in _TOKEN_SHAPES:
        text = pattern.sub(replacement, text)
    text = _AUTH_SCHEME.sub(_mask_auth_scheme, text)
    return _ASSIGNMENT.sub(_mask_assignment, text)


def scrub_value(
    value,
    *,
    mask_names: bool = True,
    mask_credential_keys: bool | None = None,
    max_depth: int = _MAX_DEPTH,
    max_nodes: int = _MAX_NODES,
):
    """Return ``value`` with credentials masked, without changing it in place.

    Text is masked with :func:`scrub_text`. In a mapping, the value of a
    credential name becomes ``***`` when ``mask_names`` is true (log fields);
    error payloads pass ``mask_names=False`` so a field called ``api_key``
    keeps its message. A container deeper than ``max_depth``, or past the
    ``max_nodes`` budget, becomes ``***``: never passed on unchecked. A
    container that holds itself becomes ``[Cycle]`` there. Anything with
    nothing to mask is returned as the same object (a ``str`` subclass such
    as DRF's ``ErrorDetail`` keeps its type and code).
    """
    if mask_credential_keys is not None:
        mask_names = mask_credential_keys
    budget = [max_nodes]
    path: set[int] = set()

    def walk(item, depth):
        budget[0] -= 1
        if isinstance(item, str):
            scrubbed = scrub_text(item)
            return item if scrubbed == item else scrubbed
        if not isinstance(item, (Mapping, list, tuple)):
            return item
        if id(item) in path:
            return _CYCLE
        if depth >= max_depth or budget[0] < 0:
            return MASK
        path.add(id(item))
        try:
            if isinstance(item, Mapping):
                result, changed = {}, False
                for key, child in item.items():
                    if (
                        mask_names
                        and is_credential_name(key)
                        and child not in (None, "")
                    ):
                        result[key] = MASK
                    else:
                        result[key] = walk(child, depth + 1)
                    changed = changed or result[key] is not child
                return result if changed else item
            items = [walk(child, depth + 1) for child in item]
            if all(new is old for new, old in zip(items, item, strict=True)):
                return item
            return tuple(items) if isinstance(item, tuple) else items
        finally:
            path.discard(id(item))

    return walk(value, 0)


def scrub_error_payload(data):
    """Mask credentials in an API error body's text; field names and the
    body's shape are kept. Bounds are wide: a bulk validation error can list
    thousands of rows."""
    return scrub_value(data, mask_names=False, max_nodes=1_000_000)


# What a log entry says when its fields could not be checked.
WITHHELD = "log entry withheld: credential scrubbing failed"
# Fields a withheld entry keeps: none of them carries caller text.
_WITHHELD_KEEPS = ("timestamp", "level", "logger", "logger_name")


def scrub_credentials_processor(logger, method_name, event_dict):
    """structlog processor: mask credentials in every field of a log entry.

    Runs after ``PositionalArgumentsFormatter`` and ``format_exc_info``, so
    the formatted message and the exception text are both covered. Fields
    whose names start with ``_`` are structlog's own (``_record``) and are
    left alone. If checking fails, the entry is withheld (its text fields
    are dropped) rather than logged unchecked; logging itself never fails.
    """
    try:
        for key, value in list(event_dict.items()):
            if isinstance(key, str) and key.startswith("_"):
                continue
            if is_credential_name(key) and value not in (None, ""):
                event_dict[key] = MASK
            elif isinstance(value, (str, Mapping, list, tuple)):
                event_dict[key] = scrub_value(value)
        return event_dict
    except Exception:  # noqa: BLE001 - fail closed, never break the caller's log call
        withheld = {
            key: value
            for key, value in event_dict.items()
            if (isinstance(key, str) and key.startswith("_")) or key in _WITHHELD_KEEPS
        }
        withheld["event"] = WITHHELD
        return withheld


def scrubbed_record_copy(record: logging.LogRecord) -> logging.LogRecord:
    """A copy of ``record`` whose message has credentials masked.

    For handlers that read a record directly rather than through the
    structured formatter, such as the OTLP log handler. The record itself is
    never changed: later handlers and Sentry's logging integration read it
    after this one. The copy carries the formatted message and no arguments;
    if the message cannot be checked, it says so instead.
    """
    clone = copy.copy(record)
    try:
        if isinstance(record.msg, Mapping):
            # A structlog entry handed to stdlib (wrap_for_formatter).
            clone.msg = scrub_value(record.msg)
            return clone
        clone.msg = scrub_text(record.getMessage())
        clone.args = None
    except Exception:  # noqa: BLE001 - fail closed: never pass the text on unchecked
        clone.msg = WITHHELD
        clone.args = None
        clone.exc_info = None
        clone.exc_text = None
    return clone


def scrub_log_attributes(attributes):
    """Mask credentials in a log record's exported attributes (extra fields,
    exception message and stack trace). Fails closed to no attributes."""
    try:
        scrubbed = scrub_value(attributes)
    except Exception:  # noqa: BLE001 - fail closed: drop, never export unchecked
        return {}
    return scrubbed if isinstance(scrubbed, Mapping) else {}


__all__ = [
    "MARKER_FORMAT",
    "MASK",
    "WITHHELD",
    "is_credential_name",
    "scrub_credentials_processor",
    "scrub_error_payload",
    "scrub_log_attributes",
    "scrub_text",
    "scrub_value",
    "scrubbed_record_copy",
]
