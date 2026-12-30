"""The agent tools' span reads follow the recording gate of the span detail.

Where the run that owns a linked call keeps no recordings, the span a tool
reads shows none of its recording URLs; a span of a kept run, or of a run no
environment owns, is shown as stored. Covers ``read_trace_span`` and the
trace explorer's database read of one span. The span store is a stub.
"""

import json

import pytest

from ai_tools.tests.conftest import run_tool
from ai_tools.tests.fixtures import make_trace
from model_hub.tests.test_eval_playground_call_recording_gate import (
    NO_RECORDING_LEVELS,
    RECORDING_URL,
    evidence_execute_for,
)
from tracer.services import simulation_recordings
from tracer.tests.test_simulation_call_recordings import (
    KEPT_LEVELS,
    _trace_reader,
    assert_no_recording,
    ch_span,
    linked_attributes,
    linked_call,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def linked_span(tool_context, monkeypatch):
    """A span of a trace in the caller's workspace that links ``call``, holding
    a recording URL in its metadata, with the span store and the evidence read
    stubbed."""

    def make(call):
        trace = make_trace(tool_context)
        attributes = linked_attributes(call.id)
        metadata = json.dumps({"recording_url": RECORDING_URL, "note": "kept text"})
        span = ch_span(str(trace.id), str(trace.project_id), attributes, metadata)
        rows = [span]

        class Reader(_trace_reader(rows, rows, [])):
            def list_by_trace(self, trace_id, *, include_heavy=True, project_id=None):
                return rows

            def get(self, span_id, project_ids=None):
                return span

        monkeypatch.setattr("tracer.services.trajectdb.span_reader.get_reader", Reader)
        monkeypatch.setattr(
            simulation_recordings,
            "evidence_execute",
            evidence_execute_for({str(trace.id): [(attributes, metadata)]}),
        )
        return trace, span

    return make


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_read_trace_span_shows_no_recording_where_none_is_kept(
    tool_context, organization, workspace, linked_span, level
):
    trace, span = linked_span(linked_call(organization, workspace, level))

    result = run_tool(
        "read_trace_span",
        {"trace_id": str(trace.id), "span_id": span.id},
        tool_context,
    )

    assert not result.is_error, result.content
    assert_no_recording(result.content)
    assert "kept text" in result.content
    assert result.data["span_id"] == span.id


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_read_trace_span_shows_the_recording_where_kept(
    tool_context, organization, workspace, linked_span, level
):
    trace, span = linked_span(linked_call(organization, workspace, level))

    result = run_tool(
        "read_trace_span",
        {"trace_id": str(trace.id), "span_id": span.id},
        tool_context,
    )

    assert not result.is_error, result.content
    assert RECORDING_URL in result.content


def test_read_trace_span_serves_no_span_where_the_trace_cannot_be_decided(
    tool_context, organization, workspace, linked_span, monkeypatch
):
    trace, span = linked_span(linked_call(organization, workspace, "traces"))

    def failing(sql, params, settings, timeout_ms):
        raise simulation_recordings.TraceEvidenceUnavailable("read failed")

    monkeypatch.setattr(simulation_recordings, "evidence_execute", failing)

    result = run_tool(
        "read_trace_span",
        {"trace_id": str(trace.id), "span_id": span.id},
        tool_context,
    )

    assert result.is_error
    assert result.error_code == "EXTERNAL_SERVICE_ERROR"
    assert RECORDING_URL not in result.content
    assert result.data is None


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_explorer_span_read_shows_no_recording_where_none_is_kept(
    tool_context, organization, workspace, linked_span, level
):
    from ai_tools.tools.web.trace_explorer import _fetch_full_span

    _, span = linked_span(linked_call(organization, workspace, level))

    served = _fetch_full_span(span.id)

    assert served is not None
    assert_no_recording(served)
    assert served["metadata"]["note"] == "kept text"


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_explorer_span_read_shows_the_recording_where_kept(
    tool_context, organization, workspace, linked_span, level
):
    from ai_tools.tools.web.trace_explorer import _fetch_full_span

    _, span = linked_span(linked_call(organization, workspace, level))

    served = _fetch_full_span(span.id)

    assert served is not None
    assert served["span_attributes"]["recording_url"] == RECORDING_URL
