"""Insights requests keep the customer's trace text out of telemetry and request logs."""

import json
import re
from unittest.mock import MagicMock

import pytest
from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponse
from django.test import RequestFactory
from django.urls import URLResolver, get_resolver

from tfc.logging.middleware import CallbackRequestMiddleware
from tfc.logging.sentry import _is_telemetry_url
from tfc.telemetry.middleware import OTelContextMiddleware, is_sensitive_body_path
from tfc.utils.private_paths import INSIGHTS_PATH_PREFIXES, is_insights_path

MARKER = "insights-private-marker-7f3a"
RUN = "00000000-0000-0000-0000-000000000001"

# Every live Insights route family, including the forms a prefix list can miss:
# rows/export/control/start, the report draft/preview/config/run routes, the
# evidence broker (no trailing slash) and a path without its trailing slash.
INSIGHTS_ROUTES = [
    "/tracer/instant-eval/runs/",
    "/tracer/instant-eval/estimate/",
    "/tracer/instant-eval/start/",
    "/tracer/instant-eval/summary/",
    "/tracer/instant-eval/rows/",
    "/tracer/instant-eval/export/",
    "/tracer/instant-eval/control/",
    "/tracer/insights/draft/",
    "/tracer/insights/preview/",
    "/tracer/insights/estimate/",
    f"/tracer/insights/configs/{RUN}/",
    f"/tracer/insights/runs/{RUN}/ask/",
    f"/tracer/insights/runs/{RUN}/units/",
    f"/tracer/insights/runs/{RUN}/media/",
    "/tracer/internal/insights/evidence/manifest",
    "/tracer/internal/insights/evidence/fields",
    "/tracer/why/events/",
    "/tracer/why/explanations/",
    "/tracer/why",
    "/tracer/why.json",
    "/tracer/topics/overview/",
    f"/tracer/v1/projects/{RUN}/topics/",
    f"/simulate/v3/test-executions/{RUN}/insights/runs/",
    f"/simulate/v3/test-executions/{RUN}/insights/runs/{RUN}/ask/",
]

OTHER_ROUTES = [
    "/tracer/eval-task/list_eval_tasks/",
    "/tracer/insights-archive/",
    "/tracer/whyx/",
    "/tracer/project/",
    f"/tracer/v1/projects/{RUN}/attachments/uploads",
    f"/simulate/v3/test-executions/{RUN}/calls/",
]

INSIGHTS_VIEW_MODULES = (
    "tracer.views.insights",
    "tracer.views.insights_evidence",
    "tracer.views.instant_eval",
    "tracer.views.instant_eval_scale",
    "tracer.views.run_insights",
    "tracer.views.topics",
    "tracer.views.why",
)


@pytest.mark.parametrize("path", INSIGHTS_ROUTES)
def test_every_insights_route_is_private(path):
    assert is_insights_path(path)
    assert is_sensitive_body_path(path)


@pytest.mark.parametrize("path", OTHER_ROUTES)
def test_a_neighbouring_route_is_not_insights(path):
    assert not is_insights_path(path)


def _routes(patterns, prefix=""):
    for entry in patterns:
        route = getattr(entry.pattern, "_route", None)
        text = route if route is not None else str(entry.pattern).strip("^$")
        if isinstance(entry, URLResolver):
            yield from _routes(entry.url_patterns, prefix + text)
        else:
            yield prefix + text, entry.callback


def _view_module(callback):
    view = (
        getattr(callback, "view_class", None)
        or getattr(callback, "cls", None)
        or callback
    )
    return view.__module__


def test_every_route_served_by_an_insights_view_is_private():
    """A route added later to an Insights view module fails here until it is
    covered, so the private list cannot fall behind the URL configuration."""
    served = [
        "/" + re.sub(r"<[^>]+>", "x", route)
        for route, callback in _routes(get_resolver().url_patterns)
        if _view_module(callback).startswith(INSIGHTS_VIEW_MODULES)
    ]

    assert len(served) >= 15
    assert [path for path in served if not is_insights_path(path)] == []


def _span_attributes(request):
    span = MagicMock()
    OTelContextMiddleware(lambda request: None)._capture_request(span, request)
    return {call.args[0]: call.args[1] for call in span.set_attribute.call_args_list}


@pytest.mark.parametrize("path", INSIGHTS_ROUTES)
def test_request_telemetry_records_no_insights_query(path):
    attributes = _span_attributes(RequestFactory().get(path, {"split": MARKER}))

    assert "http.query_params" not in attributes
    assert MARKER not in repr(attributes)


@pytest.mark.parametrize("path", INSIGHTS_ROUTES)
def test_request_telemetry_records_no_insights_body(path):
    request = RequestFactory().post(
        path, data=json.dumps({"question": MARKER}), content_type="application/json"
    )
    attributes = _span_attributes(request)

    assert "http.request.body" not in attributes
    assert MARKER not in repr(attributes)


def test_request_telemetry_keeps_other_queries():
    attributes = _span_attributes(RequestFactory().get("/tracer/project/", {"q": "x"}))

    assert "http.query_params" in attributes


def test_backend_sentry_drops_insights_bodies():
    assert _is_telemetry_url("https://api.example.test/tracer/instant-eval/start/")
    assert not _is_telemetry_url("https://api.example.test/tracer/project/")


@pytest.mark.parametrize("path", INSIGHTS_ROUTES)
def test_request_log_line_drops_the_insights_query(path):
    request = RequestFactory().get(path, {"split": MARKER})

    assert CallbackRequestMiddleware.format_request(request) == f"GET {path}"


def test_request_log_line_keeps_other_queries():
    request = RequestFactory().get("/tracer/insights-archive/", {"q": "x"})

    assert CallbackRequestMiddleware.format_request(request) == (
        "GET /tracer/insights-archive/?q=x"
    )


def test_request_log_keeps_the_existing_credential_rules():
    callback = RequestFactory().get("/saml2_auth/acs/", {"code": MARKER})
    notification = RequestFactory().get(
        "/accounts/notifications/unsubscribe/", {"token": MARKER}
    )

    assert MARKER not in CallbackRequestMiddleware.format_request(callback)
    assert MARKER not in CallbackRequestMiddleware.format_request(notification)


def test_the_prefixes_cover_whole_namespaces():
    assert INSIGHTS_PATH_PREFIXES == (
        "/tracer/insights/",
        "/tracer/internal/insights/",
        "/tracer/instant-eval/",
        "/tracer/why/",
        "/tracer/topics/",
        "/tracer/v1/projects/*/topics/",
        "/simulate/v3/test-executions/*/insights/",
    )


def test_request_events_log_insights_paths_without_the_query(
    settings, tmp_path, monkeypatch
):
    """request_started and request_finished, through the real logging pipeline."""
    from saml2_auth.tests.log_capture import capture_security_logging

    settings.BASE_DIR = tmp_path
    monkeypatch.setenv("ENV_TYPE", "production")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    middleware = CallbackRequestMiddleware(lambda request: HttpResponse("ok"))
    request = RequestFactory().get("/tracer/instant-eval/summary/", {"split": MARKER})
    request.user = AnonymousUser()

    with capture_security_logging() as logs:
        middleware(request)
        rendered = logs.rendered

    events = [json.loads(line) for line in rendered.splitlines() if line.strip()]
    started = [e for e in events if e.get("event") == "request_started"]
    finished = [e for e in events if e.get("event") == "request_finished"]
    assert [e["request"] for e in started] == ["GET /tracer/instant-eval/summary/"]
    assert finished
    assert MARKER not in rendered
