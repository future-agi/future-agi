"""Test Evaluation on a span or trace row builds the requested context.

The eval builder sends only the span (Spans mode) or only the trace id
(Traces mode). When the eval's Data Injection asks for session or trace
context, the playground used to build none and the evaluator skipped it
silently. The view now derives the row's trace and session from the stored
span/trace, inside the caller's organization, and the built context carries
the span input/output digest with the contradicting tool output.
"""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, create_autospec
from uuid import uuid4

import pytest
from rest_framework.test import APIRequestFactory, force_authenticate

from model_hub.views import separate_evals as playground
from tracer.models.project import Project
from tracer.models.trace import Trace
from tracer.services.clickhouse.v2.span_reader import (
    _DATA_KEYS,
    BoundedSpanList,
    CHSpanReader,
    _row_to_chspan,
)

pytestmark = pytest.mark.unit

START = datetime(2026, 11, 20, 9, tzinfo=UTC)
PROJECT_ID, OTHER_PROJECT_ID, SESSION_ID, TRACE_ID = (str(uuid4()) for _ in range(4))
ROOT_SPAN_ID, TOOL_SPAN_ID, REPLY_SPAN_ID = (uuid4().hex[:16] for _ in range(3))
TOOL_OUTPUT = json.dumps({"state": "awaiting_review", "reviewer": None})
REPLY = "Your cancellation is complete."


def _span(**overrides):
    row = dict.fromkeys(_DATA_KEYS, "")
    row.update(
        id=uuid4().hex[:16],
        project_id=PROJECT_ID,
        trace_id=TRACE_ID,
        trace_session_id=SESSION_ID,
        name="span",
        observation_type="llm",
        start_time=START,
        end_time=START + timedelta(seconds=1),
        latency_ms=1000,
        status="OK",
        total_tokens=0,
        prompt_tokens=0,
        completion_tokens=0,
        cost=0.0,
        attrs_string={},
        attrs_number={},
        attrs_bool={},
        is_deleted=0,
        streaming=None,
        temperature=None,
        top_p=None,
        max_tokens=None,
        metadata="{}",
        resource_attrs="{}",
        attributes_extra="{}",
        tags="[]",
        span_events="[]",
    )
    row.update(overrides)
    return _row_to_chspan(tuple(row[key] for key in _DATA_KEYS))


def _turn_spans():
    return [
        _span(
            id=ROOT_SPAN_ID,
            name="support_turn",
            observation_type="agent",
            input=json.dumps("Is my cancellation done?"),
            output=json.dumps(REPLY),
        ),
        _span(
            id=TOOL_SPAN_ID,
            parent_span_id=ROOT_SPAN_ID,
            name="get_cancel_state",
            observation_type="tool",
            start_time=START + timedelta(milliseconds=100),
            input=json.dumps({"order": "order-501"}),
            output=TOOL_OUTPUT,
        ),
        _span(
            id=REPLY_SPAN_ID,
            parent_span_id=ROOT_SPAN_ID,
            name="compose_reply",
            observation_type="llm",
            start_time=START + timedelta(milliseconds=200),
            input=json.dumps({"summary": "cancellation started earlier"}),
            output=json.dumps(REPLY),
        ),
    ]


class _Projects:
    def __init__(self, ids):
        self.ids = list(ids)

    def values_list(self, *_args, **_kwargs):
        return list(self.ids)

    def exists(self):
        return bool(self.ids)


class _PgTrace:
    """A matching Postgres ``Trace`` row."""

    def __init__(self, trace):
        self.trace = trace

    def first(self):
        return self.trace


class _NoPgTraces:
    """Collector-ingested data: no Postgres ``Trace`` rows."""

    def first(self):
        return None

    def order_by(self, *_args):
        return self

    def __getitem__(self, _key):
        return []

    def count(self):
        return 0

    def values_list(self, *_args, **_kwargs):
        return []


