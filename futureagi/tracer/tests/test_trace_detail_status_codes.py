"""HTTP status code semantics for trace and span detail endpoints."""

import uuid

import pytest
from rest_framework import status
from structlog.testing import capture_logs

from tfc.utils.error_codes import get_error_message
from tfc.utils.general_methods import GeneralMethods
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.query_builders.trace_detail import (
    TraceDetailHandlerV2,
)
from tracer.services.clickhouse.v2.trace_detail_reads import (
    TraceDetailNotFound,
    TraceDetailReadUnavailable,
)
from tracer.views.observation_span import ObservationSpanView


def _raise(exc: Exception):
    def _fail(*_args, **_kwargs):
        raise exc

    return _fail


@pytest.mark.django_db
def test_trace_detail_missing_trace_returns_404_with_expected_message(
    auth_client, monkeypatch
):
    trace_id = str(uuid.uuid4())
    expected_message = get_error_message("TRACE_NOT_FOUND")
    # "Please try again" made Falcon ask up to 22 times.
    assert "not found" in expected_message
    assert "try again" not in expected_message
    monkeypatch.setattr(
        TraceDetailHandlerV2,
        "fetch",
        _raise(Trace.DoesNotExist("scope_searched")),
    )
    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", object)

    with capture_logs() as events:
        response = auth_client.get(f"/tracer/trace/{trace_id}/")

    assert response.status_code == status.HTTP_404_NOT_FOUND
    body = response.json()
    assert body == GeneralMethods().not_found(expected_message).data
    assert body["status"] is False
    assert body["code"] == "not_found"
    assert expected_message in str(body)
    assert [
        event for event in events if event.get("event") == "trace_detail_not_found"
    ] == [
        {
            "event": "trace_detail_not_found",
            "log_level": "info",
            "trace_id": trace_id,
            "outcome": "not_found",
            "scope": "scope_searched",
            "project_pinned": False,
            "run_scoped": False,
        }
    ]


@pytest.mark.django_db
def test_trace_detail_unexpected_error_returns_500_without_leaking_detail(
    auth_client, monkeypatch
):
    trace_id = str(uuid.uuid4())
    monkeypatch.setattr(
        TraceDetailHandlerV2,
        "fetch",
        _raise(RuntimeError("private clickhouse failure")),
    )
    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", object)

    with capture_logs() as events:
        response = auth_client.get(f"/tracer/trace/{trace_id}/")

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    body = response.json()
    expected = GeneralMethods().internal_server_error_response(
        "Trace details could not be loaded"
    )
    assert body == expected.data
    assert body["status"] is False
    assert body["code"] == "server_error"
    assert "Trace details could not be loaded" in str(body)
    assert "private" not in response.content.decode()
    failure_events = [
        event for event in events if event.get("event") == "trace_detail_request_failed"
    ]
    assert len(failure_events) == 1
    assert failure_events[0]["outcome"] == "server_error"
    assert failure_events[0]["trace_id"] == trace_id


@pytest.mark.django_db
def test_trace_detail_keeps_400_for_invalid_query_and_scope_limit_and_503_for_retry(
    auth_client, monkeypatch
):
    trace_id = str(uuid.uuid4())
    invalid_query = auth_client.get(
        f"/tracer/trace/{trace_id}/",
        {"project_id": "not-a-uuid"},
    )
    assert invalid_query.status_code == status.HTTP_400_BAD_REQUEST

    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", object)
    monkeypatch.setattr(
        TraceDetailHandlerV2,
        "fetch",
        _raise(TraceDetailReadUnavailable("project_scope_too_large")),
    )
    scope_limited = auth_client.get(f"/tracer/trace/{trace_id}/")
    assert scope_limited.status_code == status.HTTP_400_BAD_REQUEST
    assert scope_limited.json()["code"] == "project_scope_too_large"

    monkeypatch.setattr(
        TraceDetailHandlerV2,
        "fetch",
        _raise(TraceDetailReadUnavailable("read_budget_exceeded")),
    )
    unavailable = auth_client.get(f"/tracer/trace/{trace_id}/")
    assert unavailable.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert unavailable.json()["code"] == "service_unavailable"
    assert (
        unavailable.json()["detail"]
        == "Trace details are temporarily unavailable. Please retry."
    )


