"""``explore_trace_legacy`` follows the trace recording gate before summarizing spans.

Where the run that owns a linked simulation call keeps no recordings, neither
the linked span nor any sibling span of its trace sends recording content (in
input, output, or JSON-string metadata) to the summarizer; a span of a kept
run, or of a run no environment owns, is summarized as stored; and an
unreadable recording state serves no span and calls no summarizer. The span
store, evidence read, and summarizer completion call are stubbed.
"""

import json
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from ai_tools.tests.conftest import run_tool
from ai_tools.tests.fixtures import make_trace
from model_hub.tests.test_eval_playground_call_recording_gate import (
    NO_RECORDING_LEVELS,
    RECORDING_URL,
    STEREO_URL,
    evidence_execute_for,
)
from tracer.services import simulation_recordings
from tracer.services.simulation_visibility import SIMULATION_MARK_KEY
from tracer.tests.test_simulation_call_recordings import (
    KEPT_LEVELS,
    PROVIDER_URL,
    SPAN_START,
    _trace_reader,
    assert_no_recording,
    ch_span,
    linked_attributes,
    linked_call,
)

pytestmark = pytest.mark.django_db


def _run(trace, tool_context):
    return run_tool("explore_trace_legacy", {"trace_id": str(trace.id)}, tool_context)


def _install_trace_stubs(monkeypatch, trace, rows, evidence_rows):
    sent: list[str] = []

    class Reader(_trace_reader(rows, rows, [])):
        def list_by_trace(self, trace_id, *, project_id=None, limit=None):
            return rows[:limit]

        def scalar_metrics_by_trace_ids(self, trace_ids, *, project_id=None):
            return rows

    def fake_completion(*args, **kwargs):
        sent.append(kwargs["messages"][1]["content"])
        message = SimpleNamespace(
            content=json.dumps(
                {
                    "sub_flows": [
                        {
                            "name": "voice-call",
                            "spans": [span.id for span in rows],
                            "summary": "Summarized trace spans",
                            "flags": [],
                        }
                    ],
                    "trace_overview": "Voice trace overview",
                }
            )
        )
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", Reader)
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({str(trace.id): evidence_rows}),
    )
    monkeypatch.setattr("litellm.completion", fake_completion)
    return sent


@pytest.fixture
def linked_trace(tool_context, monkeypatch):
    """A trace with a call-linked root span and an unlinked child span, both
    holding recording URLs in input, output, and JSON-string metadata."""

    def make(call):
        trace = make_trace(tool_context)
        attributes = linked_attributes(call.id)
        root_metadata = json.dumps(
            {
                "recording_url": RECORDING_URL,
                "tool_result": f"audio at {PROVIDER_URL}",
                "goal": "kept root goal",
            }
        )
        root = replace(
            ch_span(str(trace.id), str(trace.project_id), attributes, root_metadata),
            input=f"kept root input {RECORDING_URL}",
            output=f"kept root output {STEREO_URL}",
        )
        child_metadata = json.dumps(
            {
                "tool_call": RECORDING_URL,
                "goal": "kept child goal",
            }
        )
        child = replace(
            ch_span(
                str(trace.id),
                str(trace.project_id),
                {},
                child_metadata,
                start=SPAN_START + timedelta(seconds=1),
            ),
            parent_span_id=root.id,
            name="child-llm",
            observation_type="llm",
            input=f"kept child input {RECORDING_URL}",
            output=f"kept child output {STEREO_URL}",
        )
        rows = [root, child]
        evidence_rows = [(attributes, root_metadata), ({}, child_metadata)]
        sent = _install_trace_stubs(monkeypatch, trace, rows, evidence_rows)
        return trace, rows, sent

    return make


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_explore_trace_legacy_sends_no_recording_where_none_is_kept(
    tool_context, organization, workspace, linked_trace, level
):
    trace, _, sent = linked_trace(linked_call(organization, workspace, level))

    result = _run(trace, tool_context)

    assert not result.is_error, result.content
    assert len(sent) == 1
    assert_no_recording(sent[0])
    assert "kept root input" in sent[0]
    assert "kept root output" in sent[0]
    assert "kept root goal" in sent[0]
    assert "kept child input" in sent[0]
    assert "kept child output" in sent[0]
    assert "kept child goal" in sent[0]
    assert_no_recording(result.content)


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_explore_trace_legacy_sends_recording_where_kept(
    tool_context, organization, workspace, linked_trace, level
):
    trace, _, sent = linked_trace(linked_call(organization, workspace, level))

    result = _run(trace, tool_context)

    assert not result.is_error, result.content
    assert len(sent) == 1
    assert RECORDING_URL in sent[0]
    assert STEREO_URL in sent[0]
    assert PROVIDER_URL in sent[0]
    assert "kept root goal" in sent[0]
    assert "kept child goal" in sent[0]


def test_explore_trace_legacy_withholds_on_postgres_trace_metadata_link(
    tool_context, organization, workspace, monkeypatch
):
    call = linked_call(organization, workspace, "traces")
    trace = make_trace(tool_context, metadata={SIMULATION_MARK_KEY: str(call.id)})
    span_metadata = json.dumps({"tool_result": RECORDING_URL, "goal": "kept goal"})
    span = replace(
        ch_span(str(trace.id), str(trace.project_id), {}, span_metadata),
        input=f"kept input {RECORDING_URL}",
        output=f"kept output {STEREO_URL}",
    )
    sent = _install_trace_stubs(monkeypatch, trace, [span], [({}, span_metadata)])

    result = _run(trace, tool_context)

    assert not result.is_error, result.content
    assert len(sent) == 1
    assert_no_recording(sent[0])
    assert "kept input" in sent[0]
    assert "kept output" in sent[0]
    assert "kept goal" in sent[0]


