"""A mapping that names a bare model path ("traces" of a session, "spans" of
a trace) gives the evaluator JSON of the fields it could have named one by
one, not a Python object: Jev and every other evaluator failed with "Object
of type Trace is not JSON serializable"."""

import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from tracer.models.trace import Trace
from tracer.utils.eval import _mapped_json

pytestmark = pytest.mark.unit


def test_a_sessions_traces_become_their_public_fields():
    traces = [
        Trace(id=uuid.uuid4(), name="turn 1", input={"q": "refund?"}, output="Done."),
        Trace(id=uuid.uuid4(), name="turn 2", input="thanks", output="Bye."),
    ]
    with pytest.raises(TypeError):
        json.dumps(traces)
    decoded = json.loads(_mapped_json(traces))
    assert [t["name"] for t in decoded] == ["turn 1", "turn 2"]
    assert decoded[0]["input"] == {"q": "refund?"}
    assert decoded[1]["output"] == "Bye."
    assert decoded[0]["id"] == str(traces[0].id)
    assert "_state" not in decoded[0]


def test_spans_keep_span_fields_and_plain_values_pass_through():
    span = SimpleNamespace(
        id="s1",
        observation_type="llm",
        name="chat",
        input="hi",
        output="hello",
        cost=Decimal("0.0012"),
        start_time=datetime(2026, 10, 27, tzinfo=UTC),
    )
    decoded = json.loads(_mapped_json([span]))
    assert decoded[0]["observation_type"] == "llm"
    assert decoded[0]["cost"] == pytest.approx(0.0012)
    assert _mapped_json("already text") == "already text"
    assert json.loads(_mapped_json({"n": 3})) == {"n": 3}


def test_an_unknown_object_is_still_refused():
    with pytest.raises(TypeError):
        _mapped_json([object()])


def test_trace_attribute_paths_include_indexed_spans():
    from tracer.views.observation_span import ObservationSpanView

    view = ObservationSpanView()
    paths = view._build_trace_attribute_paths(
        "00000000-0000-0000-0000-000000000001",
        ["gen_ai.input"],
        max_spans=2,
    )
    assert "spans.0" in paths
    assert "spans.1" in paths
    assert "spans.2" not in paths
    assert "spans.0.gen_ai.input" in paths
    assert paths.index("spans.0") < paths.index("spans.0.latency_ms")

    empty_paths = view._build_trace_attribute_paths(
        "00000000-0000-0000-0000-000000000001",
        ["gen_ai.input"],
        max_spans=0,
    )
    assert "spans.0" not in empty_paths


def test_session_attribute_paths_include_indexed_traces_and_spans():
    from tracer.views.observation_span import ObservationSpanView

    view = ObservationSpanView()
    paths = view._build_session_attribute_paths(
        "00000000-0000-0000-0000-000000000001",
        ["gen_ai.input"],
        max_traces=2,
        max_spans=2,
    )
    assert paths[:4] == ["name", "bookmarked", "transcript", "transcript_full"]
    assert "traces.0" in paths
    assert "traces.1" in paths
    assert "traces.2" not in paths
    assert "traces.0.spans.0" in paths
    assert "traces.0.spans.1" in paths
    assert "traces.1.spans.0" in paths
    assert "traces.0.spans.2" not in paths
    assert paths.index("traces.0") < paths.index("traces.0.input")
    assert paths.index("traces.0.spans.0") < paths.index("traces.0.spans.0.latency_ms")

    no_traces = view._build_session_attribute_paths(
        "00000000-0000-0000-0000-000000000001",
        ["gen_ai.input"],
        max_traces=0,
        max_spans=2,
    )
    assert "traces.0" not in no_traces

    no_spans = view._build_session_attribute_paths(
        "00000000-0000-0000-0000-000000000001",
        ["gen_ai.input"],
        max_traces=1,
        max_spans=0,
    )
    assert "traces.0" in no_spans
    assert "traces.0.spans.0" not in no_spans