@pytest.mark.django_db
def test_trace_detail_span_limit_keeps_503_and_says_retry_cannot_help(
    auth_client, monkeypatch
):
    # The 1,000-span cap is fixed: status and code are kept for clients keyed
    # on them, but the message names the limit instead of asking for a retry.
    trace_id = str(uuid.uuid4())
    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", object)
    monkeypatch.setattr(
        TraceDetailHandlerV2,
        "fetch",
        _raise(TraceDetailReadUnavailable("span_limit_exceeded")),
    )

    response = auth_client.get(f"/tracer/trace/{trace_id}/")

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    body = response.json()
    assert body["code"] == "service_unavailable"
    assert "1,000 spans" in body["detail"]
    assert "retry" not in body["detail"].lower()


@pytest.mark.django_db
def test_span_detail_missing_span_returns_404(auth_client, monkeypatch):
    span_id = str(uuid.uuid4())
    expected_message = get_error_message("OBSERVATION_SPAN_NOT_FOUND")
    monkeypatch.setattr(
        ObservationSpanView,
        "_retrieve_clickhouse",
        _raise(TraceDetailNotFound()),
    )
    monkeypatch.setattr("tracer.views.observation_span.V2AnalyticsQueryService", object)

    response = auth_client.get(f"/tracer/observation-span/{span_id}/")

    assert response.status_code == status.HTTP_404_NOT_FOUND
    body = response.json()
    assert body == GeneralMethods().not_found(expected_message).data
    assert body["status"] is False
    assert body["code"] == "not_found"


@pytest.mark.django_db
def test_span_detail_unexpected_error_returns_500_without_leaking_detail(
    auth_client, monkeypatch
):
    span_id = str(uuid.uuid4())
    monkeypatch.setattr(
        ObservationSpanView,
        "_retrieve_clickhouse",
        _raise(RuntimeError("private clickhouse failure")),
    )
    monkeypatch.setattr("tracer.views.observation_span.V2AnalyticsQueryService", object)

    with capture_logs() as events:
        response = auth_client.get(f"/tracer/observation-span/{span_id}/")

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    body = response.json()
    expected = GeneralMethods().internal_server_error_response(
        "Span details could not be loaded"
    )
    assert body == expected.data
    assert body["status"] is False
    assert body["code"] == "server_error"
    assert "Span details could not be loaded" in str(body)
    assert "private" not in response.content.decode()
    failure_events = [
        event for event in events if event.get("event") == "span_detail_request_failed"
    ]
    assert len(failure_events) == 1
    assert failure_events[0]["outcome"] == "server_error"
    assert failure_events[0]["span_id"] == span_id


@pytest.mark.django_db
@pytest.mark.parametrize("code", ["span_limit_exceeded", "read_budget_exceeded"])
def test_span_and_voice_detail_name_the_span_limit(
    auth_client, observe_project, monkeypatch, code
):
    """The span and voice details of a trace over the fixed limit say so; any
    other bounded read that fails still asks for a retry."""
    refused = _raise(TraceDetailReadUnavailable(code))
    monkeypatch.setattr(ObservationSpanView, "_retrieve_clickhouse", refused)
    monkeypatch.setattr("tracer.views.observation_span.V2AnalyticsQueryService", object)
    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", object)
    monkeypatch.setattr("tracer.views.trace.read_trace_detail", refused)

    responses = [
        auth_client.get(f"/tracer/observation-span/{uuid.uuid4()}/"),
        auth_client.get(
            "/tracer/trace/voice_call_detail/", {"trace_id": str(uuid.uuid4())}
        ),
    ]

    for response in responses:
        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        body = response.json()
        assert body["code"] == "service_unavailable"
        over_limit = code == "span_limit_exceeded"
        assert ("1,000 spans" in body["detail"]) is over_limit
        assert ("retry" in body["detail"].lower()) is not over_limit


@pytest.mark.django_db
@pytest.mark.parametrize("limit", ["project_id", "test_execution_id"])
def test_a_limited_search_claims_nothing_about_other_projects(
    auth_client, monkeypatch, limit
):
    """Falcon told the customer that a trace of their second project did not exist."""
    monkeypatch.setattr(
        TraceDetailHandlerV2, "fetch", _raise(Trace.DoesNotExist("scope_searched"))
    )
    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", object)
    response = auth_client.get(
        f"/tracer/trace/{uuid.uuid4()}/", {limit: str(uuid.uuid4())}
    )
    assert response.status_code == status.HTTP_404_NOT_FOUND
    said = response.content.decode()
    assert "not found in the project, run or call that was given" in said
    assert "with the trace ID alone" in said
    assert "projects you can read" not in said
