from datetime import UTC
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from django.http import JsonResponse
from django.test import RequestFactory

from tfc.deployment_telemetry.payloads import (
    build_heartbeat_payload,
    build_minimal_registration_payload,
)
from tfc.deployment_telemetry.schema import (
    HEARTBEAT_FIELDS,
    REGISTRATION_FIELDS,
)
from tfc.logging.middleware import CallbackRequestMiddleware
from tfc.logging.sentry import _is_telemetry_url, _scrub_event
from tfc.telemetry.middleware import (
    OTelContextMiddleware,
    is_sensitive_body_path,
    sensitive_path_pattern,
)


def test_otel_does_not_capture_deployment_telemetry_request_body():
    request = RequestFactory().post(
        "/telemetry/register/",
        data='{"users":[{"email":"secret@example.com"}]}',
        content_type="application/json",
    )
    span = MagicMock()

    OTelContextMiddleware(lambda request: None)._capture_request(span, request)

    captured_attributes = [call.args[0] for call in span.set_attribute.call_args_list]
    assert "http.request.body" not in captured_attributes


def test_otel_does_not_capture_agent_secret_values_request_body():
    request = RequestFactory().post(
        "/simulate/api/harness-jobs/secret-values/",
        data='{"environment_values":{"DATABASE_URL":"postgres://u:pw@h/db"}}',
        content_type="application/json",
    )
    span = MagicMock()

    OTelContextMiddleware(lambda request: None)._capture_request(span, request)

    captured_attributes = [call.args[0] for call in span.set_attribute.call_args_list]
    assert "http.request.body" not in captured_attributes


def test_staged_credential_files_are_treated_as_sensitive_bodies():
    request = RequestFactory().post(
        "/simulate/api/harness-jobs/secret-files/",
        data='{"private_key":"-----BEGIN PRIVATE KEY-----x"}',
        content_type="application/json",
    )
    span = MagicMock()

    OTelContextMiddleware(lambda request: None)._capture_request(span, request)

    captured_attributes = [call.args[0] for call in span.set_attribute.call_args_list]
    assert "http.request.body" not in captured_attributes
    event = {
        "request": {
            "url": "https://api.futureagi.com/simulate/api/harness-jobs/secret-files/",
            "data": {"environment_name": "GOOGLE_APPLICATION_CREDENTIALS"},
        },
        "exception": {
            "values": [
                {"stacktrace": {"frames": [{"vars": {"content": "PRIVATE KEY"}}]}}
            ]
        },
    }

    scrubbed = _scrub_event(event)

    assert "data" not in scrubbed["request"]
    assert "vars" not in scrubbed["exception"]["values"][0]["stacktrace"]["frames"][0]


# A transcript import's create body is the raw transcript, before redaction.
ENVIRONMENT = "/simulate/api/harness-environments/3f2b0c1e-5d6a-4b7c-8d9e-0f1a2b3c4d5e"
RAW_TRANSCRIPT = (
    '{"source_kind": "transcript", "transcripts": [{"name": "chat", '
    '"format": "text", "text": "User: write to jane.doe@example.com"}]}'
)


def _captured(path, *, status=None):
    """The span attributes the middleware sets for a JSON POST to ``path``, and
    for its JSON answer with ``status`` when given."""
    request = RequestFactory().post(
        path, data=RAW_TRANSCRIPT, content_type="application/json"
    )
    span = MagicMock()
    middleware = OTelContextMiddleware(lambda request: None)
    middleware._capture_request(span, request)
    if status is not None:
        answer = JsonResponse({"message": "Transcript 1 (jane.doe@example.com)"})
        answer.status_code = status
        middleware._capture_response(span, request, answer, 1.0)
    return [call.args[0] for call in span.set_attribute.call_args_list]


