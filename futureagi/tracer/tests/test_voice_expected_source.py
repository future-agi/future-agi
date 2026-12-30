"""The voice destination validates source membership in the snapshot it renders."""

from types import SimpleNamespace
from uuid import uuid4


from tracer.services.trajectdb.trace_detail_reads import TraceDetailRead
from tracer.views.trace import TraceView

PROJECT, TRACE = str(uuid4()), str(uuid4())
ROOT, CHILD = "0123456789abcdef", "abcdef0123456789"


def span(span_id, parent=None, kind="llm"):
    return {
        "id": span_id,
        "project_id": PROJECT,
        "trace_id": TRACE,
        "parent_span_id": parent,
        "observation_type": kind,
    }


def render_call(monkeypatch, rows, expected=CHILD):
    monkeypatch.setattr(
        "tracer.views.trace._simulation_context_for_voice_call", lambda **_: {}
    )
    # The recording gate reads the trace's Postgres trace row; there is none.
    monkeypatch.setattr(
        "tracer.services.simulation_recordings.trace_row_metadata", lambda *_: None
    )
    org_id = uuid4()
    request = SimpleNamespace(
        validated_query_data={
            "project_id": PROJECT,
            **({"expected_span_id": expected} if expected is not None else {}),
        },
        organization=SimpleNamespace(id=org_id, pk=org_id),
        user=None,
    )
    detail = TraceDetailRead(PROJECT, tuple(rows), (), (), (), 2, 1.0)
    return TraceView()._voice_call_detail(request, TRACE, detail, [])