def test_get_eval_attributes_list_exposes_indexed_span_and_trace_paths(monkeypatch):
    from rest_framework.test import APIRequestFactory, force_authenticate

    from tracer.services.clickhouse.attribute_reads import (
        AttributeCardinalityRead,
        AttributeKeyRead,
        AttributeKeyRow,
        AttributeReadMetadata,
        AttributeReadSelector,
    )
    from tracer.views.observation_span import ObservationSpanView

    project_id = "00000000-0000-0000-0000-000000000010"
    complete_meta = AttributeReadMetadata(
        query_complete=True,
        query_status="complete",
        query_error_code=None,
        query_window_start=datetime(2026, 10, 1, tzinfo=UTC),
        query_window_end=datetime(2026, 10, 2, tzinfo=UTC),
        query_count=1,
    )
    monkeypatch.setattr(
        AttributeReadSelector,
        "discover_keys",
        lambda _self, _project_ids, **_kwargs: AttributeKeyRead(
            (AttributeKeyRow("gen_ai.prompt", "string", 1),),
            complete_meta,
        ),
    )
    monkeypatch.setattr(
        AttributeReadSelector,
        "sample_cardinality",
        lambda _self, _project_ids, **_kwargs: AttributeCardinalityRead(
            max_spans_per_trace=2,
            max_traces_per_session=2,
            metadata=complete_meta,
        ),
    )
    monkeypatch.setattr(
        ObservationSpanView,
        "_attribute_project_for_request",
        staticmethod(lambda _request, _project_id: True),
    )

    factory = APIRequestFactory()
    user = SimpleNamespace(is_authenticated=True, id=uuid.uuid4())
    view = ObservationSpanView.as_view({"get": "get_eval_attributes_list"})

    trace_req = factory.get(
        "/tracer/observation-span/get_eval_attributes_list/",
        {"filters": json.dumps({"project_id": project_id}), "row_type": "traces"},
    )
    force_authenticate(trace_req, user=user)
    trace_resp = view(trace_req)
    assert trace_resp.status_code == 200
    assert "spans.0" in trace_resp.data["result"]
    assert "spans.1" in trace_resp.data["result"]
    assert "spans.0.gen_ai.prompt" in trace_resp.data["result"]

    session_req = factory.get(
        "/tracer/observation-span/get_eval_attributes_list/",
        {"filters": json.dumps({"project_id": project_id}), "row_type": "sessions"},
    )
    force_authenticate(session_req, user=user)
    session_resp = view(session_req)
    assert session_resp.status_code == 200
    assert "traces.0" in session_resp.data["result"]
    assert "traces.1" in session_resp.data["result"]
    assert "traces.0.spans.0" in session_resp.data["result"]
    assert "traces.0.spans.0.gen_ai.prompt" in session_resp.data["result"]


def test_resolve_trace_path_bare_indexed_span_serializes_public_fields(monkeypatch):
    from tracer.utils.eval import _MISSING, _resolve_trace_path

    span = SimpleNamespace(
        id="span-0",
        observation_type="llm",
        name="generate",
        input="question",
        output="answer",
        cost=Decimal("0.0025"),
        start_time=datetime(2026, 10, 27, tzinfo=UTC),
    )
    trace = Trace(id=uuid.uuid4(), name="root", input="q", output="a")
    monkeypatch.setattr("tracer.utils.eval._ordered_trace_spans", lambda _t: [span])

    resolved = _resolve_trace_path(trace, "spans.0")
    assert resolved is span
    decoded = json.loads(_mapped_json(resolved))
    assert decoded["id"] == "span-0"
    assert decoded["name"] == "generate"
    assert decoded["input"] == "question"
    assert decoded["output"] == "answer"
    assert _resolve_trace_path(trace, "spans.1") is _MISSING


def test_resolve_session_path_bare_indexed_trace_and_span_serialize_public_fields(
    monkeypatch,
):
    from tracer.utils.eval import _MISSING, _resolve_session_path

    span = SimpleNamespace(
        id="span-0",
        observation_type="llm",
        name="step-0",
        input="hi",
        output="hello",
    )
    trace = Trace(id=uuid.uuid4(), name="turn-0", input="hi", output="hello")
    session = SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4())

    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.eval_loader._read_source",
        lambda: "clickhouse",
    )
    monkeypatch.setattr("tracer.utils.eval._session_traces_ch", lambda _s: [trace])
    monkeypatch.setattr("tracer.utils.eval._ordered_trace_spans", lambda _t: [span])

    resolved_trace = _resolve_session_path(session, "traces.0")
    assert resolved_trace is trace
    decoded_trace = json.loads(_mapped_json(resolved_trace))
    assert decoded_trace["id"] == str(trace.id)
    assert decoded_trace["name"] == "turn-0"
    assert decoded_trace["input"] == "hi"
    assert "_state" not in decoded_trace

    resolved_span = _resolve_session_path(session, "traces.0.spans.0")
    assert resolved_span is span
    decoded_span = json.loads(_mapped_json(resolved_span))
    assert decoded_span["id"] == "span-0"
    assert decoded_span["name"] == "step-0"

    assert _resolve_session_path(session, "traces.1") is _MISSING