# The bare route at the root mount is the one whose recorded path equals
# request.path, so only the request log's own early return keeps its query out.
@pytest.mark.parametrize("path", ["/tracer/why/compare/", "/tracer/why/compare.json"])
@pytest.mark.parametrize("script_name", ["", "/api"])
@pytest.mark.parametrize("status", [200, 400])
def test_comparison_capture_at_each_mount(
    settings, monkeypatch, path, script_name, status
):
    settings.OTEL_CAPTURE_REQUEST_BODY = True
    settings.OTEL_CAPTURE_RESPONSE_BODY = True
    request = RequestFactory(SCRIPT_NAME=script_name).post(
        path + "?model=sample", data=RAW_TRANSCRIPT, content_type="application/json"
    )
    assert request.path == script_name + path
    span = MagicMock()
    span.is_recording.return_value = True
    monkeypatch.setattr("opentelemetry.trace.get_current_span", lambda: span)
    bound = {}
    monkeypatch.setattr("structlog.contextvars.bind_contextvars", bound.update)
    response = JsonResponse({"model": "sample"}, status=status)
    OTelContextMiddleware(lambda req: response)(request)
    captured = dict(call.args for call in span.set_attribute.call_args_list)
    route = "/tracer/why/compare/"
    assert captured["http.route"] == route
    assert captured["http.url"] == request.build_absolute_uri(route)
    assert captured["http.status_code"] == status
    assert "http.request.body" not in captured
    assert "http.response.body" not in captured
    assert "http.query_params" not in captured
    assert not hasattr(request, "_body")
    assert bound["http_path"] == route
    assert CallbackRequestMiddleware.format_request(request) == f"POST {route}"


def test_otel_never_records_a_transcript_import_or_its_refusal():
    captured = _captured(f"{ENVIRONMENT}/evidence-imports/", status=400)

    assert "http.request.body" not in captured
    assert "http.response.body" not in captured


# Every routed form of a sensitive path: DRF's format suffix, and no trailing
# slash (the body is read before Django redirects it), for every entry.
SLIPPED = [
    f"{ENVIRONMENT}/evidence-imports.json/",
    f"{ENVIRONMENT}/evidence-imports.json",
    f"{ENVIRONMENT}/evidence-imports",
    "/simulate/api/harness-jobs/secret-values.json",
    "/simulate/api/harness-jobs/secret-files",
    "/simulate/api/harness/github/webhook.json/",
]


@pytest.mark.parametrize("path", SLIPPED)
def test_otel_never_records_a_sensitive_path_in_any_routed_form(path):
    captured = _captured(path, status=400)

    assert "http.request.body" not in captured
    assert "http.response.body" not in captured


@pytest.mark.parametrize("path", SLIPPED)
def test_sentry_treats_every_routed_form_as_sensitive(path):
    assert _is_telemetry_url(f"https://api.futureagi.com{path}?page=2")


@pytest.mark.parametrize(
    "path",
    [
        f"{ENVIRONMENT}/evidence-imports-archive/",
        "/simulate/api/harness-jobs/secret-values-history/",
        "/telemetry-settings/",
    ],
)
def test_a_path_that_only_starts_like_a_sensitive_one_is_not(path):
    """The match ends at a segment: another resource sharing the stem is recorded."""
    assert not is_sensitive_body_path(path)


@pytest.mark.parametrize(
    "path",
    [
        "/simulate/api/harness/conversations.json",
        "/simulate/api/harness/conversations",
        "/simulate/api/harness/conversations/c1/messages/",
    ],
)
def test_an_entry_added_later_covers_every_routed_form(path):
    """An entry needs no pattern of its own: each is built the same way."""
    pattern = sensitive_path_pattern("/simulate/api/harness/conversations/")

    assert pattern.match(path)
    assert not pattern.match("/simulate/api/harness/conversations-archive/")


def test_otel_still_records_an_environments_other_bodies():
    """The id stands for one path segment, not everything below the environment."""
    captured = _captured(f"{ENVIRONMENT}/runs/", status=400)

    assert "http.request.body" in captured
    assert "http.response.body" in captured


def test_sentry_scrubs_a_transcript_import_request_and_frame_variables():
    event = {
        "request": {
            "url": f"https://api.futureagi.com{ENVIRONMENT}/evidence-imports/",
            "data": {"transcripts": [{"text": "User: jane.doe@example.com"}]},
        },
        "exception": {
            "values": [{"stacktrace": {"frames": [{"vars": {"body": "jane.doe"}}]}}]
        },
    }

    scrubbed = _scrub_event(event)

    assert "data" not in scrubbed["request"]
    assert "vars" not in scrubbed["exception"]["values"][0]["stacktrace"]["frames"][0]


