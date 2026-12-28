"""Background, LLM and eval consumers of span content never use a preview as
content.

A compacted (``items_v1``) span is rebuilt from ``trajectory_items``; when a
side cannot be (its item is lost or corrupt, or the kill switch is on) the
reader keeps the stored preview and marks the side ``missing``. Each consumer
here either gets the full rebuilt content, or refuses that side visibly: a
503 on a request path, a skipped or failed job with its reason, a fixed
marker in a worker record, a tool error for an agent. Inline spans behave as
before.

Every span is hydrated by the real ``hydrate_chspans`` (see
``trajectory_consumer_support``); only the items query and the reader around
it are stand-ins.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tracer.services.clickhouse.v2.trajectory_hydration import (
    CONTENT_HYDRATED,
    CONTENT_MISSING,
    CONTENT_UNAVAILABLE_KEY,
    CONTENT_UNAVAILABLE_TEXT,
    TrajectoryContentUnavailable,
    require_full_content,
    unavailable_sides,
)
from tracer.tests.trajectory_consumer_support import (
    FULL_INPUT,
    FULL_MARK,
    INLINE_INPUT,
    OUTPUT,
    PREVIEW,
    PROJECT_ID,
    TRACE_ID,
    FakeReader,
    items_v1_span,
    span,
)

pytestmark = pytest.mark.unit

READER = "tracer.services.clickhouse.v2.get_reader"


@pytest.fixture
def full():
    hydrated = items_v1_span(full=True)
    assert hydrated.input == FULL_INPUT
    assert hydrated.content_state[0] == CONTENT_HYDRATED
    return hydrated


@pytest.fixture
def missing():
    gone = items_v1_span(full=False)
    assert gone.input == PREVIEW
    assert gone.content_state[0] == CONTENT_MISSING
    return gone


# --------------------------------------------------------------------------- #
# The central guard
# --------------------------------------------------------------------------- #
def test_require_full_content_reads_every_shape_and_names_the_consumer(full, missing):
    inline = span()
    # Full and inline content pass, and the argument is handed back.
    assert require_full_content(full, consumer="c") is full
    assert require_full_content([full, inline], consumer="c") == [full, inline]
    assert require_full_content([], consumer="c") == []

    with pytest.raises(TrajectoryContentUnavailable) as caught:
        require_full_content([inline, missing], consumer="my_consumer")
    assert caught.value.surface == "my_consumer"
    assert caught.value.span_ids == (missing.id,)
    assert "my_consumer" in str(caught.value)

    # A dict row (``_content_state``), a UI payload (``content_unavailable``)
    # and a namespace built from one are read the same way.
    row = {"id": "r", "_content_state": {"input": "missing", "output": "inline"}}
    payload = {"id": "p", CONTENT_UNAVAILABLE_KEY: ["output"]}
    namespace = SimpleNamespace(id="n", content_unavailable=["input"])
    assert unavailable_sides(row) == ["input"]
    assert unavailable_sides(payload) == ["output"]
    assert unavailable_sides(namespace) == ["input"]
    assert unavailable_sides({"id": "x", CONTENT_UNAVAILABLE_KEY: []}) == []
    for obj in (row, payload, namespace):
        with pytest.raises(TrajectoryContentUnavailable):
            require_full_content(obj, consumer="c")

    # Only the sides the consumer reads are checked.
    assert require_full_content(missing, consumer="c", sides=["output"]) is missing
    with pytest.raises(TrajectoryContentUnavailable):
        require_full_content(missing, consumer="c", sides=["input"])


@pytest.mark.django_db
def test_content_unavailable_on_a_request_path_is_a_503_without_retry():
    from rest_framework import status

    from accounts.authentication import custom_exception_handler

    response = custom_exception_handler(
        TrajectoryContentUnavailable("gone", span_ids=("s",), surface="x"),
        context={},
    )
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.data["code"] == "trace_content_unsupported"
    assert response.headers.get("Retry-After") is None


# --------------------------------------------------------------------------- #
# Eval playground: build_span_context and EvalPlayGroundAPIView's span path
# --------------------------------------------------------------------------- #
def test_build_span_context_full_marked_or_refused(full, missing):
    from model_hub.utils.eval_playground_span_context import build_span_context
    from model_hub.views.separate_evals import _chspan_to_eval_playground_view

    context = build_span_context(
        _chspan_to_eval_playground_view(full), consumer="eval_playground"
    )
    assert context["input"] == json.loads(FULL_INPUT)
    assert CONTENT_UNAVAILABLE_KEY not in context

    inline = build_span_context(_chspan_to_eval_playground_view(span()))
    assert inline["input"] == INLINE_INPUT
    assert CONTENT_UNAVAILABLE_KEY not in inline

    view = _chspan_to_eval_playground_view(missing)
    # Without a consumer (the span detail GET) the marker travels with it.
    shown = build_span_context(view)
    assert shown[CONTENT_UNAVAILABLE_KEY] == ["input"]
    # An eval never gets the preview as the span's input.
    with pytest.raises(TrajectoryContentUnavailable) as caught:
        build_span_context(view, consumer="eval_playground")
    assert caught.value.surface == "eval_playground"


@pytest.fixture
def playground(auth_client, organization, workspace, monkeypatch):
    from model_hub.views import separate_evals
    from tracer.models.project import Project

    project = Project.objects.create(
        name=f"guard-{uuid.uuid4()}",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    template = SimpleNamespace(config={}, model=None)
    monkeypatch.setattr(
        separate_evals, "_get_accessible_eval_template", lambda *a, **k: template
    )
    monkeypatch.setattr("tfc.ee_gates.turing_oss_gate_for_template", lambda *_: None)
    run_eval = Mock(
        return_value={
            "output": "Passed",
            "reason": "stand-in",
            "model": "",
            "metadata": {},
            "output_type": "Pass/Fail",
            "log_id": None,
        }
    )
    monkeypatch.setattr(separate_evals, "run_eval_func", run_eval)

    def post(the_span=None, **body):
        if the_span is not None:
            the_span = replace(the_span, project_id=str(project.id))
            reader = FakeReader([the_span])
            monkeypatch.setattr(READER, lambda: reader)
            body["span_id"] = the_span.id
        run_eval.reset_mock()
        return auth_client.post(
            "/model-hub/eval-playground/",
            {"template_id": str(uuid.uuid4()), "model": "", **body},
            format="json",
        )

    return SimpleNamespace(post=post, run_eval=run_eval, template=template)


@pytest.mark.django_db
def test_eval_playground_span_id_items_v1_evaluates_the_full_content(playground, full):
    response = playground.post(full)
    assert response.status_code == 200, response.data
    context = playground.run_eval.call_args.kwargs["span_context"]
    assert context["input"] == json.loads(FULL_INPUT)
    assert CONTENT_UNAVAILABLE_KEY not in context


@pytest.mark.django_db
def test_eval_playground_span_id_inline_is_unchanged(playground):
    response = playground.post(span())
    assert response.status_code == 200, response.data
    context = playground.run_eval.call_args.kwargs["span_context"]
    assert context["input"] == INLINE_INPUT
    assert CONTENT_UNAVAILABLE_KEY not in context


@pytest.mark.django_db
def test_eval_playground_span_id_unavailable_side_is_a_503(playground, missing):
    response = playground.post(missing)
    assert response.status_code == 503, response.data
    assert response.data["code"] == "trace_content_unsupported"
    playground.run_eval.assert_not_called()


@pytest.mark.django_db
def test_eval_playground_supplied_span_context_marked_unavailable_is_a_503(
    playground,
):
    # A mapped value posted without its path cannot be tied to a side: any
    # marked side is refused (fail closed).
    response = playground.post(
        mapping={"q": PREVIEW},
        span_context={
            "id": "span-1",
            "input": PREVIEW,
            CONTENT_UNAVAILABLE_KEY: ["input"],
        },
    )
    assert response.status_code == 503, response.data
    playground.run_eval.assert_not_called()


# A Span row's span_context whose input is only the stored preview and whose
# output is full, with the path the browser read each mapped value from.
_MARKED_SPAN_ROW = {
    "id": "span-1",
    "input": PREVIEW,
    "output": OUTPUT,
    CONTENT_UNAVAILABLE_KEY: ["input"],
}


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("output", 200),
        ("input.mime_type", 200),
        ("input", 503),
        ("input.messages.0.content", 503),
        ("span_attributes.input.value", 503),
    ],
)
def test_eval_playground_span_row_refuses_only_the_sides_its_mapping_reads(
    playground, path, status
):
    response = playground.post(
        mapping={"q": "mapped value"},
        mapping_paths={"q": path},
        span_context=_MARKED_SPAN_ROW,
    )
    assert response.status_code == status, response.data
    if status == 503:
        assert response.data["code"] == "trace_content_unsupported"
        playground.run_eval.assert_not_called()
        return
    # The marked input reaches the evaluator as the fixed marker, never as
    # the preview; the full output is unchanged.
    context = playground.run_eval.call_args.kwargs["span_context"]
    assert context["input"] == CONTENT_UNAVAILABLE_TEXT
    assert context["output"] == OUTPUT


@pytest.mark.django_db
def test_eval_playground_span_row_without_a_mapping_masks_a_marked_side(
    playground,
):
    # No mapped value reads a side: nothing is refused, and the evaluator
    # never sees the preview.
    response = playground.post(span_context=_MARKED_SPAN_ROW)
    assert response.status_code == 200, response.data
    context = playground.run_eval.call_args.kwargs["span_context"]
    assert context["input"] == CONTENT_UNAVAILABLE_TEXT
    assert context["output"] == OUTPUT


@pytest.mark.django_db
@pytest.mark.parametrize("eval_type_id", ["AgentEvaluator", "CustomCodeEval"])
def test_eval_playground_whole_context_evaluator_refuses_any_marked_side(
    playground, eval_type_id
):
    # An agent renders {{span}} / {{span.X}} and loads the context into its
    # tools; a code eval hands every kwarg to the user's code. Either reads
    # the span_context whole, so a marked side no mapped value reads is
    # refused too: with no mapping, and with one read from the full output.
    playground.template.config = {"eval_type_id": eval_type_id}
    for body in ({}, {"mapping": {"q": OUTPUT}, "mapping_paths": {"q": "output"}}):
        response = playground.post(span_context=_MARKED_SPAN_ROW, **body)
        assert response.status_code == 503, response.data
        assert response.data["code"] == "trace_content_unsupported"
        playground.run_eval.assert_not_called()

    # A full context is evaluated as before.
    full_row = {"id": "span-1", "input": INLINE_INPUT, "output": OUTPUT}
    response = playground.post(span_context=full_row)
    assert response.status_code == 200, response.data
    context = playground.run_eval.call_args.kwargs["span_context"]
    assert (context["input"], context["output"]) == (INLINE_INPUT, OUTPUT)


@pytest.mark.django_db
def test_eval_playground_mapped_only_evaluator_keeps_masking_an_unread_side(
    playground,
):
    # A prompt evaluator reads only its mapped values: a marked side nothing
    # maps is masked, not refused.
    playground.template.config = {"eval_type_id": "CustomPromptEvaluator"}
    response = playground.post(span_context=_MARKED_SPAN_ROW)
    assert response.status_code == 200, response.data
    context = playground.run_eval.call_args.kwargs["span_context"]
    assert context["input"] == CONTENT_UNAVAILABLE_TEXT
    assert context["output"] == OUTPUT


# A Trace row's trace_context posted whole: its root input is only the stored
# preview and its output is full.
_MARKED_TRACE_ROW = {
    "id": TRACE_ID,
    "input": PREVIEW,
    "output": OUTPUT,
    CONTENT_UNAVAILABLE_KEY: ["input"],
}


@pytest.mark.django_db
@pytest.mark.parametrize(("path", "status"), [("input", 503), ("output", 200)])
def test_eval_playground_posted_trace_context_refuses_a_marked_mapped_side(
    playground, path, status
):
    response = playground.post(
        mapping={"q": "mapped value"},
        mapping_paths={"q": path},
        trace_context=_MARKED_TRACE_ROW,
    )
    assert response.status_code == status, response.data
    if status == 503:
        assert response.data["code"] == "trace_content_unsupported"
        playground.run_eval.assert_not_called()
        return
    # The marked input reaches the evaluator as the fixed marker, never as
    # the preview.
    context = playground.run_eval.call_args.kwargs["trace_context"]
    assert context["input"] == CONTENT_UNAVAILABLE_TEXT
    assert context["output"] == OUTPUT


@pytest.mark.django_db
def test_eval_playground_posted_trace_context_is_read_whole_by_an_agent(
    playground,
):
    # Without a path for every mapped value, any marked side is refused.
    response = playground.post(
        mapping={"q": "mapped value"}, trace_context=_MARKED_TRACE_ROW
    )
    assert response.status_code == 503, response.data
    playground.run_eval.assert_not_called()

    # An agent reads the trace_context whole: refused whatever is mapped.
    playground.template.config = {"eval_type_id": "AgentEvaluator"}
    response = playground.post(trace_context=_MARKED_TRACE_ROW)
    assert response.status_code == 503, response.data
    assert response.data["code"] == "trace_content_unsupported"
    playground.run_eval.assert_not_called()


# A span nested in a posted trace_context whose input is only the stored
# preview; the trace's own sides are full.
_NESTED_MARKED_SPAN = {
    "id": "span-2",
    "input": PREVIEW,
    "output": OUTPUT,
    CONTENT_UNAVAILABLE_KEY: ["input"],
}
_NESTED_FULL_SPAN = {"id": "span-1", "input": INLINE_INPUT, "output": OUTPUT}

# Posted contexts an evaluator reading them whole must refuse, with nothing
# mapped: a Session row whose first message (a column other than input or
# output) is only the stored preview, a marked call context, and a marked
# span nested in a trace_context under ``spans`` or ``observation_span``.
_MARKED_WHOLE_READ_BODIES = {
    "session_context": {
        "session_context": {
            "id": "session-1",
            "first_message": PREVIEW,
            "last_message": OUTPUT,
            CONTENT_UNAVAILABLE_KEY: ["first_message"],
        },
    },
    # No id: a call_context whose id names a call is replaced by the context
    # the server builds for that call; one with no id is read as sent.
    "call_context": {
        "call_context": {
            "transcript": [],
            CONTENT_UNAVAILABLE_KEY: ["transcript"],
        },
    },
    "trace_context.spans": {
        "trace_context": {
            "id": TRACE_ID,
            "input": INLINE_INPUT,
            "output": OUTPUT,
            "spans": [_NESTED_FULL_SPAN, _NESTED_MARKED_SPAN],
        },
    },
    "trace_context.observation_span": {
        "trace_context": {
            "id": TRACE_ID,
            "observation_span": [_NESTED_FULL_SPAN, _NESTED_MARKED_SPAN],
        },
    },
}


@pytest.mark.django_db
@pytest.mark.parametrize("posted", list(_MARKED_WHOLE_READ_BODIES))
@pytest.mark.parametrize(
    ("eval_type_id", "status"),
    [
        ("AgentEvaluator", 503),
        ("CustomCodeEval", 503),
        ("CustomPromptEvaluator", 200),
    ],
)
def test_eval_playground_whole_read_refuses_a_marked_session_or_nested_span(
    playground, posted, eval_type_id, status
):
    # An evaluator that reads the contexts whole is refused when a posted
    # session or call context lists any column under content_unavailable, or
    # a span nested in a trace_context does. A prompt evaluator reads only
    # its mapped values, and nothing is mapped: this rule does not refuse it.
    playground.template.config = {"eval_type_id": eval_type_id}
    response = playground.post(**_MARKED_WHOLE_READ_BODIES[posted])
    assert response.status_code == status, response.data
    if status == 503:
        assert response.data["code"] == "trace_content_unsupported"
        playground.run_eval.assert_not_called()
    else:
        playground.run_eval.assert_called_once()


# --------------------------------------------------------------------------- #
# Trace error analysis (get_all_spans / get_error_spans_for_trace, and the
# agent and judge that read its spans)
# --------------------------------------------------------------------------- #
def test_error_analysis_reads_full_content_and_refuses_a_preview(
    monkeypatch, full, missing
):
    from tracer.queries import error_analysis

    db = error_analysis.TraceErrorAnalysisDB()
    monkeypatch.setattr(error_analysis, "get_reader", lambda: FakeReader([full]))
    (got,) = db.get_all_spans(TRACE_ID, project_id=PROJECT_ID)
    assert got.input == FULL_INPUT

    inline = span()
    monkeypatch.setattr(error_analysis, "get_reader", lambda: FakeReader([inline]))
    assert db.get_all_spans(TRACE_ID, project_id=PROJECT_ID) == [inline]

    monkeypatch.setattr(error_analysis, "get_reader", lambda: FakeReader([missing]))
    with pytest.raises(TrajectoryContentUnavailable) as caught:
        db.get_all_spans(TRACE_ID, project_id=PROJECT_ID)
    assert caught.value.surface == error_analysis.TRACE_ERROR_ANALYSIS_CONSUMER

    failed = replace(missing, status="ERROR")
    monkeypatch.setattr(error_analysis, "get_reader", lambda: FakeReader([failed]))
    trace = SimpleNamespace(id=TRACE_ID, project_id=PROJECT_ID)
    # Not swallowed into "no error spans".
    with pytest.raises(TrajectoryContentUnavailable):
        db.get_error_spans_for_trace(trace)
    full_error = replace(full, status="ERROR")
    monkeypatch.setattr(error_analysis, "get_reader", lambda: FakeReader([full_error]))
    (got,) = db.get_error_spans_for_trace(trace)
    assert got.input == FULL_INPUT


def test_trace_error_agent_never_starts_on_a_preview(monkeypatch, missing):
    """The agent reads its spans first, through get_all_spans: a preview
    stops it before any LLM (or the judge's read and search tools, which
    use the same span map) sees one."""
    from ee.agenthub.traceerroragent.traceerror import TraceErrorAnalysisAgent
    from tracer.queries import error_analysis

    monkeypatch.setattr(error_analysis, "get_reader", lambda: FakeReader([missing]))
    with pytest.raises(TrajectoryContentUnavailable) as caught:
        TraceErrorAnalysisAgent(TRACE_ID, project_id=PROJECT_ID)
    assert caught.value.surface == error_analysis.TRACE_ERROR_ANALYSIS_CONSUMER


# --------------------------------------------------------------------------- #
# Trace scan clustering: root inputs embedded as a trace's input
# --------------------------------------------------------------------------- #
class _ScanResults:
    def __init__(self, rows):
        self.rows = rows

    def filter(self, **_kw):
        return self

    def values_list(self, *_fields):
        return list(self.rows)


def test_scan_clustering_embeds_full_input_and_skips_a_preview(
    monkeypatch, full, missing
):
    from tracer.queries import scan_clustering

    monkeypatch.setattr(
        scan_clustering.TraceScanResult,
        "objects",
        _ScanResults([(TRACE_ID, False)]),
    )

    def run(root):
        monkeypatch.setattr(scan_clustering, "get_reader", lambda: FakeReader([root]))
        return scan_clustering.get_trace_input_data([TRACE_ID], PROJECT_ID)

    (embedded,) = run(full)
    assert embedded.input_text == FULL_INPUT
    (embedded,) = run(span())
    assert embedded.input_text == INLINE_INPUT
    # The preview is never embedded as the trace's input.
    assert run(missing) == []
    # An exact input attribute still is.
    (embedded,) = run(replace(missing, attrs_string={"input.value": "exact attr"}))
    assert embedded.input_text == "exact attr"


def test_scan_clustering_embeds_only_completed_scans(monkeypatch, full):
    """A FAILED scan row (a refused or abandoned scan) carries
    has_issues=False without the trace being clean: only a COMPLETED scan is
    embedded, so a failed one never becomes a passing KNN baseline."""
    from tracer.models.trace_scan import TraceScanStatus
    from tracer.queries import scan_clustering

    seen: list[dict] = []

    class _Recording(_ScanResults):
        def filter(self, **kw):
            seen.append(kw)
            return self

    monkeypatch.setattr(
        scan_clustering.TraceScanResult,
        "objects",
        _Recording([(TRACE_ID, False)]),
    )
    monkeypatch.setattr(scan_clustering, "get_reader", lambda: FakeReader([full]))
    scan_clustering.get_trace_input_data([TRACE_ID], PROJECT_ID)
    assert seen == [
        {
            "trace_id__in": [TRACE_ID],
            "project_id": PROJECT_ID,
            "status": TraceScanStatus.COMPLETED,
        }
    ]


def test_trace_scanner_fetch_reports_refused_traces(monkeypatch, full, missing):
    """A trace with a span whose full content is unavailable is not scanned,
    and is reported apart from the traces that resolved no spans."""
    from tracer.queries.trace_scanner import fetch_trace_data

    other = "5a7a0000-0000-4000-8000-000000000009"
    kept = replace(full, id="span-9", trace_id=other)
    monkeypatch.setattr(READER, lambda: FakeReader([missing, kept]))

    refused: list[str] = []
    traces = fetch_trace_data([TRACE_ID, other], PROJECT_ID, refused=refused)
    assert [t.trace_id for t in traces] == [other]
    assert refused == [TRACE_ID]
    # Without the list the result is the same.
    traces = fetch_trace_data([TRACE_ID, other], PROJECT_ID)
    assert [t.trace_id for t in traces] == [other]


# --------------------------------------------------------------------------- #
# Insights units (_io / _exchange / load_*)
# --------------------------------------------------------------------------- #
@pytest.fixture
def units_reader(monkeypatch):
    from ee.agenthub.insights import units

    monkeypatch.setattr(units, "retained_spans", lambda _pid, spans: list(spans))
    monkeypatch.setattr(units, "_user_labels", lambda _ids: {})

    def install(roots):
        reader = FakeReader(
            roots, source_arrivals_by_trace_ids={}, activity_by_trace_ids=[]
        )
        monkeypatch.setattr(READER, lambda: reader)

    return install


def test_insights_trace_unit_full_or_skipped_with_reason(units_reader, full, missing):
    from ee.agenthub.insights import units

    units_reader([full])
    unit = units.load_traces(PROJECT_ID, [TRACE_ID], read_steps=False)[TRACE_ID]
    assert not unit.content_unavailable
    assert FULL_MARK in unit.content and PREVIEW not in unit.content

    units_reader([span()])
    unit = units.load_traces(PROJECT_ID, [TRACE_ID], read_steps=False)[TRACE_ID]
    assert not unit.content_unavailable and INLINE_INPUT in unit.content

    units_reader([missing])
    unit = units.load_traces(PROJECT_ID, [TRACE_ID], read_steps=False)[TRACE_ID]
    assert unit.content_unavailable
    assert (unit.content, unit.excerpt, unit.output) == ("", "", "")


def test_insights_session_and_user_units_refuse_a_preview_turn(
    units_reader, full, missing
):
    from ee.agenthub.insights import units

    session = "5a5e5510-0000-4000-8000-000000000001"
    second = replace(
        missing,
        id="span-2",
        trace_id="5a7a0000-0000-4000-8000-000000000002",
        start_time=missing.start_time.replace(hour=1),
    )
    roots = [
        replace(full, trace_session_id=session, end_user_id="user-1"),
        replace(second, trace_session_id=session, end_user_id="user-1"),
    ]
    units_reader(roots)
    loaded = units.load_sessions(PROJECT_ID, [session], read_steps=False)
    assert loaded[session].content_unavailable
    assert loaded[session].content == ""
    loaded = units.load_users(PROJECT_ID, ["user-1"], read_steps=False)
    assert loaded["user-1"].content_unavailable

    units_reader(roots[:1])
    loaded = units.load_sessions(PROJECT_ID, [session], read_steps=False)
    assert not loaded[session].content_unavailable
    assert FULL_MARK in loaded[session].content


def test_insights_drafts_never_show_an_unavailable_unit_as_an_example():
    from ee.agenthub.insights import draft, pipeline
    from ee.agenthub.insights.units import UnitText

    loaded = {
        "a": UnitText(unit_id="a", content="User: hi"),
        "b": UnitText(unit_id="b", content_unavailable=True),
    }
    assert set(draft._readable_units(loaded)) == {"a"}
    assert pipeline.CONTENT_UNAVAILABLE_ERROR == "Full trace content is unavailable."


# --------------------------------------------------------------------------- #
# Observe evidence (roots / _session_turns) and the evidence import it feeds
# --------------------------------------------------------------------------- #
@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["trace", "session"])
def test_observe_evidence_turns_full_or_unreadable(
    observe_project, monkeypatch, full, missing, kind
):
    from simulate.selectors.evidence_import import _turns_part
    from tracer.selectors.observe_evidence import observe_evidence

    session = "5a5e5510-0000-4000-8000-000000000002"
    source = TRACE_ID if kind == "trace" else session

    def read(root):
        root = replace(
            root, project_id=str(observe_project.id), trace_session_id=session
        )
        reader = FakeReader([root], activity_by_trace_ids=[], trace_ids_for_span_ids={})
        monkeypatch.setattr(READER, lambda: reader)
        return observe_evidence(observe_project, kind, [source])[source]

    evidence = read(full)
    assert not evidence.transcript_unreadable
    user = [turn.text for turn in evidence.turns if turn.role == "user"]
    assert user and FULL_MARK in user[0]

    inline = read(span())
    assert [t.text for t in inline.turns if t.role == "user"] == [INLINE_INPUT]

    evidence = read(missing)
    assert evidence.transcript_unreadable
    assert evidence.turns == ()
    assert _turns_part(evidence).status == "unreadable"


# --------------------------------------------------------------------------- #
# Harness worker record (_span_dict) and its timeline
# --------------------------------------------------------------------------- #
def test_harness_worker_span_full_or_marked(full, missing):
    from simulate.services import harness_workers
    from simulate.services.harness_worker_timeline import worker_timeline

    record = harness_workers._span_dict(full)
    assert record["input"] == FULL_INPUT
    assert "content_unavailable" not in record

    record = harness_workers._span_dict(span())
    assert record["input"] == INLINE_INPUT and "content_unavailable" not in record

    record = harness_workers._span_dict(missing)
    assert record["input"] == CONTENT_UNAVAILABLE_TEXT
    assert record["output"] == OUTPUT
    assert record["content_unavailable"] == ["input"]

    def tool_event(chspan):
        tool = replace(chspan, observation_type="tool", name="lookup")
        events = worker_timeline(
            [harness_workers._span_dict(tool)], [], run_key="run-1"
        )["events"]
        (event,) = [one for one in events if one["type"] == "tool_call"]
        return event

    assert tool_event(full)["input"] == json.loads(FULL_INPUT)
    event = tool_event(missing)
    assert event["input"] == CONTENT_UNAVAILABLE_TEXT
    assert PREVIEW not in json.dumps(event, default=str)


# --------------------------------------------------------------------------- #
# Imagine analysis (fetch_trace_data)
# --------------------------------------------------------------------------- #
@pytest.mark.django_db
def test_imagine_fetch_trace_data_full_or_failed_not_retried(
    monkeypatch, full, missing
):
    from temporalio.exceptions import ApplicationError

    from tfc.temporal.imagine import activities
    from tfc.temporal.imagine.types import (
        CONTENT_UNAVAILABLE_ERROR_TYPE,
        FetchTraceInput,
    )
    from tracer.models.project import Project
    from tracer.models.trace import Trace

    project = SimpleNamespace(id=PROJECT_ID, name="p")

    class _Projects:
        def get(self, **_kw):
            return project

    class _Traces:
        def filter(self, **_kw):
            return self

        def exists(self):
            return True

    monkeypatch.setattr(Project, "no_workspace_objects", _Projects())
    monkeypatch.setattr(Trace, "no_workspace_objects", _Traces())

    def fetch(root):
        monkeypatch.setattr(READER, lambda: FakeReader([root]))
        return asyncio.run(
            activities.fetch_trace_data(
                FetchTraceInput(trace_id=TRACE_ID, org_id="o", project_id=PROJECT_ID)
            )
        )

    assert f"Input: {FULL_INPUT[:300]}" in fetch(full)
    assert f"Input: {INLINE_INPUT}" in fetch(span())
    with pytest.raises(ApplicationError) as caught:
        fetch(missing)
    assert caught.value.type == CONTENT_UNAVAILABLE_ERROR_TYPE
    assert caught.value.non_retryable


# --------------------------------------------------------------------------- #
# Agent playground: trace -> graph
# --------------------------------------------------------------------------- #
def test_trace_to_graph_full_content_or_refused_without_postgres_fallback(
    monkeypatch, full, missing
):
    from agent_playground.services import trace_to_graph

    monkeypatch.setattr(READER, lambda: FakeReader([full]))
    (got,) = trace_to_graph._legacy_spans_from_clickhouse(
        TRACE_ID, project_id=PROJECT_ID
    )
    assert got["input"] == json.loads(FULL_INPUT)

    # A non-LLM span's content is not templated, so it is not refused.
    monkeypatch.setattr(
        READER, lambda: FakeReader([replace(missing, observation_type="chain")])
    )
    assert trace_to_graph._legacy_spans_from_clickhouse(TRACE_ID, project_id=PROJECT_ID)

    monkeypatch.setattr(READER, lambda: FakeReader([missing]))
    fallback = Mock(return_value=[])
    monkeypatch.setattr(trace_to_graph, "_legacy_spans_from_postgres", fallback)
    with pytest.raises(TrajectoryContentUnavailable) as caught:
        trace_to_graph.convert_trace_to_graph(
            SimpleNamespace(id=TRACE_ID, project_id=PROJECT_ID), None, None, None
        )
    assert caught.value.surface == trace_to_graph.TRACE_TO_GRAPH_CONSUMER
    fallback.assert_not_called()


@pytest.mark.django_db
def test_trace_to_graph_view_answers_503_for_a_preview(
    auth_client, trace, monkeypatch, missing
):
    monkeypatch.setattr(
        READER,
        lambda: FakeReader(
            [replace(missing, project_id=str(trace.project_id))],
            # The view first resolves the trace's newest project, then its row.
            newest_trace_project=str(trace.project_id),
            get_trace_row=None,
        ),
    )
    response = auth_client.post(
        "/agent-playground/graphs/from-trace/",
        {"trace_id": str(trace.id)},
        format="json",
    )
    assert response.status_code == 503, response.data


# --------------------------------------------------------------------------- #
# Falcon tools: read_trace_span and the trace explorer's _fetch_full_span
# --------------------------------------------------------------------------- #
def _organization_without_calls(monkeypatch):
    """The tools serve span content through the recording gate; an
    organization with no simulation call needs no evidence read, so these
    tests reach the trajectory checks with the gate still in the path."""
    monkeypatch.setattr(
        "simulate.utils.recording_visibility.organization_has_calls",
        lambda *_a, **_kw: False,
    )


def test_read_trace_span_full_content_or_tool_error(monkeypatch, full, missing):
    from ai_tools.base import ToolContext
    from ai_tools.tools.tracing.read_trace_span import (
        ReadTraceSpanInput,
        ReadTraceSpanTool,
    )
    from tracer.models.trace import Trace

    _organization_without_calls(monkeypatch)
    # The tool scopes the lookup with a positional Q (project_scope_q).
    monkeypatch.setattr(
        Trace.objects,
        "get",
        lambda *_a, **_kw: SimpleNamespace(project_id=PROJECT_ID),
    )

    def read(chspan):
        monkeypatch.setattr(READER, lambda: FakeReader([chspan]))
        return ReadTraceSpanTool().execute(
            ReadTraceSpanInput(trace_id=TRACE_ID, span_id=chspan.id, exact=True),
            ToolContext(user=None, organization=None, workspace=None),
        )

    result = read(full)
    assert not result.is_error and FULL_MARK in result.content
    result = read(span())
    assert not result.is_error and INLINE_INPUT in result.content
    result = read(missing)
    assert result.is_error and result.error_code == "CONTENT_UNAVAILABLE"
    assert PREVIEW not in result.content


def test_explore_trace_legacy_summarizes_full_content_or_refuses(
    monkeypatch, full, missing
):
    """explore_trace_legacy sends every span's input and output to an LLM: a
    side whose full content is unavailable refuses the call before the LLM
    is reached, and a span's metadata (JSON text on a CHSpan) is read as a
    dict instead of crashing the summary."""
    import litellm

    from ai_tools.base import ToolContext
    from ai_tools.tools.tracing.explore_trace import (
        ExploreTraceInput,
        ExploreTraceTool,
    )
    from tracer.models.trace import Trace

    class _Traces:
        def select_related(self, *_a):
            return self

        def get(self, *_a, **_kw):
            # The tool scopes the lookup with a positional Q (project_scope_q).
            return SimpleNamespace(id=TRACE_ID, project_id=PROJECT_ID)

    monkeypatch.setattr(Trace, "objects", _Traces())
    _organization_without_calls(monkeypatch)
    reply = SimpleNamespace(
        message=SimpleNamespace(content='{"sub_flows": [], "trace_overview": ""}')
    )
    completion = Mock(return_value=SimpleNamespace(choices=[reply]))
    monkeypatch.setattr(litellm, "completion", completion)

    def explore(chspan):
        completion.reset_mock()
        monkeypatch.setattr(READER, lambda: FakeReader([chspan]))
        return ExploreTraceTool().execute(
            ExploreTraceInput(trace_id=TRACE_ID),
            ToolContext(user=None, organization=None, workspace=None),
        )

    def summary_sent():
        completion.assert_called_once()
        return completion.call_args.kwargs["messages"][1]["content"]

    result = explore(full)
    assert not result.is_error
    assert FULL_MARK in summary_sent()

    result = explore(span(metadata=json.dumps({"goal": "answer it", "other": 1})))
    assert not result.is_error
    sent = summary_sent()
    assert INLINE_INPUT in sent
    assert '"goal": "answer it"' in sent and '"other"' not in sent

    result = explore(span(metadata="not json"))
    assert not result.is_error and INLINE_INPUT in summary_sent()

    result = explore(missing)
    assert result.is_error and result.error_code == "CONTENT_UNAVAILABLE"
    assert PREVIEW not in result.content
    completion.assert_not_called()


@pytest.mark.django_db
def test_trace_explorer_keeps_the_marker_and_both_callers_refuse(
    organization, workspace, monkeypatch, full, missing
):
    from ai_tools.base import ToolContext
    from ai_tools.tools.web import trace_explorer
    from model_hub.tests.test_eval_playground_call_recording_gate import (
        evidence_execute_for,
    )
    from tracer.models.project import Project
    from tracer.services import simulation_recordings

    # The explorer reads every stored row of the span's trace for recording
    # evidence: one plain span that links no simulation call.
    monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({TRACE_ID: [({}, {})]}),
    )
    project = Project.objects.create(
        name=f"explorer-{uuid.uuid4()}",
        organization=organization,
        workspace=workspace,
        model_type="GenerativeLLM",
        trace_type="observe",
    )
    monkeypatch.setattr(
        "tfc.middleware.workspace_context.get_current_organization",
        lambda: organization,
    )

    def fetch(chspan):
        chspan = replace(chspan, project_id=str(project.id))
        monkeypatch.setattr(READER, lambda: FakeReader([chspan]))
        return trace_explorer._fetch_full_span(chspan.id)

    got = fetch(full)
    assert got["input"] == json.loads(FULL_INPUT)
    assert CONTENT_UNAVAILABLE_KEY not in got
    assert CONTENT_UNAVAILABLE_KEY not in fetch(span())
    marked = fetch(missing)
    assert marked[CONTENT_UNAVAILABLE_KEY] == ["input"]

    tool = trace_explorer.TraceExplorerTool()
    # _span_detail over a loaded span carrying the marker, and over a summary
    # it fills from _fetch_full_span.
    refused = tool._span_detail([{**marked, "observation_type": "llm"}], marked["id"])
    assert refused.is_error and refused.error_code == "CONTENT_UNAVAILABLE"
    # The DB-backed span_detail below asks with raise_unavailable=True.
    monkeypatch.setattr(trace_explorer, "_fetch_full_span", lambda _id, **_kw: marked)
    refused = tool._span_detail(
        [{"id": marked["id"], "name": "root", "observation_type": "llm"}],
        marked["id"],
    )
    assert refused.is_error and PREVIEW not in refused.content
    shown = tool._span_detail([{**got, "observation_type": "llm"}], got["id"])
    assert not shown.is_error and FULL_MARK in shown.content

    # The DB-backed span_detail path.
    eval_id = f"guard-{uuid.uuid4()}"
    trace_explorer.load_context_data(eval_id, "session", {"traces": []})
    try:
        result = tool.execute(
            trace_explorer.TraceExploreInput(
                eval_id=eval_id,
                root="session",
                action="span_detail",
                query=marked["id"],
            ),
            ToolContext(user=None, organization=organization, workspace=workspace),
        )
    finally:
        trace_explorer.clear_context_data(eval_id)
    assert result.is_error and result.error_code == "CONTENT_UNAVAILABLE"
    assert PREVIEW not in result.content