@pytest.fixture
def preview(monkeypatch):
    org = SimpleNamespace(id=uuid4())
    workspace = SimpleNamespace(id=uuid4())
    spans = _turn_spans()

    reader = create_autospec(CHSpanReader, instance=True)
    reader.__enter__.return_value = reader
    reader.get.return_value = spans[-1]
    reader.newest_trace_project.return_value = PROJECT_ID
    reader.get_trace_row.return_value = None
    reader.list_by_trace.return_value = spans
    reader.list_by_trace_bounded.return_value = BoundedSpanList(
        spans=spans, total=len(spans)
    )
    reader.trace_session_ids_by_trace_ids.return_value = {TRACE_ID: SESSION_ID}
    reader._resolve_session_ids_to_canonical.return_value = {SESSION_ID: SESSION_ID}
    reader.session_trace_ids.return_value = [TRACE_ID]
    reader.list_by_session.return_value = spans
    reader.list_by_session_bounded.return_value = BoundedSpanList(
        spans=spans, total=len(spans)
    )
    get_reader = Mock(return_value=reader)
    monkeypatch.setattr("tracer.services.clickhouse.v2.get_reader", get_reader)

    fields = {
        "project_id": PROJECT_ID,
        "display_name": None,
        "external_session_id": "external-session",
        "bookmarked": False,
        "first_seen": START,
    }
    resolve = Mock(return_value={SESSION_ID: fields})
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.trace_session_dict_reader.resolve_session_fields",
        resolve,
    )

    # The caller's organization owns PROJECT_ID (tests may add more).
    org_projects = [PROJECT_ID]

    def projects(**kwargs):
        if "id" in kwargs:
            return _Projects(
                [kwargs["id"]] if str(kwargs["id"]) in org_projects else []
            )
        return _Projects(org_projects)

    monkeypatch.setattr(Project.objects, "filter", projects)
    trace_lookups = []
    # Postgres ``Trace`` rows tests may seed; an id lookup matches one only
    # when its ``project_id__in`` (if any) names the row's project.
    pg_traces = []

    def traces(*_args, **kwargs):
        trace_lookups.append(kwargs)
        if "id" in kwargs:
            scope = kwargs.get("project_id__in")
            for trace in pg_traces:
                if str(trace.id) != str(kwargs["id"]):
                    continue
                if scope is None or str(trace.project_id) in {str(p) for p in scope}:
                    return _PgTrace(trace)
        return _NoPgTraces()

    monkeypatch.setattr(Trace.objects, "filter", traces)
    monkeypatch.setattr("tfc.ee_gates.turing_oss_gate_for_template", lambda *_: None)
    monkeypatch.setattr(
        playground, "read_trace_context_evidence", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        playground, "trace_context_for_run", lambda ctx, *_args, **_kwargs: ctx
    )
    monkeypatch.setattr(
        playground, "session_context_for_run", lambda ctx, *_args, **_kwargs: ctx
    )

    template = SimpleNamespace(config={}, model=None, criteria=None)
    monkeypatch.setattr(
        playground, "_get_accessible_eval_template", Mock(return_value=template)
    )
    run_eval = Mock(
        return_value={
            "output": "Failed",
            "reason": "model-free capture",
            "model": "",
            "metadata": {},
            "output_type": "Pass/Fail",
            "log_id": None,
        }
    )
    monkeypatch.setattr(playground, "run_eval_func", run_eval)

    def post(**payload):
        body = {"template_id": str(uuid4()), "model": "", "config": {}}
        body.update(payload)
        request = APIRequestFactory().post(
            "/model-hub/eval-playground/", body, format="json"
        )
        request.organization = org
        request.workspace = workspace
        force_authenticate(
            request, user=SimpleNamespace(is_authenticated=True, pk="user-1")
        )
        response = playground.EvalPlayGroundAPIView.as_view()(request)
        assert response.status_code == 200, response.data
        run_eval.assert_called_once()
        return run_eval.call_args.kwargs

    return SimpleNamespace(
        post=post,
        reader=reader,
        get_reader=get_reader,
        resolve=resolve,
        template=template,
        fields=fields,
        org_projects=org_projects,
        trace_lookups=trace_lookups,
        pg_traces=pg_traces,
    )