@pytest.mark.parametrize(
    "suffix",
    [
        "harness/conversations/{id}/events/",
        "harness/conversations/{id}/session-store/append/",
        "agent-fix-engine/{id}/v1/chat/completions",
        "agent-fix-engine/{id}/check-runs/",
        "agent-reading-model/v1/messages",
        "agent-reading-model/v1/chat/completions",
    ],
)
def test_guest_and_fix_engine_bodies_stay_off_spans_and_sentry(suffix):
    path = "/simulate/api/" + suffix.format(id=uuid4())
    request = RequestFactory().post(
        path,
        data='{"events":[{"type":"tool_result","text":"the customer said"}]}',
        content_type="application/json",
    )
    span = MagicMock()

    OTelContextMiddleware(lambda request: None)._capture_request(span, request)

    captured_attributes = [call.args[0] for call in span.set_attribute.call_args_list]
    assert "http.request.body" not in captured_attributes
    event = {
        "request": {
            "url": f"https://api.futureagi.com{path}",
            "data": {"events": [{"text": "the customer said"}]},
        },
        "exception": {
            "values": [
                {"stacktrace": {"frames": [{"vars": {"text": "the customer said"}}]}}
            ]
        },
    }

    scrubbed = _scrub_event(event)

    assert "data" not in scrubbed["request"]
    assert "vars" not in scrubbed["exception"]["values"][0]["stacktrace"]["frames"][0]


def test_otel_redacts_secret_value_maps_in_any_request_body():
    request = RequestFactory().post(
        "/simulate/api/run-tests/rerun/",
        data=(
            '{"environment_values":{"DATABASE_URL":"postgres://u:pw@h/db"},'
            '"credential_values":{"SLACK_WEBHOOK":"https://hooks.example/x"},'
            '"name":"kept"}'
        ),
        content_type="application/json",
    )
    span = MagicMock()

    OTelContextMiddleware(lambda request: None)._capture_request(span, request)

    bodies = [
        call.args[1]
        for call in span.set_attribute.call_args_list
        if call.args[0] == "http.request.body"
    ]
    assert len(bodies) == 1
    assert "postgres://" not in bodies[0]
    assert "hooks.example" not in bodies[0]
    assert '"environment_values": "[REDACTED]"' in bodies[0]
    assert '"credential_values": "[REDACTED]"' in bodies[0]
    assert "kept" in bodies[0]


def test_sentry_scrubs_deployment_telemetry_request_data_and_frame_variables():
    event = {
        "request": {
            "url": "https://api.futureagi.com/telemetry/register/",
            "data": {"users": [{"email": "secret@example.com"}]},
        },
        "exception": {
            "values": [
                {
                    "stacktrace": {
                        "frames": [{"vars": {"payload": "secret@example.com"}}]
                    }
                }
            ]
        },
    }

    scrubbed = _scrub_event(event)

    assert "data" not in scrubbed["request"]
    assert "vars" not in scrubbed["exception"]["values"][0]["stacktrace"]["frames"][0]


def test_sentry_scrubs_outbound_telemetry_request_breadcrumb_body():
    """The HTTP-integration breadcrumb for the outbound POST to /telemetry/
    register/ carries the registration body in ``data.body``. The earlier
    scrubber only walked the inbound ``request.url``, so the registration
    payload leaked to Sentry via this back channel even though the inbound
    request body was stripped."""
    event = {
        "breadcrumbs": {
            "values": [
                {
                    "category": "httplib",
                    "data": {
                        "url": "https://api.futureagi.com/telemetry/register/",
                        "method": "POST",
                        "body": '{"users":[{"email":"secret@example.com"}]}',
                    },
                },
                {
                    "category": "httplib",
                    "data": {
                        "url": "https://api.futureagi.com/some/other/endpoint",
                        "method": "POST",
                        "body": '{"keep":"me"}',
                    },
                },
            ]
        },
        "request": {
            "url": "https://example.com/unrelated/endpoint",
        },
    }

    scrubbed = _scrub_event(event)

    telemetry_crumb, other_crumb = scrubbed["breadcrumbs"]["values"]
    assert "body" not in telemetry_crumb["data"]
    assert telemetry_crumb["data"] == other_crumb["data"] == {"method": "POST"}


