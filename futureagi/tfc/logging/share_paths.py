"""Redact the trace share bearer in request paths and URLs before they are emitted.

The public share resolver carries its bearer as a path segment
(tracer/urls.py: shared/<token>/, shared/<token>/sidebar/ and
shared/<token>/traces/<trace_id>/, mounted at tracer/), and the SPA viewer page
/shared/<token> reaches the backend in the Referer of its API calls. Hash-only
storage does not keep that bearer out of request logs, access logs, spans or
analytics, so every sink that names a request path or URL passes it through
redact_share_path first. The match is the route's URL shape, not resolution:
request_started and the access logs run before or outside URL resolution.

Composes with the checkout session redaction (tfc.logging.checkout); callers
apply both. Other routes and every other segment (the trace ID included) are
returned unchanged.
"""

import logging
import re

REDACTED = "[redacted]"

# A path separator, literal or percent-encoded (a share URL inside a query).
_SEP = r"(?:/|%2[Ff])"
# The bearer segment: up to the next separator, query, fragment or delimiter.
# A route template ({token}, <str:token>) is not a bearer and stays readable.
_SEGMENT = r"(?:[^/?#&\s\"'<>{}%]|%(?!2[Ff]))+"
# The API route, wherever it is mounted (a script prefix included).
_API_ROUTE = re.compile(rf"({_SEP}tracer{_SEP}shared{_SEP}){_SEGMENT}", re.I)
# The SPA page: /shared/ only at the start of a path, after a request line,
# delimiter or query "=", or right after an absolute URL's authority.
_PAGE_ROUTE = re.compile(
    r"((?:^|[\s\"'=(,;]|(?:://|%3[Aa]%2[Ff]%2[Ff])[^/\s?#\"'%]*)"
    rf"{_SEP}shared{_SEP}){_SEGMENT}",
    re.I,
)
_REPLACEMENT = r"\1" + REDACTED
_ACCESS_LOGGERS = ("granian.access", "django.server", "django.request")


def redact_share_path(text):
    """text with every share route's bearer segment replaced, else text.

    Literal, absolute-URL, query-bearing and percent-encoded spellings are
    matched. Anything else (non-text included) is returned as the same object.
    """
    if type(text) is not str or "shared" not in text.lower():
        return text
    result = _PAGE_ROUTE.sub(_REPLACEMENT, _API_ROUTE.sub(_REPLACEMENT, text))
    return text if result == text else result


def redact_share_payload(value):
    """A copy of value with share bearers redacted in every nested string.

    Dicts, lists and tuples are rebuilt only where something changed; keys
    and nontext values keep their identity.
    """
    if type(value) is str:
        return redact_share_path(value)
    if type(value) is dict:
        safe = {key: redact_share_payload(item) for key, item in value.items()}
        changed = any(safe[key] is not item for key, item in value.items())
        return safe if changed else value
    if type(value) in (list, tuple):
        safe_seq = [redact_share_payload(item) for item in value]
        if all(new is old for new, old in zip(safe_seq, value, strict=True)):
            return value
        return safe_seq if type(value) is list else tuple(safe_seq)
    return value


class SharePathFilter(logging.Filter):
    """Redact share bearers in an access/request log record's message arguments.

    Attached to the access loggers and django.request ("Forbidden: <path>")
    only. Nontext arguments retain identity; redaction copies the arguments.
    """

    def filter(self, record):
        args = record.args
        if type(args) in (dict, tuple):
            safe = redact_share_payload(args)
            if safe is not args:
                record.args = safe
        if type(record.msg) is str:
            record.msg = redact_share_path(record.msg)
        return True


def install_share_path_filters():
    """Add SharePathFilter to the access and request loggers (idempotent)."""
    for name in _ACCESS_LOGGERS:
        logger = logging.getLogger(name)
        if not any(type(item) is SharePathFilter for item in logger.filters):
            logger.addFilter(SharePathFilter())