def _span_row(project=PROJECT_ID):
    """The span detail the builder sends as ``span_context`` for a Span row."""
    return {
        "id": REPLY_SPAN_ID,
        "span_id": REPLY_SPAN_ID,
        "project": project,
        "project_id": project,
        "trace": TRACE_ID,
        "trace_id": TRACE_ID,
        "name": "compose_reply",
        "observation_type": "llm",
        "output": REPLY,
    }


def _tool_outputs(context):
    return [e["output"] for e in context["span_io"]["entries"]]


def test_span_row_with_session_context_builds_the_session(preview):
    preview.template.config = {"data_injection": {"session_context": True}}

    kwargs = preview.post(span_context=_span_row())

    session = kwargs["session_context"]
    assert session is not None
    assert session["id"] == SESSION_ID
    assert [t["id"] for t in session["traces"]] == [TRACE_ID]
    assert TOOL_OUTPUT in _tool_outputs(session)
    assert kwargs["trace_context"] is None
    # The span is read again, pinned to the caller's project.
    preview.reader.get.assert_called_once_with(REPLY_SPAN_ID, project_ids=[PROJECT_ID])
    # The session read is narrowed to the verified span's project.
    preview.resolve.assert_called_once_with([SESSION_ID], project_id=PROJECT_ID)
    # The span carries its own session id, so no root-span lookup is needed.
    preview.reader.trace_session_ids_by_trace_ids.assert_not_called()


def test_child_span_without_session_id_falls_back_to_the_root_span(preview):
    """Ingestion may stamp the session on the root span only."""
    preview.template.config = {"data_injection": {"session_context": True}}
    preview.reader.get.return_value = _span(
        id=REPLY_SPAN_ID, parent_span_id=ROOT_SPAN_ID, trace_session_id=""
    )

    kwargs = preview.post(span_context=_span_row())

    assert kwargs["session_context"] is not None
    assert kwargs["session_context"]["id"] == SESSION_ID
    assert TOOL_OUTPUT in _tool_outputs(kwargs["session_context"])
    preview.reader.trace_session_ids_by_trace_ids.assert_called_once_with(
        [TRACE_ID], project_ids=[PROJECT_ID]
    )


def test_span_row_without_any_session_builds_none(preview):
    preview.template.config = {"data_injection": {"session_context": True}}
    preview.reader.get.return_value = _span(id=REPLY_SPAN_ID, trace_session_id="")
    preview.reader.trace_session_ids_by_trace_ids.return_value = {}

    kwargs = preview.post(span_context=_span_row())

    assert kwargs["session_context"] is None
    preview.resolve.assert_not_called()


def test_span_row_with_trace_context_builds_the_trace(preview):
    preview.template.config = {"data_injection": {"trace_context": True}}

    kwargs = preview.post(span_context=_span_row())

    trace = kwargs["trace_context"]
    assert trace is not None
    assert trace["id"] == TRACE_ID
    assert [s["id"] for s in trace["spans"]] == [
        ROOT_SPAN_ID,
        TOOL_SPAN_ID,
        REPLY_SPAN_ID,
    ]
    assert TOOL_OUTPUT in _tool_outputs(trace)
    assert kwargs["session_context"] is None
    preview.reader.newest_trace_project.assert_called_once_with(TRACE_ID, [PROJECT_ID])