# The router serves every harness route with an optional format suffix too, so a sensitive
# endpoint is reachable as `secret-values/`, `secret-values.json` and `secret-values.json/`.
_SENSITIVE_HARNESS_PATHS = [
    f"{route}{suffix}"
    for route in (
        "/simulate/api/harness-jobs/sources",
        "/simulate/api/harness-jobs/secret-files",
        "/simulate/api/harness-jobs/secret-values",
        "/simulate/api/harness-environment-designs/documents",
        "/simulate/api/harness-environments/example-environment/sources/uploads/prepare",
        "/simulate/api/harness-source-reviews/example-review/accept",
        # A coding agent's attempt: its tree is refused by size before the view reads it.
        "/simulate/api/agent-fix-runs/coding-agent-attempts",
    )
    for suffix in ("/", ".json", ".json/")
]


@pytest.mark.parametrize("path", _SENSITIVE_HARNESS_PATHS)
def test_otel_never_reads_a_sensitive_harness_body(path):
    request = RequestFactory().post(
        path,
        data='{"environment_values": {"DATABASE_URL": "postgres://u:hunter2@db/x"}}',
        content_type="application/json",
    )
    span = MagicMock()

    OTelContextMiddleware(lambda request: None)._capture_request(span, request)

    captured_attributes = [call.args[0] for call in span.set_attribute.call_args_list]
    assert "http.request.body" not in captured_attributes
    # Not even read: a source upload is refused by its declared size before it is buffered.
    assert not hasattr(request, "_body")


@pytest.mark.parametrize("path", _SENSITIVE_HARNESS_PATHS)
def test_sentry_scrubs_a_sensitive_harness_request(path):
    event = {
        "request": {
            "url": f"https://api.futureagi.com{path}",
            "data": {
                "environment_values": {"DATABASE_URL": "postgres://u:hunter2@db/x"}
            },
        },
        "exception": {
            "values": [{"stacktrace": {"frames": [{"vars": {"value": "hunter2"}}]}}]
        },
    }

    scrubbed = _scrub_event(event)

    assert "data" not in scrubbed["request"]
    assert "vars" not in scrubbed["exception"]["values"][0]["stacktrace"]["frames"][0]


def test_otel_still_captures_an_ordinary_harness_body():
    request = RequestFactory().post(
        "/simulate/api/harness-jobs/preflight.json",
        data='{"scenario_count": 3}',
        content_type="application/json",
    )
    span = MagicMock()

    OTelContextMiddleware(lambda request: None)._capture_request(span, request)

    captured_attributes = [call.args[0] for call in span.set_attribute.call_args_list]
    assert "http.request.body" in captured_attributes


def test_minimal_disabled_registration_payload_drops_user_data():
    """The opt-out path must carry only the four documented fields plus
    ``telemetry_disabled=true``. ``users`` is the field most often added by a
    careless refactor and the most damaging leak — assert it's absent."""
    payload = build_minimal_registration_payload(uuid4())

    assert payload["telemetry_disabled"] is True
    assert "users" not in payload
    assert "user_emails" not in payload
    assert "user_domains" not in payload
    # Every field in the minimal payload must be on the registration contract.
    assert set(payload).issubset(REGISTRATION_FIELDS)


@pytest.mark.parametrize(
    "counts",
    [
        {field: 0 for field in HEARTBEAT_FIELDS if field.endswith("_count")},
        {field: None for field in HEARTBEAT_FIELDS if field.endswith("_count")},
    ],
)
def test_heartbeat_payload_shape_matches_contract(counts):
    """Any field added to the heartbeat payload that isn't on the documented
    HEARTBEAT_FIELDS contract is a wire leak — fail loudly instead of letting
    it ship to PostHog/HubSpot."""
    from datetime import datetime

    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = datetime(2026, 1, 1, 6, tzinfo=UTC)

    payload = build_heartbeat_payload(uuid4(), start, end, counts)

    extras = set(payload) - HEARTBEAT_FIELDS
    assert not extras, f"heartbeat payload added off-contract fields: {extras}"


def test_opt_out_disclosure_says_nothing_is_sent(monkeypatch):
    from structlog.testing import capture_logs

    from tfc.deployment_telemetry import sender

    monkeypatch.setattr(sender, "_disclosure_logged", False)
    monkeypatch.setattr(sender, "telemetry_is_disabled", lambda: True)
    with capture_logs() as records:
        sender._log_disclosure()

    (record,) = [r for r in records if r["event"] == "deployment_telemetry_disclosure"]
    assert record["mode"] == "opt_out"
    assert record["sends"] == "nothing"