@pytest.mark.parametrize("level", [*NO_RECORDING_LEVELS, *KEPT_LEVELS])
def test_explore_trace_legacy_uses_call_link_only_in_older_evidence(
    tool_context, organization, workspace, monkeypatch, level
):
    call = linked_call(organization, workspace, level)
    trace = make_trace(tool_context)
    metadata = json.dumps({"goal": "current goal", "tool_result": RECORDING_URL})
    current = replace(
        ch_span(str(trace.id), str(trace.project_id), {}, metadata),
        input=f"current input {RECORDING_URL}",
        output=f"current output {STEREO_URL}",
    )
    # Only the older physical row carries the call link.
    evidence = [(linked_attributes(call.id), "{}"), ({}, metadata)]
    sent = _install_trace_stubs(monkeypatch, trace, [current], evidence)

    result = _run(trace, tool_context)

    assert not result.is_error, result.content
    assert len(sent) == 1
    assert "current input" in sent[0]
    assert "current output" in sent[0]
    assert "current goal" in sent[0]
    if level in NO_RECORDING_LEVELS:
        assert_no_recording(sent[0])
        assert_no_recording(result.content)
    else:
        assert RECORDING_URL in sent[0]
        assert STEREO_URL in sent[0]


@pytest.mark.parametrize("level", KEPT_LEVELS)
def test_explore_trace_legacy_keeps_postgres_trace_metadata_link(
    tool_context, organization, workspace, monkeypatch, level
):
    call = linked_call(organization, workspace, level)
    trace = make_trace(tool_context, metadata={SIMULATION_MARK_KEY: str(call.id)})
    metadata = json.dumps({"tool_result": RECORDING_URL})
    span = replace(
        ch_span(str(trace.id), str(trace.project_id), {}, metadata),
        input=f"kept input {RECORDING_URL}",
        output=f"kept output {STEREO_URL}",
    )
    sent = _install_trace_stubs(monkeypatch, trace, [span], [({}, metadata)])

    result = _run(trace, tool_context)

    assert not result.is_error, result.content
    assert len(sent) == 1
    assert RECORDING_URL in sent[0]
    assert STEREO_URL in sent[0]


def test_explore_trace_legacy_withholds_on_resource_mark(tool_context, monkeypatch):
    trace = make_trace(tool_context)
    resources = json.dumps({"fi.simulation.origin": "simulation"})
    span_metadata = json.dumps({"tool_result": RECORDING_URL, "goal": "kept goal"})
    span = replace(
        ch_span(str(trace.id), str(trace.project_id), {}, span_metadata),
        input=f"kept input {RECORDING_URL}",
        output=f"kept output {STEREO_URL}",
        resource_attrs=resources,
    )
    sent = _install_trace_stubs(
        monkeypatch, trace, [span], [({}, span_metadata, resources)]
    )

    result = _run(trace, tool_context)

    assert not result.is_error, result.content
    assert len(sent) == 1
    assert_no_recording(sent[0])
    assert "kept input" in sent[0]
    assert "kept output" in sent[0]
    assert "kept goal" in sent[0]


def test_explore_trace_legacy_withholds_on_a_mark_of_a_span_past_the_read_limit(
    tool_context, monkeypatch
):
    """Only the first spans of a large trace are read. A mark on one that is
    not read still withholds the recordings of those that are, in an
    organization with no simulation run too."""
    monkeypatch.setattr(
        "ai_tools.tools.tracing.explore_trace.EXPLORE_TRACE_MAX_SPANS", 1
    )
    trace = make_trace(tool_context)
    resources = json.dumps({"fi.simulation.origin": "simulation"})
    metadata = json.dumps({"tool_result": RECORDING_URL})
    first, marked = (
        replace(
            ch_span(
                str(trace.id),
                str(trace.project_id),
                {},
                metadata,
                start=SPAN_START + timedelta(seconds=index),
            ),
            name=name,
            status=span_status,
            input=f"{name} input {RECORDING_URL}",
            resource_attrs=span_resources,
        )
        for index, (name, span_status, span_resources) in enumerate(
            [("first", "OK", ""), ("marked", "ERROR", resources)]
        )
    )
    sent = _install_trace_stubs(
        monkeypatch,
        trace,
        [first, marked],
        [({}, metadata), ({}, metadata, resources)],
    )

    result = _run(trace, tool_context)

    assert not result.is_error, result.content
    assert result.data["total_spans"] == 2
    assert "Only the first 1 of 2 spans" in result.content
    assert f"1 of the spans left out failed (ids: `{marked.id}`)" in result.content
    assert len(sent) == 1
    assert "first input" in sent[0]
    assert "marked input" not in sent[0]
    assert_no_recording(sent[0])


@pytest.mark.parametrize("failure", ["evidence", "lookup"])
def test_explore_trace_legacy_sends_no_span_when_recording_state_unavailable(
    tool_context, organization, workspace, linked_trace, monkeypatch, failure
):
    trace, rows, sent = linked_trace(linked_call(organization, workspace, "traces"))

    if failure == "evidence":

        def failing_evidence(sql, params, settings, timeout_ms):
            raise simulation_recordings.TraceEvidenceUnavailable("read failed")

        monkeypatch.setattr(simulation_recordings, "evidence_execute", failing_evidence)
    else:

        def failing_lookup(*args, **kwargs):
            raise simulation_recordings.RecordingLookupUnavailable("db timeout")

        monkeypatch.setattr(
            simulation_recordings, "TracePageRecordingGate", failing_lookup
        )

    result = _run(trace, tool_context)

    assert result.is_error
    assert result.error_code == "EXTERNAL_SERVICE_ERROR"
    assert result.data is None
    assert sent == []
    assert_no_recording(result.content)
    for span in rows:
        assert span.id not in result.content