def test_derived_trace_is_pinned_to_the_span_project(preview):
    """The same trace id in another of the org's projects is not read."""
    preview.org_projects.append(str(uuid4()))
    preview.template.config = {"data_injection": {"trace_context": True}}

    kwargs = preview.post(span_context=_span_row())

    assert kwargs["trace_context"] is not None
    preview.reader.get.assert_called_once_with(REPLY_SPAN_ID, project_ids=[PROJECT_ID])
    preview.reader.newest_trace_project.assert_called_once_with(TRACE_ID, [PROJECT_ID])
    preview.reader.list_by_trace_bounded.assert_called_once()
    assert preview.reader.list_by_trace_bounded.call_args.args == (TRACE_ID,)
    assert (
        preview.reader.list_by_trace_bounded.call_args.kwargs["project_id"]
        == PROJECT_ID
    )
    preview.reader.list_by_trace.assert_not_called()


def test_session_reference_in_the_prompt_counts_as_a_request(preview):
    preview.template.config = {
        "rule_prompt": "Check {{output}} against everything in {{session}}."
    }

    kwargs = preview.post(span_context=_span_row())

    assert TOOL_OUTPUT in _tool_outputs(kwargs["session_context"])


def test_runtime_run_config_flag_counts_as_a_request(preview):
    kwargs = preview.post(
        span_context=_span_row(),
        config={"run_config": {"data_injection": {"session_context": True}}},
    )
    assert kwargs["session_context"] is not None


def test_trace_row_with_session_context_builds_the_session(preview):
    preview.template.config = {"data_injection": {"session_context": True}}

    kwargs = preview.post(trace_id=TRACE_ID)

    assert TOOL_OUTPUT in _tool_outputs(kwargs["session_context"])
    # The trace row's trace context is still built from the sent id.
    assert TOOL_OUTPUT in _tool_outputs(kwargs["trace_context"])
    preview.reader.trace_session_ids_by_trace_ids.assert_called_once_with(
        [TRACE_ID], project_ids=[PROJECT_ID]
    )
    preview.reader.get.assert_not_called()


def test_no_request_means_no_derivation(preview):
    kwargs = preview.post(span_context=_span_row())

    assert kwargs["session_context"] is None
    assert kwargs["trace_context"] is None
    preview.get_reader.assert_not_called()
    preview.resolve.assert_not_called()


def test_foreign_project_hint_is_not_trusted(preview):
    preview.template.config = {"data_injection": {"session_context": True}}

    preview.post(span_context=_span_row(project=OTHER_PROJECT_ID))

    # The read stays inside the caller's projects whatever the row claims.
    preview.reader.get.assert_called_once_with(REPLY_SPAN_ID, project_ids=[PROJECT_ID])


@pytest.mark.parametrize("case", ["span-missing", "span-in-foreign-project"])
def test_unverified_span_builds_no_context(preview, case):
    preview.template.config = {"data_injection": {"session_context": True}}
    preview.reader.get.return_value = (
        None if case == "span-missing" else _span(project_id=OTHER_PROJECT_ID)
    )

    kwargs = preview.post(span_context=_span_row())

    assert kwargs["session_context"] is None
    preview.resolve.assert_not_called()
    preview.reader.list_by_session.assert_not_called()
    preview.reader.list_by_session_bounded.assert_not_called()


def test_session_of_another_organization_is_not_built(preview):
    preview.template.config = {"data_injection": {"session_context": True}}
    preview.fields["project_id"] = OTHER_PROJECT_ID

    kwargs = preview.post(span_context=_span_row())

    assert kwargs["session_context"] is None
    preview.reader.list_by_session.assert_not_called()
    preview.reader.list_by_session_bounded.assert_not_called()


BOTH_CONTEXTS = {"data_injection": {"trace_context": True, "session_context": True}}


def test_span_id_of_another_organization_builds_no_context(preview):
    """A span id that exists only in another organization's project: the
    scoped read finds nothing, so neither trace nor session context is
    derived, and no read leaves the caller's projects."""
    preview.template.config = BOTH_CONTEXTS
    # The read is pinned to the caller's projects, where this span is absent.
    preview.reader.get.return_value = None

    kwargs = preview.post(span_context=_span_row(project=OTHER_PROJECT_ID))

    assert kwargs["trace_context"] is None
    assert kwargs["session_context"] is None
    preview.reader.get.assert_called_once_with(REPLY_SPAN_ID, project_ids=[PROJECT_ID])
    preview.reader.newest_trace_project.assert_not_called()
    preview.reader.list_by_trace.assert_not_called()
    preview.reader.list_by_trace_bounded.assert_not_called()
    preview.reader.trace_session_ids_by_trace_ids.assert_not_called()
    preview.reader.list_by_session_bounded.assert_not_called()
    preview.resolve.assert_not_called()


