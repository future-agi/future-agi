"""Bounded diagnostic properties for the ``api_request`` analytics event.

Only fixed identifiers go out: the deployment region, the request id that is
also on the response header and every log line, and for failed responses the
error envelope's ``code`` and an uncaught exception's class name. Messages,
request bodies and response bodies are never read into the event.
"""

import re

import structlog
from django.conf import settings

# Codes and request ids are identifiers. Anything else (a client-chosen
# request id with spaces, a code built from user input) is dropped, not cut.
_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_CODE_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_EXCEPTION_CLASS_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,99}")

# Set by PostHogMiddleware.process_exception for exceptions a view did not
# handle; Django then answers 500 without an error envelope.
EXCEPTION_CLASS_ATTR = "_api_event_exception_class"


def _identifier(value, pattern):
    if isinstance(value, str) and pattern.fullmatch(value):
        return value
    return None


def deployment_region():
    """``us``/``eu`` on hosted deployments; None on self-hosted installs."""
    value = str(getattr(settings, "CLOUD_DEPLOYMENT", "") or "").strip().lower()
    return _identifier(value, _CODE_RE)


def current_request_id():
    """The request id bound for this request's log lines, if it is well formed."""
    value = structlog.contextvars.get_contextvars().get("request_id")
    return _identifier(value, _REQUEST_ID_RE)


def response_error_code(response):
    """The public error envelope's ``code``, for responses that carry one."""
    data = getattr(response, "data", None)
    if not isinstance(data, dict):
        return None
    return _identifier(data.get("code"), _CODE_RE)


def diagnostic_properties(request, response):
    properties = {}
    region = deployment_region()
    if region:
        properties["region"] = region
    request_id = current_request_id()
    if request_id:
        properties["request_id"] = request_id
    if response.status_code >= 400:
        error_code = response_error_code(response)
        if error_code:
            properties["error_code"] = error_code
        exception_class = _identifier(
            getattr(request, EXCEPTION_CLASS_ATTR, None), _EXCEPTION_CLASS_RE
        )
        if exception_class:
            properties["exception_class"] = exception_class
    return properties
