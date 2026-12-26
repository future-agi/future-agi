"""Reader gaps left after the consumer guard: request paths, metrics reads,
eval playground requests, error-feed displays and the RCA and session
navigation searches never treat a stored preview as content, and never turn
a trajectory read error into a 500, a 404 or an empty answer.

A compacted (``items_v1``) span is rebuilt from ``trajectory_items``; when a
side cannot be, the reader keeps the stored preview and marks the side
``missing``. Here each surface either reads the full rebuilt content, needs
no content at all, or refuses that side visibly (a 503 on a request path, a
fixed marker on a display, a skipped and logged item in a grouping step, a
typed error from a search). Inline spans behave as before.

Spans are hydrated by the real ``hydrate_chspans`` (see
``trajectory_consumer_support``); only ClickHouse and the reader around it
are stand-ins.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
from structlog.testing import capture_logs

from tracer.services.clickhouse.v2 import trajectory_hydration as th
from tracer.services.clickhouse.v2 import trajectory_refs, trajectory_sql
from tracer.services.clickhouse.v2.trajectory_hydration import (
    CONTENT_HYDRATED,
    CONTENT_MISSING,
    CONTENT_UNAVAILABLE_KEY,
    CONTENT_UNAVAILABLE_TEXT,
    CSV_UNAVAILABLE_PREFIX,
    TrajectoryContentUnavailable,
    TrajectoryHydrationUnavailable,
    TrajectoryReadState,
    pinned_read_state,
    unavailable_sides,
)
from tracer.tests.trajectory_consumer_support import (
    FULL_INPUT,
    FULL_MARK,
    INLINE_INPUT,
    OLD,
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


def _not_yet_visible():
    return TrajectoryHydrationUnavailable("items_not_yet_visible")


# --------------------------------------------------------------------------- #
# A2: run insights read scalar metrics only
# --------------------------------------------------------------------------- #
def test_scalar_metrics_read_projects_no_content_and_never_hydrates(monkeypatch):
    from tracer.services.clickhouse.v2 import span_reader
    from tracer.services.clickhouse.v2.span_reader import UnscopedSpanReadError

    sent: list[tuple[str, dict]] = []

    class _Client:
        def query(self, sql, parameters=None, settings=None):
            sent.append((sql, parameters))
            return SimpleNamespace(
                result_rows=[
                    ("span-1", TRACE_ID, "", 10, 0.5, 7),
                    ("span-2", TRACE_ID, "span-1", 4, None, 3),
                ]
            )

    def probe_fails(*_args, **_kwargs):
        raise TrajectoryHydrationUnavailable("read_state_probe_failed")

    # Neither a failed read-state probe nor items of an items_v1 span that
    # are not visible yet can reach this read: it never asks for either.
    monkeypatch.setattr(span_reader, "trajectory_read_state", probe_fails)
    reader = span_reader.CHSpanReader.__new__(span_reader.CHSpanReader)
    reader._client = _Client()

    root, child = reader.scalar_metrics_by_trace_ids([TRACE_ID], project_id=PROJECT_ID)
    assert (root.trace_id, root.parent_span_id, root.latency_ms) == (TRACE_ID, "", 10)
    assert (root.cost, root.total_tokens) == (0.5, 7)
    assert (child.parent_span_id, child.cost) == ("span-1", None)

    # One statement and no items query; no content or pointer column.
    ((sql, params),) = sent
    for column in ("input", "output", "attributes_extra", *th.TRAJECTORY_SPAN_COLUMNS):
        assert column not in sql
    assert params == {"trace_ids": (TRACE_ID,), "pid": PROJECT_ID}

    with pytest.raises(UnscopedSpanReadError):
        reader.scalar_metrics_by_trace_ids([TRACE_ID])
    assert reader.scalar_metrics_by_trace_ids([], project_id=PROJECT_ID) == []


@pytest.mark.django_db
def test_run_insights_answer_while_trajectory_items_are_not_visible(
    auth_client, project_version, monkeypatch
):
    from tracer.models.trace import Trace
    from tracer.views import project_version as project_version_views

    trace = Trace.objects.create(
        project=project_version.project,
        project_version=project_version,
        name="run trace",
        input={},
        output={},
    )

    class _Reader(FakeReader):
        # The hydrating read: an items_v1 span's items not visible yet.
        def list_by_trace_ids(self, *_args, **_kwargs):
            raise _not_yet_visible()

    reader = _Reader(
        [
            SimpleNamespace(
                id="root",
                trace_id=str(trace.id),
                parent_span_id="",
                latency_ms=120,
                cost=0.25,
                total_tokens=30,
            ),
            SimpleNamespace(
                id="child",
                trace_id=str(trace.id),
                parent_span_id="root",
                latency_ms=50,
                cost=0.75,
                total_tokens=10,
            ),
        ]
    )
    monkeypatch.setattr(project_version_views, "get_reader", lambda: reader)
    monkeypatch.setattr(
        project_version_views.SQL_query_handler,
        "evals_insight_query",
        lambda _project_version_id: [],
    )

    response = auth_client.get(
        "/tracer/project-version/get_run_insights/",
        {"project_version_id": str(project_version.id)},
    )

    assert response.status_code == 200, response.data
    metrics = response.data.get("result", response.data)["system_metrics"]
    assert metrics["avg_latency_ms"] == 120  # root spans only
    assert metrics["avg_cost"] == 0.5
    assert metrics["avg_tokens"] == 20
    assert [call[0] for call in reader.calls] == ["scalar_metrics_by_trace_ids"]


@pytest.mark.django_db
def test_run_insights_of_a_large_run_are_read_in_batches(
    auth_client, project_version, monkeypatch
):
    from tracer.models.trace import Trace
    from tracer.views import project_version as project_version_views

    ids = [
        str(
            Trace.objects.create(
                project=project_version.project,
                project_version=project_version,
                name=f"run trace {index}",
                input={},
                output={},
            ).id
        )
        for index in range(7)
    ]
    slow, costly = ids[0], ids[-1]
    batches = []

    class _Reader(FakeReader):
        def scalar_metrics_by_trace_ids(self, trace_ids, *, project_id):
            assert project_id == str(project_version.project_id)
            batches.append(list(trace_ids))
            return [
                SimpleNamespace(
                    id=f"root-{trace_id}",
                    trace_id=trace_id,
                    parent_span_id="",
                    latency_ms=1000 if trace_id == slow else 100,
                    cost=5.0 if trace_id == costly else 0.5,
                    total_tokens=10,
                )
                for trace_id in trace_ids
            ]

    monkeypatch.setattr(project_version_views, "_INSIGHTS_TRACE_BATCH_SIZE", 3)
    monkeypatch.setattr(project_version_views, "get_reader", lambda: _Reader())
    monkeypatch.setattr(
        project_version_views.SQL_query_handler,
        "evals_insight_query",
        lambda _project_version_id: [],
    )

    response = auth_client.get(
        "/tracer/project-version/get_run_insights/",
        {"project_version_id": str(project_version.id)},
    )

    assert response.status_code == 200, response.data
    assert [len(batch) for batch in batches] == [3, 3, 1]
    assert sorted(trace_id for batch in batches for trace_id in batch) == sorted(ids)
    # The averages and outliers are those of the whole run, not of a batch.
    result = response.data.get("result", response.data)
    assert result["system_metrics"]["avg_latency_ms"] == pytest.approx(1600 / 7)
    assert result["system_metrics"]["avg_cost"] == pytest.approx(8 / 7, abs=1e-6)
    assert result["system_metrics"]["avg_tokens"] == 10
    assert result["eval_metrics"]["failed_latency"]["failed_trace_ids"] == [slow]
    assert result["eval_metrics"]["failed_cost"]["failed_trace_ids"] == [costly]


# --------------------------------------------------------------------------- #
# A4: observe trace and voice lists (and their CSV export) answer 503
# --------------------------------------------------------------------------- #
def _list_request(validated):
    request = MagicMock()
    request.query_params = {"project_id": PROJECT_ID}
    request.validated_query_data = validated
    request.user.organization = SimpleNamespace(id="org-1")
    return request


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("error", "retry_after"),
    [
        (TrajectoryHydrationUnavailable("items_not_yet_visible"), "5"),
        (TrajectoryContentUnavailable("gone", span_ids=("s",), surface="x"), None),
    ],
    ids=["items_not_yet_visible", "content_unavailable"],
)
def test_observe_lists_and_export_answer_503_for_trajectory_errors(error, retry_after):
    from accounts.authentication import custom_exception_handler
    from tracer.views.trace import TraceView

    raised = []

    trace_request = _list_request(
        {"project_id": PROJECT_ID, "filters": [], "page_number": 0, "page_size": 10}
    )
    observe_project = SimpleNamespace(trace_type="observe", name="Observe")
    with (
        patch("tracer.views.trace._project_queryset_for_request") as projects,
        patch("tracer.views.trace.V2AnalyticsQueryService"),
        patch.object(
            TraceView, "_list_traces_of_session_clickhouse", side_effect=error
        ) as internal_list,
        pytest.raises(type(error)) as caught,
    ):
        projects.return_value.filter.return_value.first.return_value = observe_project
        TraceView.list_traces_of_session.__wrapped__(TraceView(), trace_request)
    internal_list.assert_called_once()
    raised.append(caught.value)

    voice_request = _list_request(
        {
            "project_id": PROJECT_ID,
            "filters": [],
            "page": 1,
            "page_size": 10,
            "cursor_mode": False,
            "allow_sampled": False,
        }
    )
    view = TraceView()
    view.request = voice_request
    with (
        # The voice list reads the project in the request's own scope.
        patch("tracer.views.trace.request_project_queryset"),
        patch("tracer.views.trace.V2AnalyticsQueryService"),
        patch.object(
            TraceView, "_list_voice_calls_clickhouse", side_effect=error
        ) as internal_list,
        pytest.raises(type(error)) as caught,
    ):
        TraceView.list_voice_calls.__wrapped__(view, voice_request)
    internal_list.assert_called_once()
    raised.append(caught.value)

    # The CSV export wraps the trace list: it does not turn the error into a
    # 500 either.
    with (
        patch("tracer.views.trace._project_queryset_for_request") as projects,
        patch("tracer.views.trace._has_voice_conversation_roots", return_value=False),
        patch.object(TraceView, "list_traces_of_session", side_effect=error),
        pytest.raises(type(error)) as caught,
    ):
        projects.return_value.filter.return_value.first.return_value = observe_project
        TraceView().get_trace_export_data(_list_request({}))
    raised.append(caught.value)

    for exc in raised:
        response = custom_exception_handler(exc, context={})
        assert response.status_code == 503
        assert response.headers.get("Retry-After") == retry_after


# --------------------------------------------------------------------------- #
# B3: composite eval execute / execute-adhoc refuse a marked context
# --------------------------------------------------------------------------- #
@pytest.fixture
def composite(auth_client, organization, workspace, monkeypatch):
    from model_hub.models.choices import OwnerChoices
    from model_hub.models.evals_metric import CompositeEvalChild, EvalTemplate

    suffix = uuid.uuid4().hex[:8]
    child = EvalTemplate.no_workspace_objects.create(
        name=f"guard-child-{suffix}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "Pass/Fail"},
        eval_tags=["llm"],
        visible_ui=True,
    )
    parent = EvalTemplate.no_workspace_objects.create(
        name=f"guard-composite-{suffix}",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={},
        visible_ui=True,
        template_type="composite",
        aggregation_enabled=False,
    )
    CompositeEvalChild.objects.create(parent=parent, child=child, order=0, weight=1.0)
    run_eval = Mock(
        return_value={
            "output": "Passed",
            "reason": "stand-in",
            "output_type": "Pass/Fail",
            "log_id": None,
        }
    )
    # Each child runs through run_eval_func, imported where it is called.
    monkeypatch.setattr("model_hub.views.utils.evals.run_eval_func", run_eval)

    def post(*, adhoc=False, **contexts):
        run_eval.reset_mock()
        body = {"mapping": {"input": "mapped"}, **contexts}
        if adhoc:
            return auth_client.post(
                "/model-hub/eval-templates/composite/execute-adhoc/",
                {**body, "child_template_ids": [str(child.id)]},
                format="json",
            )
        return auth_client.post(
            f"/model-hub/eval-templates/{parent.id}/composite/execute/",
            body,
            format="json",
        )

    return SimpleNamespace(post=post, run_eval=run_eval, child=child)


def _span_details_context(chspan):
    """The span_context the client posts: the span-details payload, which
    carries the marker for a side whose full content was not read."""
    context = {"id": chspan.id, "input": chspan.input, "output": chspan.output}
    if sides := unavailable_sides(chspan):
        context[CONTENT_UNAVAILABLE_KEY] = sides
    return context


@pytest.mark.django_db
def test_composite_execute_evaluates_an_items_v1_span_on_its_full_content(
    composite, full
):
    response = composite.post(span_context=_span_details_context(full))
    assert response.status_code == 200, response.data
    context = composite.run_eval.call_args.kwargs["span_context"]
    assert context["input"] == FULL_INPUT
    assert CONTENT_UNAVAILABLE_KEY not in context

    response = composite.post(span_context=_span_details_context(span()))
    assert response.status_code == 200, response.data
    assert composite.run_eval.call_args.kwargs["span_context"]["input"] == INLINE_INPUT


@pytest.mark.django_db
@pytest.mark.parametrize("adhoc", [False, True], ids=["execute", "execute_adhoc"])
def test_composite_execute_refuses_a_marked_context_with_a_503(
    composite, missing, adhoc
):
    response = composite.post(adhoc=adhoc, span_context=_span_details_context(missing))
    assert response.status_code == 503, response.data
    assert response.data["code"] == "trace_content_unsupported"
    composite.run_eval.assert_not_called()

    # A trace row whose root input is only a preview is refused the same way.
    response = composite.post(
        adhoc=adhoc,
        trace_context={
            "id": TRACE_ID,
            "input": PREVIEW,
            CONTENT_UNAVAILABLE_KEY: ["input"],
        },
    )
    assert response.status_code == 503, response.data
    composite.run_eval.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("adhoc", [False, True], ids=["execute", "execute_adhoc"])
def test_composite_execute_refuses_only_the_sides_its_mapping_reads(
    composite, missing, adhoc
):
    # The browser sends each mapped value's path in config.mapping_paths. The
    # value was read from the full output: the marked input is not refused,
    # and no child sees its preview.
    response = composite.post(
        adhoc=adhoc,
        config={"mapping_paths": {"input": "output"}},
        span_context=_span_details_context(missing),
    )
    assert response.status_code == 200, response.data
    call = composite.run_eval.call_args
    assert call.kwargs["span_context"]["input"] == CONTENT_UNAVAILABLE_TEXT
    assert call.kwargs["span_context"]["output"] == OUTPUT
    # The paths never reach a child's runtime config.
    assert "mapping_paths" not in call.args[0]

    # The value was read from the marked input: refused.
    for path in ("input", "input.messages.0.content", "span_attributes.input.value"):
        response = composite.post(
            adhoc=adhoc,
            config={"mapping_paths": {"input": path}},
            span_context=_span_details_context(missing),
        )
        assert response.status_code == 503, response.data
        assert response.data["code"] == "trace_content_unsupported"
        composite.run_eval.assert_not_called()

    # A trace row: the posted row's sides are the root's input and output.
    trace_row = {"id": TRACE_ID, "input": PREVIEW, CONTENT_UNAVAILABLE_KEY: ["input"]}
    for path, status in (("input", 503), ("output", 200), ("input.mime_type", 200)):
        response = composite.post(
            adhoc=adhoc,
            config={"mapping_paths": {"input": path}},
            trace_context=trace_row,
        )
        assert response.status_code == status, response.data

    # A whole span or collection holds every side of the span(s) it names,
    # and which span an index names is not known from the posted row: any
    # marked side of the row is refused, a full row is evaluated.
    full_row = {"id": TRACE_ID, "input": INLINE_INPUT, "output": OUTPUT}
    for path in ("spans.0", "spans", "observation_span.1", "observation_span"):
        for row, status in ((trace_row, 503), (full_row, 200)):
            response = composite.post(
                adhoc=adhoc,
                config={"mapping_paths": {"input": path}},
                trace_context=row,
            )
            assert response.status_code == status, response.data


@pytest.mark.django_db
@pytest.mark.parametrize("adhoc", [False, True], ids=["execute", "execute_adhoc"])
@pytest.mark.parametrize("eval_type_id", ["AgentEvaluator", "CustomCodeEval"])
def test_composite_with_a_whole_context_child_refuses_any_marked_side(
    composite, missing, adhoc, eval_type_id
):
    from model_hub.models.evals_metric import EvalTemplate

    # An agent or code child reads the contexts whole, not only the mapped
    # values: a marked side is refused even when the value was read from the
    # full output.
    EvalTemplate.no_workspace_objects.filter(id=composite.child.id).update(
        config={**composite.child.config, "eval_type_id": eval_type_id}
    )
    trace_row = {"id": TRACE_ID, "input": PREVIEW, CONTENT_UNAVAILABLE_KEY: ["input"]}
    for contexts in (
        {"span_context": _span_details_context(missing)},
        {"trace_context": trace_row},
    ):
        response = composite.post(
            adhoc=adhoc, config={"mapping_paths": {"input": "output"}}, **contexts
        )
        assert response.status_code == 503, response.data
        assert response.data["code"] == "trace_content_unsupported"
        composite.run_eval.assert_not_called()

    # A full context is evaluated as before.
    response = composite.post(
        adhoc=adhoc,
        config={"mapping_paths": {"input": "output"}},
        span_context=_span_details_context(span()),
    )
    assert response.status_code == 200, response.data
    assert composite.run_eval.call_args.kwargs["span_context"]["input"] == INLINE_INPUT


_NESTED_MARKED_SPAN = {
    "id": "span-2",
    "input": PREVIEW,
    "output": OUTPUT,
    CONTENT_UNAVAILABLE_KEY: ["input"],
}
_NESTED_FULL_SPAN = {"id": "span-1", "input": INLINE_INPUT, "output": OUTPUT}

# Posted contexts a child reading them whole must refuse: a Session row whose
# first message (a column other than input or output) is only the stored
# preview, as the session list marks it, a marked call context, and a marked
# span nested in a trace_context under ``spans`` or ``observation_span``.
_MARKED_WHOLE_READ_CONTEXTS = {
    "session_context": {
        "session_context": {
            "id": "session-1",
            "first_message": PREVIEW,
            "last_message": OUTPUT,
            CONTENT_UNAVAILABLE_KEY: ["first_message"],
        },
    },
    # No id: a call_context whose id names a call is replaced by the context
    # the server builds for that call; one with no id is handed on as sent.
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
@pytest.mark.parametrize("adhoc", [False, True], ids=["execute", "execute_adhoc"])
@pytest.mark.parametrize("posted", list(_MARKED_WHOLE_READ_CONTEXTS))
@pytest.mark.parametrize(
    ("eval_type_id", "status"),
    [
        ("AgentEvaluator", 503),
        ("CustomCodeEval", 503),
        ("CustomPromptEvaluator", 200),
    ],
)
def test_composite_whole_read_child_refuses_a_marked_session_or_nested_span(
    composite, adhoc, posted, eval_type_id, status
):
    from model_hub.models.evals_metric import EvalTemplate

    # A child that reads the contexts whole is refused when a posted session
    # or call context lists any column under content_unavailable, or a span
    # nested in a trace_context does. A prompt child is not refused by this
    # rule: the trace's own sides are full, and the per-path rule never reads
    # a session or call context.
    EvalTemplate.no_workspace_objects.filter(id=composite.child.id).update(
        config={**composite.child.config, "eval_type_id": eval_type_id}
    )
    response = composite.post(adhoc=adhoc, **_MARKED_WHOLE_READ_CONTEXTS[posted])
    assert response.status_code == status, response.data
    if status == 503:
        assert response.data["code"] == "trace_content_unsupported"
        composite.run_eval.assert_not_called()
    else:
        composite.run_eval.assert_called_once()


# --------------------------------------------------------------------------- #
# B4: eval playground, Trace / VoiceCall rows (trace_id + resolved mapping)
# --------------------------------------------------------------------------- #
@pytest.fixture
def trace_playground(auth_client, monkeypatch):
    from model_hub.views import separate_evals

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
    trace = SimpleNamespace(
        id=TRACE_ID,
        project_id=PROJECT_ID,
        name="trace",
        session_id=None,
        metadata={},
        tags=[],
        input="trace input",
        output="trace output",
        error=None,
        created_at=None,
    )

    reads: list[bool] = []

    def post(spans=None, *, error=None, **body):
        def read(_trace_id, _org, *, content=True):
            reads.append(content)
            # ``error`` is what the hydrating read raises; the metadata-only
            # read hydrates nothing.
            if error is not None and content:
                raise error
            return trace, list(spans or ())

        # Re-reads the trace's spans, with hydration when content is needed.
        monkeypatch.setattr(separate_evals, "_playground_trace_and_spans", read)
        reads.clear()
        run_eval.reset_mock()
        body = {"template_id": str(uuid.uuid4()), "model": "", **body}
        return auth_client.post(
            "/model-hub/eval-playground/",
            {**body, "trace_id": TRACE_ID},
            format="json",
        )

    return SimpleNamespace(post=post, run_eval=run_eval, reads=reads)


@pytest.mark.django_db
def test_eval_playground_trace_row_items_v1_full_content_is_evaluated(
    trace_playground, full
):
    child = replace(span(), id="span-2", parent_span_id=full.id)
    response = trace_playground.post([full, child], mapping={"input": FULL_INPUT})
    assert response.status_code == 200, response.data
    kwargs = trace_playground.run_eval.call_args
    assert kwargs.args[1] == {"input": FULL_INPUT}
    assert [s["id"] for s in kwargs.kwargs["trace_context"]["spans"]] == [
        full.id,
        "span-2",
    ]


@pytest.mark.django_db
def test_eval_playground_trace_row_with_an_unavailable_span_is_a_503(
    trace_playground, missing
):
    # The browser resolved spans.0.input from the trace detail: a preview.
    response = trace_playground.post([missing], mapping={"input": PREVIEW})
    assert response.status_code == 503, response.data
    assert response.data["code"] == "trace_content_unsupported"
    trace_playground.run_eval.assert_not_called()
    # The same values posted where TracingTestMode sends them (config.mapping).
    response = trace_playground.post([missing], config={"mapping": {"input": PREVIEW}})
    assert response.status_code == 503, response.data
    trace_playground.run_eval.assert_not_called()

    # The root's preview read through the detail's top level (``input``).
    response = trace_playground.post(
        [missing], mapping={"input": PREVIEW}, mapping_paths={"input": "input"}
    )
    assert response.status_code == 503, response.data
    trace_playground.run_eval.assert_not_called()

    # With no mapped value nothing reads span content: the trace's metadata
    # summary is evaluated as before.
    response = trace_playground.post([missing])
    assert response.status_code == 200, response.data
    trace_playground.run_eval.assert_called_once()


# The paths the browser resolved the mapped values from (rowPathWalker.js),
# against a trace whose root input is full and whose child input is only its
# stored preview (spans.N and observation_span.1 are that child).
_PATHS_READING_FULL_CONTENT = [
    {"q": "input"},
    {"q": "spans.0.input"},
    {"q": "spans.1.output"},
    {"q": "spans.1.input.mime_type"},
    {"q": "spans.1.name"},
    {"q": "observation_span.0.span_attributes.input.value"},
    {"q": "observation_span.1.output"},
]
_PATHS_READING_A_PREVIEW = [
    {"q": "spans.1.input"},
    {"q": "spans.1.input.messages.0.content"},
    {"q": "spans.1.span_attributes.input.value"},
    {"q": "observation_span.1.input"},
    {"q": "input", "a": "spans.1.input"},
]


def _path_ids(paths):
    return "+".join(paths.values())


@pytest.mark.django_db
@pytest.mark.parametrize("paths", _PATHS_READING_FULL_CONTENT, ids=_path_ids)
def test_eval_playground_trace_row_evaluates_mapped_full_content(
    trace_playground, full, missing, paths
):
    child = replace(missing, id="span-2", parent_span_id=full.id)
    mapping = dict.fromkeys(paths, "mapped value")
    response = trace_playground.post(
        [full, child], mapping=mapping, mapping_paths=paths
    )
    assert response.status_code == 200, response.data
    assert trace_playground.run_eval.call_args.args[1] == mapping


@pytest.mark.django_db
@pytest.mark.parametrize("paths", _PATHS_READING_A_PREVIEW, ids=_path_ids)
def test_eval_playground_trace_row_refuses_a_mapped_preview(
    trace_playground, full, missing, paths
):
    child = replace(missing, id="span-2", parent_span_id=full.id)
    response = trace_playground.post(
        [full, child], mapping=dict.fromkeys(paths, PREVIEW), mapping_paths=paths
    )
    assert response.status_code == 503, response.data
    assert response.data["code"] == "trace_content_unsupported"
    trace_playground.run_eval.assert_not_called()


# A whole span (or every span) mapped as one value is stringified with its
# input and output, so it reads every side of the span(s) it addresses.
_WHOLE_SPAN_PATHS = ["spans.0", "spans", "observation_span.1", "observation_span"]


@pytest.mark.django_db
@pytest.mark.parametrize("path", _WHOLE_SPAN_PATHS)
def test_eval_playground_trace_row_whole_span_mapping_reads_every_side(
    trace_playground, full, missing, path
):
    paths = {"q": path}
    # Root and child inputs only their stored previews: refused.
    child = replace(missing, id="span-2", parent_span_id=missing.id)
    response = trace_playground.post(
        [missing, child], mapping={"q": PREVIEW}, mapping_paths=paths
    )
    assert response.status_code == 503, response.data
    assert response.data["code"] == "trace_content_unsupported"
    trace_playground.run_eval.assert_not_called()
    assert trace_playground.reads == [True]

    # Every span full: evaluated.
    child = replace(full, id="span-2", parent_span_id=full.id)
    response = trace_playground.post(
        [full, child], mapping={"q": "mapped value"}, mapping_paths=paths
    )
    assert response.status_code == 200, response.data
    trace_playground.run_eval.assert_called_once()


@pytest.mark.django_db
def test_eval_playground_trace_row_whole_span_reads_only_the_span_it_names(
    trace_playground, full, missing
):
    # spans.0 is the full root; only the child (spans.1) is a preview.
    child = replace(missing, id="span-2", parent_span_id=full.id)
    response = trace_playground.post(
        [full, child], mapping={"q": "mapped value"}, mapping_paths={"q": "spans.0"}
    )
    assert response.status_code == 200, response.data
    response = trace_playground.post(
        [full, child], mapping={"q": PREVIEW}, mapping_paths={"q": "spans.1"}
    )
    assert response.status_code == 503, response.data


@pytest.mark.django_db
def test_eval_playground_trace_row_hydration_failure_is_not_swallowed(
    trace_playground,
):
    response = trace_playground.post(
        error=_not_yet_visible(), mapping={"input": "anything"}
    )
    assert response.status_code == 503, response.data
    assert response["Retry-After"] == "5"
    trace_playground.run_eval.assert_not_called()


@pytest.mark.django_db
def test_eval_playground_trace_row_reads_spans_whole_during_a_hydration_lag(
    trace_playground, full
):
    # No mapped value reads span content, but the recording gate needs every
    # span's attributes and metadata, so the spans are read whole: items not
    # visible yet answer 503 rather than a trace context checked without them.
    response = trace_playground.post([full], error=_not_yet_visible())
    assert response.status_code == 503, response.data
    assert response["Retry-After"] == "5"
    assert trace_playground.reads == [True]
    trace_playground.run_eval.assert_not_called()

    response = trace_playground.post(
        [full],
        error=_not_yet_visible(),
        mapping={"label": "trace"},
        mapping_paths={"label": "spans.0.name"},
    )
    assert response.status_code == 503, response.data
    assert trace_playground.reads == [True]

    # Without the lag, the same request answers with the whole trace context.
    response = trace_playground.post([full])
    assert response.status_code == 200, response.data
    assert trace_playground.reads == [True]
    context = trace_playground.run_eval.call_args.kwargs["trace_context"]
    assert [s["id"] for s in context["spans"]] == [full.id]


@pytest.mark.django_db
def test_playground_metadata_read_never_hydrates(
    monkeypatch, organization, workspace, full
):
    from model_hub.models.ai_model import AIModel
    from model_hub.views import separate_evals
    from tracer.models.project import Project

    # The playground reads only traces in the caller's own projects.
    Project.objects.create(
        id=PROJECT_ID,
        name="Playground trace project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )

    class _Lagging(FakeReader):
        # The hydrating read: items of an items_v1 span not visible yet.
        def list_by_trace(self, *_args, **_kwargs):
            raise _not_yet_visible()

    reader = _Lagging([full], newest_trace_project=PROJECT_ID, get_trace_row=None)
    monkeypatch.setattr(READER, lambda: reader)

    trace, spans = separate_evals._playground_trace_and_spans(
        TRACE_ID, organization, content=False
    )
    assert (str(trace.id), spans) == (TRACE_ID, [full])
    assert [call[0] for call in reader.calls] == [
        "newest_trace_project",
        "get_trace_row",
        "scalar_metrics_by_trace_ids",
    ]
    with pytest.raises(TrajectoryHydrationUnavailable):
        separate_evals._playground_trace_and_spans(TRACE_ID, organization)


# --------------------------------------------------------------------------- #
# B5: error feed previews, working-trace reel, member shims, topic corpora
# --------------------------------------------------------------------------- #
def test_feed_trace_preview_marks_a_missing_side_and_keeps_full_content(
    monkeypatch, full, missing
):
    from tracer.queries import feed

    def preview(root):
        monkeypatch.setattr(feed, "_get_root_span", lambda *_args: root)
        return feed._ch_trace_preview(TRACE_ID, PROJECT_ID)

    got = preview(full)
    assert (got.input, got.output) == (FULL_INPUT, OUTPUT)
    got = preview(span())
    assert (got.input, got.output) == (INLINE_INPUT, OUTPUT)
    got = preview(missing)
    # Shown, but never as if the preview were the input; the full output
    # side is unchanged.
    assert got.input == CSV_UNAVAILABLE_PREFIX + PREVIEW
    assert got.output == OUTPUT
    # An exact input attribute is still preferred.
    got = preview(replace(missing, attrs_string={"input.value": "exact attr"}))
    assert got.input == "exact attr"


def test_feed_member_shim_and_working_reel_mark_a_missing_side(
    monkeypatch, full, missing
):
    from tracer.queries import feed

    shim = feed._CHTraceShim(TRACE_ID, full)
    assert (shim.input, shim.output) == (FULL_INPUT, OUTPUT)
    shim = feed._CHTraceShim(TRACE_ID, missing)
    assert shim.input == CSV_UNAVAILABLE_PREFIX + PREVIEW
    assert feed._trace_input_str(shim) == CSV_UNAVAILABLE_PREFIX + PREVIEW
    assert shim.output == OUTPUT
    assert feed._CHTraceShim(TRACE_ID, None).input is None

    cluster = SimpleNamespace(success_trace_id=TRACE_ID, project_id=PROJECT_ID)
    clusters = MagicMock()
    clusters.filter.return_value = clusters
    clusters.first.return_value = cluster
    monkeypatch.setattr(feed, "_cluster_qs_for_access", lambda *_a, **_k: clusters)
    monkeypatch.setattr(feed, "_get_investigation_reports_batch", lambda *_a: {})

    def reel(root):
        monkeypatch.setattr(feed, "_get_root_span", lambda *_args: root)
        return [step["text"] for step in feed._fetch_success_trace_pass_reel("c1")]

    assert reel(full) == [FULL_INPUT, OUTPUT]
    assert reel(missing) == [CSV_UNAVAILABLE_PREFIX + PREVIEW, OUTPUT]


def test_feed_topic_corpora_skip_a_preview_with_a_logged_reason(
    monkeypatch, full, missing
):
    from tracer.queries import feed

    roots = {
        "t-full": full,
        "t-inline": span(),
        "t-gone": missing,
        "t-attr": replace(missing, attrs_string={"input.value": "exact attr"}),
    }
    monkeypatch.setattr(feed, "_get_root_spans_batch", lambda *_args: roots)

    with capture_logs() as logs:
        texts = feed._root_input_texts(list(roots), PROJECT_ID)

    # The preview never enters the corpora as the root's input.
    assert texts == {
        "t-full": FULL_INPUT,
        "t-inline": INLINE_INPUT,
        "t-attr": "exact attr",
    }
    (skipped,) = [
        log
        for log in logs
        if log["event"] == "feed_topic_input_skipped_content_unavailable"
    ]
    assert skipped["trace_ids"] == ["t-gone"]
    assert skipped["reason"] == "root input full content unavailable"


# --------------------------------------------------------------------------- #
# B6: cluster RCA text search outside a compacted scope
# --------------------------------------------------------------------------- #
def test_rca_dev_text_search_is_guarded_while_pointers_are_projected(monkeypatch):
    from tracer.services.clickhouse import cluster_rca_spans

    seen: list[str] = []

    def capture(query, params, **_kwargs):
        seen.append(query)
        return []

    monkeypatch.setattr(cluster_rca_spans, "_execute_read", capture)
    monkeypatch.setattr(cluster_rca_spans, "_execute_read_raising", capture)
    for state in TrajectoryReadState:
        seen.clear()
        guarded = state.projects_pointers
        # The item gate found no items in scope: the stored columns are the
        # content, so the dev predicates run.
        with pinned_read_state(state), trajectory_sql.pinned_compacted_scope(False):
            cluster_rca_spans.search_spans_in_traces(PROJECT_ID, [TRACE_ID], "needle")
            cluster_rca_spans.search_trace_ids(PROJECT_ID, [TRACE_ID], "needle")
        assert len(seen) == 2
        for sql in seen:
            assert "rca_traces" not in sql
            assert "positionCaseInsensitive(input, %(q)s) > 0" in sql
            # A compacted row the gate could not see fails the statement
            # instead of matching its preview (with the retryable marker when
            # it can be replica lag); NOT_READY keeps the dev SQL.
            assert (trajectory_sql.LOGICAL_CONTENT_UNAVAILABLE in sql) is guarded
            assert (trajectory_sql.LOGICAL_CONTENT_NOT_YET_VISIBLE in sql) is guarded
            assert ("payload_encoding" in sql) is guarded


def test_rca_dev_text_search_on_an_items_v1_row_is_a_typed_error(monkeypatch):
    from tracer.services.clickhouse import cluster_rca_spans

    class _Marker(Exception):
        code = trajectory_sql.THROW_IF_ERROR_CODE

    def compacted_row(query, params, **_kwargs):
        # What ClickHouse answers when the guard meets an items_v1 row.
        raise _Marker(
            "Code: 395. DB::Exception: "
            f"{trajectory_sql.LOGICAL_CONTENT_UNAVAILABLE}: while executing"
        )

    monkeypatch.setattr(cluster_rca_spans, "_execute_read_raising", compacted_row)
    with (
        pinned_read_state(TrajectoryReadState.READY),
        trajectory_sql.pinned_compacted_scope(False),
    ):
        for search in (
            cluster_rca_spans.search_spans_in_traces,
            cluster_rca_spans.search_trace_ids,
        ):
            with pytest.raises(TrajectoryHydrationUnavailable) as caught:
                search(PROJECT_ID, [TRACE_ID], "needle")
            assert caught.value.code == "logical_content_unavailable"

    # Any other failure keeps the dev read's behaviour: logged, and the page
    # reads as unread (None), not as no matches.
    def unreachable(query, params, **_kwargs):
        raise RuntimeError("Code: 210. Connection refused")

    monkeypatch.setattr(cluster_rca_spans, "_execute_read_raising", unreachable)
    with (
        pinned_read_state(TrajectoryReadState.READY),
        trajectory_sql.pinned_compacted_scope(False),
    ):
        assert cluster_rca_spans.search_trace_ids(PROJECT_ID, [TRACE_ID], "x") == (
            None,
            None,
        )


# --------------------------------------------------------------------------- #
# B7: session navigation never matches or orders by a missing message
# --------------------------------------------------------------------------- #
def _message_ref(text):
    return (text, PROJECT_ID, "items_v1", "{}", "scope", [], [], OLD)


def _hydrate_by_text(states):
    def hydrate(values, **_kwargs):
        texts = [trajectory_refs.ref_text(value) for value in values]
        return [trajectory_refs.SideText(text, states[text]) for text in texts]

    return hydrate


def test_navigation_marks_a_missing_message_unavailable_never_its_preview(
    monkeypatch,
):
    from tracer.services.clickhouse.v2.query_builders.session_list import (
        SESSION_MESSAGES_UNAVAILABLE_KEY,
    )
    from tracer.utils import session as session_utils

    monkeypatch.setattr(
        trajectory_refs,
        "hydrate_refs",
        _hydrate_by_text({"full text": CONTENT_HYDRATED, PREVIEW: CONTENT_MISSING}),
    )
    rows = [
        {"first_message": _message_ref("full text"), "last_message": "plain"},
        {"first_message": _message_ref(PREVIEW), "last_message": "plain"},
    ]
    deadline = SimpleNamespace(remaining_ms=lambda: 1000)
    with pinned_read_state(TrajectoryReadState.READY):
        assert session_utils._hydrate_navigation_messages(
            rows,
            object(),
            filters=[],
            sort_params=[{"column_id": "first_message", "direction": "asc"}],
            deadline=deadline,
        )
    assert rows[0] == {"first_message": "full text", "last_message": "plain"}
    assert rows[1]["first_message"] is None
    assert rows[1][SESSION_MESSAGES_UNAVAILABLE_KEY] == ["first_message"]


@pytest.mark.parametrize(
    ("op", "value"), [("contains", "needle"), ("not_contains", "absent")]
)
def test_navigation_filter_never_matches_an_unavailable_message(monkeypatch, op, value):
    from tracer.services.clickhouse.v2.query_builders import session_analytics
    from tracer.utils import session as session_utils

    monkeypatch.setattr(
        trajectory_refs,
        "hydrate_refs",
        _hydrate_by_text(
            {
                "needle one": CONTENT_HYDRATED,
                "needle two": CONTENT_HYDRATED,
                "needle in a preview": CONTENT_MISSING,
            }
        ),
    )

    class _Builder:
        def __init__(self, **_kwargs):
            pass

        def build_session_navigation_query(self, *, message_refs=True):
            assert message_refs
            return "SELECT 1", {}

    monkeypatch.setattr(session_analytics, "SessionAnalyticsQueryBuilderV2", _Builder)
    now = datetime.now(UTC)
    rows = [
        {
            "trace_session_id": session_id,
            "started_at": now,
            "ended_at": now,
            "trace_count": 1,
            "total_tokens": 1,
            "total_cost": 0.0,
            "first_message": _message_ref(text),
            "last_message": "last",
        }
        for session_id, text in (
            ("s1", "needle one"),
            ("s2", "needle two"),
            ("s3", "needle in a preview"),
        )
    ]
    service = MagicMock()
    service.execute_ch_query.return_value = SimpleNamespace(data=rows)
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.V2AnalyticsQueryService",
        lambda: service,
    )
    message_filter = {
        "column_id": "first_message",
        "filter_config": {
            "filter_type": "text",
            "filter_op": op,
            "filter_value": value,
        },
    }
    with pinned_read_state(TrajectoryReadState.READY):
        result = session_utils._try_session_navigation_ch(
            None,
            PROJECT_ID,
            "s2",
            {"filters": [message_filter], "sort_params": []},
        )
    # s3's message is only a preview: it is not matched, so s2 has no next.
    assert result == (None, "s1")


# --------------------------------------------------------------------------- #
# B11: a shared trace whose items are not readable yet is a retryable 503
# --------------------------------------------------------------------------- #
@pytest.mark.django_db
def test_shared_trace_hydration_failure_is_a_retryable_503_not_gone(
    monkeypatch, full, missing
):
    from rest_framework.test import APIRequestFactory

    from tracer.models.trace import Trace
    from tracer.utils import shared_trace_projection
    from tracer.views import shared_link

    monkeypatch.setattr(
        shared_link, "_get_shared_trace_project_id", lambda *_args: PROJECT_ID
    )
    monkeypatch.setattr(shared_trace_projection, "_policy_mode", lambda _pid: None)
    traces = MagicMock()
    traces.filter.return_value.first.return_value = None
    monkeypatch.setattr(Trace, "no_workspace_objects", traces)
    link = SimpleNamespace(
        id="link-1",
        resource_type="trace",
        resource_id=TRACE_ID,
        organization=None,
        workspace=None,
    )

    def resolve(reader):
        monkeypatch.setattr(READER, lambda: reader)
        return shared_link._resolve_resource(link)

    resolved = resolve(FakeReader([full]))
    root = resolved["observation_spans"][0]["observation_span"]
    assert FULL_MARK in json.dumps(root["input"])
    assert CONTENT_UNAVAILABLE_KEY not in root
    resolved = resolve(FakeReader([missing]))
    root = resolved["observation_spans"][0]["observation_span"]
    assert root[CONTENT_UNAVAILABLE_KEY] == ["input"]

    class _Lagging(FakeReader):
        def list_by_trace(self, *_args, **_kwargs):
            raise _not_yet_visible()

    monkeypatch.setattr(READER, lambda: _Lagging())
    monkeypatch.setattr(
        shared_link, "_check_shared_link_access", lambda _request, _token: (link, None)
    )
    response = shared_link.resolve_shared_link(
        APIRequestFactory().get("/tracer/shared/t/"), "t"
    )
    assert response.status_code == 503
    assert response["Retry-After"] == "5"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("error", "retry_after"),
    [
        (TrajectoryHydrationUnavailable("items_not_yet_visible"), "5"),
        (TrajectoryContentUnavailable("gone", span_ids=("s",), surface="x"), None),
    ],
    ids=["items_not_yet_visible", "content_unavailable"],
)
def test_shared_issue_trace_and_sidebar_answer_503_not_not_found(
    monkeypatch, error, retry_after
):
    from rest_framework.test import APIRequestFactory

    from tracer.models.shared_link import ResourceType
    from tracer.views import shared_link

    link = SimpleNamespace(
        id="link-1",
        resource_type=ResourceType.ERROR_FEED_ISSUE.value,
        resource_id="issue-1",
        organization=None,
        workspace=None,
    )
    monkeypatch.setattr(
        shared_link, "_check_shared_link_access", lambda _request, _token: (link, None)
    )

    def unreadable(*_args, **_kwargs):
        raise error

    # The issue's trace detail and its sidebar both read the trace's spans.
    monkeypatch.setattr(shared_link, "_resolve_shared_issue_trace", unreadable)
    monkeypatch.setattr(shared_link, "_shared_issue_scope", unreadable)
    factory = APIRequestFactory()
    trace_response = shared_link.resolve_shared_issue_trace(
        factory.get(f"/tracer/shared/t/traces/{TRACE_ID}/"), "t", TRACE_ID
    )
    sidebar_response = shared_link.SharedIssueSidebarView.as_view()(
        factory.get("/tracer/shared/t/sidebar/", {"trace_id": TRACE_ID}), token="t"
    )

    for response in (trace_response, sidebar_response):
        assert response.status_code == 503
        assert response.headers.get("Retry-After") == retry_after


@pytest.mark.django_db
def test_shared_issue_trace_answers_503_through_the_trace_detail_read(monkeypatch):
    """Through the real read: retrieve_trace_detail_ch raises
    TraceDetailReadUnavailable from the trajectory error, and the shared
    issue trace still answers that error's 503 with Retry-After, not 404."""
    from rest_framework.test import APIRequestFactory

    from tracer.models.shared_link import ResourceType
    from tracer.services.clickhouse.v2 import trace_detail_reads
    from tracer.views import shared_link

    link = SimpleNamespace(
        id="link-1",
        resource_type=ResourceType.ERROR_FEED_ISSUE.value,
        resource_id="issue-1",
        organization=None,
        workspace=None,
        created_by=None,
    )
    group = SimpleNamespace(project_id=PROJECT_ID)
    monkeypatch.setattr(
        shared_link, "_check_shared_link_access", lambda _request, _token: (link, None)
    )
    monkeypatch.setattr(
        shared_link, "_shared_issue_scope", lambda *_a: ("c-1", [PROJECT_ID], group)
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.query_service.V2AnalyticsQueryService",
        MagicMock,
    )
    read_state = Mock(
        side_effect=TrajectoryHydrationUnavailable("items_not_yet_visible")
    )
    monkeypatch.setattr(trace_detail_reads, "trajectory_read_state", read_state)

    response = shared_link.resolve_shared_issue_trace(
        APIRequestFactory().get(f"/tracer/shared/t/traces/{TRACE_ID}/"), "t", TRACE_ID
    )

    read_state.assert_called_once()
    assert response.status_code == 503
    assert response["Retry-After"] == "5"