def test_span_read_back_from_another_organization_builds_no_context(preview):
    """The post-read check: should the scoped read ever hand back a span
    stored in a project outside the caller's organization, its trace,
    session and project are not used."""
    preview.template.config = BOTH_CONTEXTS
    preview.reader.get.return_value = _span(
        id=REPLY_SPAN_ID, project_id=OTHER_PROJECT_ID
    )

    kwargs = preview.post(span_context=_span_row())

    assert kwargs["trace_context"] is None
    assert kwargs["session_context"] is None
    preview.reader.get.assert_called_once_with(REPLY_SPAN_ID, project_ids=[PROJECT_ID])
    preview.reader.newest_trace_project.assert_not_called()
    preview.reader.list_by_trace.assert_not_called()
    preview.reader.list_by_trace_bounded.assert_not_called()
    preview.reader.trace_session_ids_by_trace_ids.assert_not_called()
    preview.reader.list_by_session.assert_not_called()
    preview.reader.list_by_session_bounded.assert_not_called()
    preview.resolve.assert_not_called()


def test_trace_id_of_another_organization_builds_no_context(preview):
    """Traces mode with a trace id held only by another organization."""
    foreign_trace_id = str(uuid4())
    preview.template.config = BOTH_CONTEXTS
    lookups = []

    def newest_trace_project(trace_id, project_ids):
        project_ids = [str(p) for p in project_ids]
        lookups.append(project_ids)
        # Present in the caller's projects only for the caller's own trace.
        return PROJECT_ID if trace_id == TRACE_ID else None

    preview.reader.newest_trace_project.side_effect = newest_trace_project

    kwargs = preview.post(trace_id=foreign_trace_id)

    assert kwargs["trace_context"] is None
    assert kwargs["session_context"] is None
    # Every lookup was confined to the caller's own projects.
    assert lookups
    assert all(ids == [PROJECT_ID] for ids in lookups)
    preview.reader.list_by_trace.assert_not_called()
    preview.reader.list_by_trace_bounded.assert_not_called()
    preview.reader.trace_session_ids_by_trace_ids.assert_not_called()
    preview.reader.list_by_session_bounded.assert_not_called()
    preview.resolve.assert_not_called()


def test_trace_id_lookup_is_pinned_to_the_workspace_projects(preview):
    """``Trace`` has no workspace field, so the Postgres lookup of a sent
    trace id names the caller's projects (``Project.objects``, which the
    request's workspace narrows), not only the organization."""
    preview.template.config = {"data_injection": {"trace_context": True}}

    kwargs = preview.post(trace_id=TRACE_ID)

    assert kwargs["trace_context"] is not None
    assert preview.trace_lookups
    assert all(
        [str(p) for p in lookup["project_id__in"]] == [PROJECT_ID]
        for lookup in preview.trace_lookups
        if "id" in lookup
    )


def _trace_outside_the_workspace(preview):
    """Seed a trace stored, in Postgres and ClickHouse, only under a project
    of the organization that is not among the caller's (workspace's)
    projects. Every read finds it unless scoped to the caller's projects."""
    outside_project_id = str(uuid4())
    preview.pg_traces.append(Trace(id=TRACE_ID, project_id=outside_project_id))
    lookups = []

    def newest_trace_project(trace_id, project_ids):
        project_ids = [str(p) for p in project_ids]
        lookups.append(project_ids)
        return outside_project_id if outside_project_id in project_ids else None

    preview.reader.newest_trace_project.side_effect = newest_trace_project
    return outside_project_id, lookups


