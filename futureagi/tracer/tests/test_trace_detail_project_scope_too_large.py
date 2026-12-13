"""An oversized project scope is not a transient outage for trace detail."""

from inspect import unwrap
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tracer.services.clickhouse.v2.query_builders.trace_detail import (
    TraceDetailHandlerV2,
)
from tracer.services.clickhouse.v2.trace_detail_reads import (
    TraceDetailReadBuilder,
    TraceDetailReadUnavailable,
)
from tracer.views.trace import TraceView


def _retrieve(monkeypatch, code):
    def fail(*_args, **_kwargs):
        raise TraceDetailReadUnavailable(code)

    monkeypatch.setattr(TraceDetailHandlerV2, "fetch", fail)
    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", object)
    request = SimpleNamespace(validated_query_data={})
    view = TraceView()
    view.request = request
    return unwrap(TraceView.retrieve)(view, request, pk="trace-1")


@pytest.mark.unit
def test_scope_too_large_is_a_non_retryable_request_error(monkeypatch):
    response = _retrieve(monkeypatch, "project_scope_too_large")

    assert response.status_code == 400
    assert response.data["code"] == "project_scope_too_large"
    assert "project_id" in str(response.data)
    assert "retry" not in str(response.data).lower()


@pytest.mark.unit
def test_other_unavailable_codes_stay_retryable(monkeypatch):
    response = _retrieve(monkeypatch, "read_budget_exceeded")

    assert response.status_code == 503
    assert response.data["code"] == "service_unavailable"
    assert "retry" in str(response.data).lower()


@pytest.mark.unit
def test_builder_scope_limit_boundary():
    at_limit = [str(uuid4()) for _ in range(4096)]

    builder = TraceDetailReadBuilder(project_ids=at_limit, trace_id="t")
    assert len(builder.project_ids) == 4096

    with pytest.raises(TraceDetailReadUnavailable) as raised:
        TraceDetailReadBuilder(project_ids=[*at_limit, str(uuid4())], trace_id="t")
    assert raised.value.code == "project_scope_too_large"
