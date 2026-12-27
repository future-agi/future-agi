"""Link tokens in request paths are logged as "[token]".

Activation, password-reset and invitation links carry a one-time token in the
URL path, as do public shared links, outside review links and hosted harness
ingress. Every
request logger the application controls, and the request span, records that
segment as "[token]"; other paths are logged unchanged.
"""

import importlib
import logging
import time
from unittest.mock import MagicMock

import pytest
import structlog
from django.http import HttpRequest, HttpResponse
from django.test import RequestFactory
from django.urls import resolve
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from structlog.testing import capture_logs

from tfc.utils.path_redaction import (
    REQUEST_LOGGERS,
    TOKEN_PATH_FILTER,
    install_request_log_filter,
    redact_token_path,
)

# Synthetic values shaped like the real ones: a base64 account id, an account
# token ("<timestamp>-<hash>") and a Fernet-style reset token.
UID = "NWYxZThhM2ItN2Q2Yy00ZTJm"
TOKENS = {
    "activate": "c9k2t1-5f1e8a3b7d6c4e2f9a1b0c3d",
    "password-reset-confirm": "gAAAAABnSyntheticResetValue_x-Yz0123456789abcdef==",
    "accept-invitation": "d0m3q8-0a1b2c3d4e5f60718293a4b5",
}
ROUTES = list(TOKENS.items())
RESET_TOKEN = TOKENS["password-reset-confirm"]
# Synthetic url-safe tokens for the shared trace link and the harness ingress.
SHARE_TOKEN = "q7Vb2kXo9TzR4mWn8sLc1yHd6pEa3uJf0gKi5tNw"
INGRESS_TOKEN = "hx_3fK9aQ2mZ7rT1vB8nL4cW6yE0pD5sG"
TRACE_ID = "6f1c2a9e-4b7d-4e2f-9a1b-0c3d5e7f9a1b"
# Each capability route and its logged form; the segments after the token stay.
CAPABILITY_PATHS = [
    (f"/tracer/shared/{SHARE_TOKEN}/", "/tracer/shared/[token]/"),
    (f"/tracer/shared/{SHARE_TOKEN}/sidebar/", "/tracer/shared/[token]/sidebar/"),
    (
        f"/tracer/shared/{SHARE_TOKEN}/traces/{TRACE_ID}/",
        f"/tracer/shared/[token]/traces/{TRACE_ID}/",
    ),
    (
        f"/simulate/api/harness/ingress/{INGRESS_TOKEN}/",
        "/simulate/api/harness/ingress/[token]/",
    ),
    (
        f"/simulate/api/harness/ingress/{INGRESS_TOKEN}/v1/chat/completions",
        "/simulate/api/harness/ingress/[token]/v1/chat/completions",
    ),
    (f"/model-hub/review-links/{SHARE_TOKEN}/", "/model-hub/review-links/[token]/"),
    (
        f"/model-hub/review-links/{SHARE_TOKEN}/items/{TRACE_ID}/",
        f"/model-hub/review-links/[token]/items/{TRACE_ID}/",
    ),
    (f"/review/{SHARE_TOKEN}", "/review/[token]"),
]


class _MessageList(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


@pytest.mark.parametrize("route, token", ROUTES)
def test_each_emailed_link_route_is_redacted(route, token):
    path = f"/accounts/{route}/{UID}/{token}/"

    assert redact_token_path(path) == f"/accounts/{route}/{UID}/[token]/"


@pytest.mark.parametrize("route, token", ROUTES)
def test_redaction_inside_a_request_line_or_url(route, token):
    line = f"POST /accounts/{route}/{UID}/{token}/ HTTP/1.1"
    url = f"https://app.example.com/accounts/{route}/{UID}/{token}"

    assert redact_token_path(line) == f"POST /accounts/{route}/{UID}/[token]/ HTTP/1.1"
    assert redact_token_path(url) == (
        f"https://app.example.com/accounts/{route}/{UID}/[token]"
    )


@pytest.mark.parametrize("path, logged", CAPABILITY_PATHS)
def test_each_capability_link_route_is_redacted(path, logged):
    assert redact_token_path(path) == logged


def test_capability_link_redaction_inside_a_url_or_request_line():
    url = f"https://app.example.com/tracer/shared/{SHARE_TOKEN}/sidebar/?trace_id=1"
    line = f"POST /simulate/api/harness/ingress/{INGRESS_TOKEN}/v1/messages HTTP/1.1"

    assert redact_token_path(url) == (
        "https://app.example.com/tracer/shared/[token]/sidebar/?trace_id=1"
    )
    assert redact_token_path(line) == (
        "POST /simulate/api/harness/ingress/[token]/v1/messages HTTP/1.1"
    )


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/health/?detail=true",
        "/accounts/token/",
        "/accounts/logout/",
        "/accounts/password-reset-initiate/",
        "/accounts/activate/",
        f"/accounts/activate/{UID}/",
        "/accounts/organization/invite/",
        "/accounts/notifications/unsubscribe/",
        "/model-hub/datasets/5f1e8a3b/rows/9a1b2c3d/",
        "/model-hub/review-links/",
        f"/model-hub/annotation-queues/{TRACE_ID}/invites/",
        f"/tracer/topics/review/{TRACE_ID}/",
        "/tracer/shared/",
        "/tracer/shared-links/",
        f"/tracer/shared-links/{TRACE_ID}/",
        f"/tracer/trace/{TRACE_ID}/",
        "/simulate/api/harness/ingress/",
        "/simulate/api/harness/github/webhook/",
        "/simulate/api/harness/conversations/",
        f"/simulate/api/harness-environments/{TRACE_ID}/sources/",
    ],
)
def test_ordinary_paths_are_unchanged(path):
    assert redact_token_path(path) == path