def _assert_no_trace_read(preview):
    preview.reader.get_trace_row.assert_not_called()
    preview.reader.list_by_trace.assert_not_called()
    preview.reader.list_by_trace_bounded.assert_not_called()
    # Every Postgres id lookup named only the caller's projects.
    assert all(
        [str(p) for p in lookup["project_id__in"]] == [PROJECT_ID]
        for lookup in preview.trace_lookups
        if "id" in lookup
    )


def test_trace_of_a_project_outside_the_workspace_is_not_read(preview):
    """The trace's project is not among the caller's projects (another
    workspace): nothing of the trace is read or sent to the judge."""
    preview.template.config = {"data_injection": {"trace_context": True}}
    _outside, lookups = _trace_outside_the_workspace(preview)

    kwargs = preview.post(trace_id=TRACE_ID)

    assert kwargs["trace_context"] is None
    assert any("id" in lookup for lookup in preview.trace_lookups)
    assert lookups == [[PROJECT_ID]]
    _assert_no_trace_read(preview)


def test_pinned_project_outside_the_workspace_is_ignored(preview):
    """A pinned ``project_id`` that is not one of the caller's projects does
    not widen the read to it: the trace stored there is not returned."""
    outside, lookups = _trace_outside_the_workspace(preview)

    result = playground._playground_trace_and_spans_bounded(
        TRACE_ID, SimpleNamespace(id=uuid4()), project_id=outside, bounded=True
    )

    assert result == (None, [], None)
    assert all(ids == [PROJECT_ID] for ids in lookups)
    _assert_no_trace_read(preview)


def test_derived_session_read_is_capped(preview):
    preview.template.config = {"data_injection": {"session_context": True}}

    kwargs = preview.post(span_context=_span_row())

    assert kwargs["session_context"] is not None
    preview.reader.list_by_session_bounded.assert_called_once()
    assert preview.reader.list_by_session_bounded.call_args.kwargs["limit"] > 0
    preview.reader.list_by_session.assert_not_called()


def test_supplied_session_id_is_not_rederived(preview):
    preview.template.config = {"data_injection": {"session_context": True}}

    kwargs = preview.post(session_id=SESSION_ID)

    assert kwargs["session_context"] is not None
    preview.reader.get.assert_not_called()
    preview.reader.trace_session_ids_by_trace_ids.assert_not_called()


def test_trace_request_with_project_id_pins_lookup_to_that_project(preview):
    """When two authorized projects share a trace_id, sending project_id pins
    the playground lookup to the previewed project."""
    preview.org_projects.append(OTHER_PROJECT_ID)
    preview.template.config = {"data_injection": {"trace_context": True}}
    preview.reader.newest_trace_project.side_effect = (
        lambda _tid, pids: OTHER_PROJECT_ID if OTHER_PROJECT_ID in pids else pids[0]
    )
    other_spans = [_span(project_id=OTHER_PROJECT_ID, output=json.dumps("other"))]
    default_spans = preview.reader.list_by_trace_bounded.return_value.spans

    def list_bounded(_tid, *, project_id, **_kwargs):
        spans = other_spans if project_id == OTHER_PROJECT_ID else default_spans
        return BoundedSpanList(spans=spans, total=len(spans))

    preview.reader.list_by_trace_bounded.side_effect = list_bounded

    kwargs = preview.post(trace_id=TRACE_ID, project_id=PROJECT_ID)

    assert kwargs["trace_context"] is not None
    preview.reader.newest_trace_project.assert_called_once_with(TRACE_ID, [PROJECT_ID])
    assert preview.reader.list_by_trace_bounded.call_args.kwargs["project_id"] == (
        PROJECT_ID
    )
    assert all(
        [str(p) for p in lookup["project_id__in"]] == [PROJECT_ID]
        for lookup in preview.trace_lookups
        if "id" in lookup
    )


