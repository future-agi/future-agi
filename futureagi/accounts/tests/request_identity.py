"""Request-identity context for log tests of the sign-up and auth flows.

``BindRequestIdentityMiddleware`` binds the same structlog context keys the
telemetry middleware, django-structlog's request middleware and the request
signal bind, with synthetic values, so a test sees what a production request
carries. After the view it logs one control event from a logger outside the
auth flows, which must keep that context.

``configured_capture`` captures through the configured processor chain, so the
scrub runs where production runs it.
"""

import structlog
from structlog.testing import capture_logs

from tfc.logging.config import get_processors
from tfc.logging.processors import AUTH_FLOW_LOGGERS, REQUEST_IDENTITY_KEYS

CONTROL_LOGGER = "accounts.tests.request_identity"
CONTROL_EVENT = "request_identity_control"

# Synthetic values, distinct from anything a test posts, so a leak is clear.
REQUEST_IDENTITY = {
    "client_ip": "192.0.2.41",
    "ip": "192.0.2.42",
    "user_email": "bound-context-person@example.test",
    "http_path": "/accounts/bound-context-path-marker/",
}

_control_logger = structlog.get_logger(CONTROL_LOGGER)


def bind_request_identity():
    structlog.contextvars.bind_contextvars(**REQUEST_IDENTITY)


def log_control_event():
    _control_logger.info(CONTROL_EVENT)


class BindRequestIdentityMiddleware:
    """Innermost test middleware: bind request identity, run the view, then log
    the control event in the same request context."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        bind_request_identity()
        response = self.get_response(request)
        log_control_event()
        return response


def configured_capture():
    """``capture_logs`` over the configured chain. Level filtering is left out:
    it reads the test run's logger levels, which are not under test here."""
    chain = [p for p in get_processors() if p is not structlog.stdlib.filter_by_level]
    return capture_logs(processors=chain)


def auth_flow_records(logs):
    return [entry for entry in logs if entry.get("logger") in AUTH_FLOW_LOGGERS]


def assert_no_request_identity(records, *extra_values):
    """No record names the request's person, by key or by value."""
    assert records
    for entry in records:
        for key in REQUEST_IDENTITY_KEYS:
            assert key not in entry, (entry["event"], key)
        rendered = str(entry)
        for value in (*REQUEST_IDENTITY.values(), *extra_values):
            assert value not in rendered, (entry["event"], value)


def assert_control_keeps_request_identity(logs):
    """The positive control: a logger outside the auth flows still gets the
    bound context, so the scrub is scoped and the context was really bound."""
    (control,) = [entry for entry in logs if entry["event"] == CONTROL_EVENT]
    assert control["logger"] == CONTROL_LOGGER
    for key, value in REQUEST_IDENTITY.items():
        assert control[key] == value