def test_filter_rewrites_positional_arguments():
    path = f"/accounts/password-reset-confirm/{UID}/{RESET_TOKEN}/"
    record = logging.LogRecord(
        "django.request",
        logging.WARNING,
        __file__,
        1,
        "%s: %s",
        ("Bad Request", path),
        None,
    )

    assert TOKEN_PATH_FILTER.filter(record) is True
    assert record.getMessage() == (
        f"Bad Request: /accounts/password-reset-confirm/{UID}/[token]/"
    )


def test_filter_rewrites_mapping_arguments():
    path = f"/accounts/accept-invitation/{UID}/{TOKENS['accept-invitation']}/"
    record = logging.LogRecord(
        "access",
        logging.INFO,
        __file__,
        1,
        '"%(method)s %(path)s"',
        ({"method": "GET", "path": path},),
        None,
    )

    TOKEN_PATH_FILTER.filter(record)

    assert record.getMessage() == f'"GET /accounts/accept-invitation/{UID}/[token]/"'


def test_app_startup_attaches_the_filter_to_the_request_loggers():
    # Attached by TfcConfig.ready(), before this test calls anything.
    assert {"django.request", "django.server", "granian.access"} == set(REQUEST_LOGGERS)
    for name in REQUEST_LOGGERS:
        assert TOKEN_PATH_FILTER in logging.getLogger(name).filters


@pytest.mark.parametrize(
    "path, logged",
    [
        *CAPABILITY_PATHS[-3:-1],
        (
            f"/accounts/password-reset-confirm/{UID}/{RESET_TOKEN}/",
            f"/accounts/password-reset-confirm/{UID}/[token]/",
        ),
    ],
)
def test_the_server_access_log_shows_the_placeholder(path, logged):
    from granian.log import DEFAULT_ACCESSLOG_FMT, log_request_builder

    lines = _MessageList()
    logger = logging.getLogger("granian.access")
    disabled, level = logger.disabled, logger.level
    logger.disabled = False
    logger.setLevel(logging.INFO)
    logger.addHandler(lines)
    try:
        log_request_builder(DEFAULT_ACCESSLOG_FMT)(
            time.time(),
            time.perf_counter(),
            {
                "addr_remote": "127.0.0.1",
                "path": path,
                "qs": "",
                "method": "GET",
                "scheme": "http",
                "protocol": "HTTP/1.1",
                "headers": lambda name: None,
            },
            200,
        )
    finally:
        logger.removeHandler(lines)
        logger.setLevel(level)
        logger.disabled = disabled

    (line,) = lines.messages
    assert f"GET {logged} HTTP/1.1" in line


def test_installing_again_keeps_one_filter_per_logger():
    install_request_log_filter()
    install_request_log_filter()

    for name in REQUEST_LOGGERS:
        assert logging.getLogger(name).filters.count(TOKEN_PATH_FILTER) == 1


def test_request_event_shows_the_placeholder():
    from tfc.logging.middleware import CallbackRequestMiddleware

    path = f"/accounts/password-reset-confirm/{UID}/{RESET_TOKEN}/"
    request = RequestFactory().post(path)

    assert CallbackRequestMiddleware.format_request(request) == (
        f"POST /accounts/password-reset-confirm/{UID}/[token]/"
    )


@pytest.mark.parametrize("path", ["/model-hub/skills/", "/model-hub/skills"])
@pytest.mark.parametrize("name", ["content_search", "contentsearch", "q"])
def test_request_event_drops_any_query_on_the_skills_collection(path, name):
    from tfc.logging.middleware import CallbackRequestMiddleware

    request = RequestFactory().get(path, {name: "synthetic-phrase-marker"})

    assert CallbackRequestMiddleware.format_request(request) == f"GET {path}"


def test_request_event_keeps_the_query_elsewhere():
    from tfc.logging.middleware import CallbackRequestMiddleware

    request = RequestFactory().get("/model-hub/skills/library/", {"page": "2"})

    assert CallbackRequestMiddleware.format_request(request) == (
        "GET /model-hub/skills/library/?page=2"
    )


def test_request_context_path_shows_the_placeholder():
    from tfc.telemetry.middleware import OTelContextMiddleware

    seen: dict = {}

    def respond(request: HttpRequest) -> HttpResponse:
        seen.update(structlog.contextvars.get_contextvars())
        return HttpResponse()

    token = TOKENS["activate"]
    request = RequestFactory().get(f"/accounts/activate/{UID}/{token}/")
    structlog.contextvars.clear_contextvars()
    try:
        OTelContextMiddleware(respond)(request)
    finally:
        structlog.contextvars.clear_contextvars()

    assert seen["http_path"] == f"/accounts/activate/{UID}/[token]/"