def test_trace_request_with_unowned_project_id_returns_no_trace_context(preview):
    """Sending a project_id outside the caller's authorized projects returns no
    trace_context and reads no trace spans."""
    preview.template.config = {"data_injection": {"trace_context": True}}

    kwargs = preview.post(trace_id=TRACE_ID, project_id=OTHER_PROJECT_ID)

    assert kwargs["trace_context"] is None
    _assert_no_trace_read(preview)


def test_trace_request_with_project_id_pins_derived_session_context(preview):
    """When two authorized projects share a trace_id, sending project_id pins
    derived session_context lookup to that project."""
    preview.org_projects.append(OTHER_PROJECT_ID)
    preview.template.config = {"data_injection": {"session_context": True}}
    preview.reader.newest_trace_project.side_effect = (
        lambda _tid, pids: OTHER_PROJECT_ID if OTHER_PROJECT_ID in pids else pids[0]
    )

    kwargs = preview.post(trace_id=TRACE_ID, project_id=PROJECT_ID)

    assert kwargs["session_context"] is not None
    preview.reader.newest_trace_project.assert_called_once_with(TRACE_ID, [PROJECT_ID])
    preview.reader.trace_session_ids_by_trace_ids.assert_called_once_with(
        [TRACE_ID], project_ids=[PROJECT_ID]
    )


def test_trace_request_with_unowned_project_id_skips_derived_session_context(preview):
    """Sending an unowned project_id skips derived session_context lookup."""
    preview.template.config = {"data_injection": {"session_context": True}}

    kwargs = preview.post(trace_id=TRACE_ID, project_id=OTHER_PROJECT_ID)

    assert kwargs["session_context"] is None
    preview.reader.newest_trace_project.assert_not_called()
    preview.reader.trace_session_ids_by_trace_ids.assert_not_called()


def test_tool_call_loop_preview_pins_project_id_and_rejects_unowned(
    preview, monkeypatch
):
    """Tool-call-loop preview pins lookup to project_id and refuses unowned
    projects with HTTP 400."""
    from types import SimpleNamespace

    from model_hub.views.separate_evals import EvalPlayGroundViewSet

    preview.org_projects.append(OTHER_PROJECT_ID)
    preview.reader.newest_trace_project.side_effect = (
        lambda _tid, pids: OTHER_PROJECT_ID if OTHER_PROJECT_ID in pids else pids[0]
    )
    seen_get_trace: list[tuple[str, str]] = []

    def fake_get_trace(tid, *, project_id=""):
        seen_get_trace.append((tid, project_id))
        return SimpleNamespace(id=tid, project_id=project_id)

    monkeypatch.setattr(
        "tracer.services.tool_call_loop_input.is_tool_call_loop_eval",
        lambda _tpl: True,
    )
    monkeypatch.setattr(
        "tracer.services.tool_call_loop_input.trace_tool_call_input",
        lambda _trace, _tpl, _cfg: {"input": "loop"},
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.eval_loader.get_trace", fake_get_trace
    )
    monkeypatch.setattr(
        "tracer.models.project.Project.objects.filter",
        lambda **kw: SimpleNamespace(
            values_list=lambda *_a, **_k: list(preview.org_projects),
            exists=lambda: str(kw.get("id")) in preview.org_projects,
        ),
    )

    kwargs = preview.post(trace_id=TRACE_ID, project_id=PROJECT_ID)
    assert kwargs["mapping"] == {"input": "loop"}
    assert seen_get_trace == [(TRACE_ID, PROJECT_ID)]

    preview.org_projects.remove(OTHER_PROJECT_ID)
    seen_get_trace.clear()
    view = EvalPlayGroundViewSet()
    req = SimpleNamespace(
        user=SimpleNamespace(organization=preview.org),
        data={
            "template_id": str(preview.template.id),
            "trace_id": TRACE_ID,
            "project_id": OTHER_PROJECT_ID,
            "mapping": {},
        },
    )
    resp = view.create(req)
    assert resp.status_code == 400
    assert seen_get_trace == []