def _span_attributes(span: MagicMock) -> dict:
    return dict(call.args for call in span.set_attribute.call_args_list)


def test_request_span_attributes_show_the_placeholder():
    from tfc.telemetry.middleware import OTelContextMiddleware

    path = f"/accounts/password-reset-confirm/{UID}/{RESET_TOKEN}/"
    redacted = f"/accounts/password-reset-confirm/{UID}/[token]/"
    span = MagicMock()

    OTelContextMiddleware(lambda r: HttpResponse())._capture_request(
        span, RequestFactory().get(path)
    )

    attributes = _span_attributes(span)
    assert attributes["http.route"] == redacted
    assert attributes["http.url"].endswith(redacted)
    assert RESET_TOKEN not in str(attributes)


# The span name keeps the first 47 characters of a longer path, so these paths
# are short enough that "[token]" is inside the kept part.
@pytest.mark.parametrize(
    "path, token, logged",
    [
        (
            f"/accounts/password-reset-confirm/MTIz/{RESET_TOKEN}/",
            RESET_TOKEN,
            "/accounts/password-reset-confirm/MTIz/[token]/",
        ),
        (
            f"/tracer/shared/{SHARE_TOKEN}/sidebar/",
            SHARE_TOKEN,
            "/tracer/shared/[token]/sidebar/",
        ),
    ],
)
def test_span_name_and_target_show_the_placeholder(path, token, logged):
    from tfc.telemetry.naming import django_request_hook, django_response_hook

    request = RequestFactory().get(path)
    request.resolver_match = resolve(path)
    span = MagicMock()
    span.is_recording.return_value = True

    django_request_hook(span, request)
    django_response_hook(span, request, HttpResponse())

    assert _span_attributes(span)["http.target"] == logged
    span.update_name.assert_called_once()
    name = span.update_name.call_args.args[0]
    assert name.startswith(f"GET {logged} → ")
    assert token[:8] not in name
    assert token[:8] not in str(_span_attributes(span))


@pytest.mark.django_db
def test_reset_link_request_logs_the_placeholder(
    api_client, user, settings, monkeypatch
):
    # A module logger cached by an earlier test bypasses capture_logs, so the
    # request middleware gets a fresh one for this test.
    request_events = importlib.import_module("django_structlog.middlewares.request")
    monkeypatch.setattr(
        request_events, "logger", structlog.get_logger(request_events.__name__)
    )
    settings.MIDDLEWARE = [
        *settings.MIDDLEWARE,
        "tfc.telemetry.middleware.OTelContextMiddleware",
        "tfc.logging.middleware.CallbackRequestMiddleware",
    ]
    uid = urlsafe_base64_encode(force_bytes(user.pk))
    path = f"/accounts/password-reset-confirm/{uid}/{RESET_TOKEN}/"
    redacted = f"/accounts/password-reset-confirm/{uid}/[token]/"
    django_lines = _MessageList()
    request_logger = logging.getLogger("django.request")
    request_logger.addHandler(django_lines)
    try:
        with capture_logs() as events:
            response = api_client.post(
                path,
                {"new_password": "Synthetic-1a!", "repeat_password": "Synthetic-1a!"},
                format="json",
            )
    finally:
        request_logger.removeHandler(django_lines)

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    # The request events from the structlog request middleware.
    assert RESET_TOKEN not in str(events)
    assert redacted in str(events)
    # Django's own "Bad Request: <path>" line.
    assert django_lines.messages
    assert not [line for line in django_lines.messages if RESET_TOKEN in line]
    assert [line for line in django_lines.messages if redacted in line]


@pytest.mark.django_db
def test_a_refused_sign_in_scope_logs_the_placeholder(
    organization, workspace, monkeypatch
):
    from accounts import authentication
    from accounts.models.user import User
    from accounts.tests.test_rbac_regressions import _viewer_client

    # As above: a fresh logger, so capture_logs sees its events.
    monkeypatch.setattr(
        authentication, "logger", structlog.get_logger(authentication.__name__)
    )
    path = f"/tracer/shared/{SHARE_TOKEN}/"
    person = User.objects.create_user(
        email="no-organization@example.com",
        password="Synthetic-1a!",
        name="No Organization",
        config={},
    )
    auth = authentication.APIKeyAuthentication()
    request = RequestFactory().get(path)
    viewer = _viewer_client(organization, workspace)
    with capture_logs() as events:
        with pytest.raises(PermissionDenied):
            auth._set_workspace_context(request, person)
        with pytest.raises(PermissionDenied):
            auth._resolve_workspace_access(request, person, organization, False)
        assert viewer.post(path).status_code == status.HTTP_403_FORBIDDEN

    refused = {e["reason"]: e["path"] for e in events if e["event"] == "access_denied"}
    assert refused == dict.fromkeys(
        ("no_organization", "not_an_organization_member", "read_only"),
        "/tracer/shared/[token]/",
    )
