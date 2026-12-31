"""The detail surfaces read the simulation mark and run references a span holds
only in its resource attributes.

In an organization whose one run keeps no recordings and which has no call, a
trace whose only mark, with the run it names, sits in the resource attributes
of a span is served in strict mode (no URL at all) by each surface that serves
one span or one trace: the span detail by its bare id and by its physical
reference, the eval playground's span context and the shared trace link. The
same mark naming a run that keeps recordings serves the trace as it is read.
One case holds the mark on a child span only, so the span served links
nothing itself.

In an organization with no run at all, nothing but the rows of a trace can
start its evidence read. The eval playground's span context and the AI trace
explorer's span read, which serve one span of a trace, then ask one bounded
probe of the trace's key for a resource mark path, as the lists do: a trace
marked only in the resource attributes of another span is read and served
with no URL at all, an unmarked trace sends the probe alone and is served as
stored, and a probe that fails is answered as a failed read is (the playground
refuses the run with a 503 that may be retried; the explorer gives no span).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from django.core.cache import cache
from rest_framework import status

from model_hub.tests.test_eval_playground_call_recording_gate import (
    RECORDING_URL,
    _Reader,
    evidence_execute_for,
)
from model_hub.utils.eval_playground_span_context import (
    span_for_run,
    trace_context_for_run,
)
from model_hub.views import separate_evals as playground
from tracer.models.trace import Trace
from tracer.services import simulation_recordings
from tracer.services.read_deadlines import ReadDeadlineExceeded
from tracer.services.trajectdb import trace_detail_reads
from tracer.services.trajectdb.errors import (
    TrajectDbTimeoutError,
    TrajectDbUnavailableError,
)
from tracer.services.trajectdb.span_reader import TrajectDbSpanReader as CHSpanReader
from tracer.services.simulation_recordings import recording_resource_marks
from tracer.tests.test_recording_responses_tracer import _docs_row, _statement_kind
from tracer.tests.test_recording_trace_detail_parity import (
    CONTROL,
    JUDGE_RESULT,
    NO_RECORDINGS,
    RECORDINGS,
    RUN_TEST_ID_KEY,
    WITHOUT_CALLS,
    _Fixture,
    _assert_strict,
    _content,
    _context,
    _marked,
    _playground_span_context,
    _reader_span,
    _run,
    _span_detail_by_reference,
    _text,
    _url_count,
)
from tracer.tests.test_simulation_call_recordings import (
    CHILD_ATTRIBUTES,
    _assert_no_run,
    linked_attributes,
    span_row,
)
from tracer.views import observation_span as span_views
from tracer.views import shared_link

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

WITHHELD = "withheld"
KEPT = "kept"
WITHHELD_ON_CHILD = "withheld-on-child"
KEPT_ON_CHILD = "kept-on-child"
STORE_FAILURE = "the trace store is unavailable"


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


def _fixtures(organization: Any, workspace: Any) -> list[_Fixture]:
    """The fixtures of an organization with no call: it holds two runs, one
    that keeps no recordings and one that keeps them, and each fixture names
    one of them only in resource attributes."""
    unkept, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    kept, _ = _run(organization, workspace, RECORDINGS, calls=0)
    return [
        _Fixture(CONTROL, _content()),
        _Fixture(
            WITHHELD,
            _content(),
            resources=_marked({}, {RUN_TEST_ID_KEY: unkept.id}),
        ),
        _Fixture(
            KEPT,
            _content(),
            resources=_marked({}, {RUN_TEST_ID_KEY: kept.id}),
        ),
        _Fixture(
            WITHHELD_ON_CHILD,
            _content(),
            child=dict(CHILD_ATTRIBUTES),
            child_resources=_marked({}, {RUN_TEST_ID_KEY: unkept.id}),
        ),
        _Fixture(
            KEPT_ON_CHILD,
            _content(),
            child=dict(CHILD_ATTRIBUTES),
            child_resources=_marked({}, {RUN_TEST_ID_KEY: kept.id}),
        ),
    ]


# --- What each surface serves --------------------------------------------------


def _bare_span_detail(context: Any, fixtures: list[_Fixture]) -> dict[str, str]:
    """Each fixture's root span served by its bare id, the trace read whole:
    the resource marks come as the trace detail read holds them, by span id."""
    context.monkeypatch.setattr(span_views, "TraceViewQueryService", lambda: object())
    served: dict[str, str] = {}
    for fixture in fixtures:
        trace_id = str(uuid.uuid4())
        root = span_row(context.observe_project, fixture.attributes, trace_id=trace_id)
        root["metadata_json"] = json.dumps(fixture.metadata or {})
        spans = [root]
        resources: dict[str, str] = {}
        if marks := recording_resource_marks(fixture.resources):
            resources[root["id"]] = json.dumps(marks)
        if fixture.child is not None:
            child = span_row(
                context.observe_project,
                fixture.child,
                span_id="child",
                trace_id=trace_id,
                parent=root["id"],
            )
            spans.append(child)
            if marks := recording_resource_marks(fixture.child_resources):
                resources[child["id"]] = json.dumps(marks)
        detail = SimpleNamespace(
            spans=spans,
            evals=[],
            resource_json_by_span=resources,
            has_unserved_span_rows=False,
        )
        context.monkeypatch.setattr(
            trace_detail_reads, "read_span_detail", lambda _d=detail, **_k: _d
        )
        response = context.client.get(f"/tracer/observation-span/{root['id']}/")
        assert response.status_code == 200, response.data
        served[fixture.name] = _text(response.data["result"])
    return served


def _shared_trace(
    context: Any, organization: Any, workspace: Any, fixtures: list[_Fixture]
) -> dict[str, str]:
    """Each fixture's trace as its shared link resolves it: the spans come
    from the trace store with their resource attributes as a JSON string, and
    only the served dict of each is what the link shows."""
    context.monkeypatch.setattr(
        shared_link,
        "_get_shared_trace_project_id",
        lambda *_: str(context.observe_project.id),
    )
    # The evidence read of every stored row of the trace, run for each link,
    # is stood in as naming nothing: the rows served decide.
    context.monkeypatch.setattr(
        shared_link, "_shared_trace_version_evidence", lambda *_: ((), False)
    )
    context.monkeypatch.setattr(
        CHSpanReader, "to_django_dict", staticmethod(lambda span: span.served)
    )
    served: dict[str, str] = {}
    for fixture in fixtures:
        trace_id = str(uuid.uuid4())
        Trace.objects.create(
            id=trace_id, project=context.observe_project, name="call", **_docs_row()
        )
        root_id, child_id = uuid.uuid4().hex[:16], uuid.uuid4().hex[:16]
        rows = [
            SimpleNamespace(
                served={
                    "id": root_id,
                    "parent_span_id": None,
                    "name": "conversation",
                    "input": None,
                    "output": "customer-ended-call",
                    "metadata": fixture.metadata or {},
                    "span_attributes": dict(fixture.attributes),
                },
                resource_attrs=json.dumps(fixture.resources or {}),
            )
        ]
        if fixture.child is not None:
            rows.append(
                SimpleNamespace(
                    served={
                        "id": child_id,
                        "parent_span_id": root_id,
                        "name": "tts",
                        "input": "Hello",
                        "output": "audio",
                        "metadata": {},
                        "span_attributes": dict(fixture.child),
                    },
                    resource_attrs=json.dumps(fixture.child_resources or {}),
                )
            )
        reader = SimpleNamespace(list_by_trace=lambda *_a, _rows=rows, **_k: _rows)
        context.monkeypatch.setattr(
            "tracer.services.trajectdb.span_reader.get_reader", lambda r=reader: nullcontext(r)
        )
        link = SimpleNamespace(
            id=uuid.uuid4(),
            resource_type="trace",
            resource_id=trace_id,
            organization=organization,
            workspace=workspace,
        )
        data = shared_link._resolve_resource(link)
        assert data is not None
        served[fixture.name] = _text(data)
    return served


# The physical-reference and playground span cases below also reach their
# verdict from the evidence read of the trace, which holds the same resource
# marks, so they are end to end guards of the served result. What only the new
# resource arguments decide is pinned apart: the physical reference by its
# own test (the evidence read finds nothing, and the argument handed to
# ``span_for_run`` is read), the playground's trace context by a direct call.
SURFACES: dict[str, str] = {
    "bare_span_detail": "bare",
    "physical_span_detail": "physical",
    "playground_span_context": "playground",
    "shared_trace": "shared",
}


def _serve(
    surface: str,
    context: Any,
    organization: Any,
    workspace: Any,
    fixtures: list[_Fixture],
) -> dict[str, str]:
    runners: dict[str, Callable[[], dict[str, str]]] = {
        "bare": lambda: _bare_span_detail(context, fixtures),
        "physical": lambda: _span_detail_by_reference(context, fixtures),
        "playground": lambda: _playground_span_context(context, fixtures),
        "shared": lambda: _shared_trace(context, organization, workspace, fixtures),
    }
    return runners[SURFACES[surface]]()


# --- What only the resource arguments decide ----------------------------------


def _physical_detail_with_empty_evidence(
    context: Any, resources: dict[str, Any], calls: list[dict[str, Any]]
) -> dict[str, Any]:
    """The span detail of a root span by its physical reference, whose resource
    attributes are ``resources``, while the evidence read of its trace finds
    nothing: only the span's own resource marks can withhold it. The keyword
    arguments of each ``span_for_run`` call are appended to ``calls``."""
    context.monkeypatch.setattr(span_views, "TraceViewQueryService", object)

    # Wraps the module's own function, not the view's attribute, which an
    # earlier call of this helper in the same test has already replaced.
    def recording(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return span_for_run(*args, **kwargs)

    context.monkeypatch.setattr(span_views, "span_for_run", recording)
    row = span_row(context.observe_project, _content())
    row["metadata_json"] = "{}"
    row["resource_attrs"] = json.dumps(resources)
    trace_id = row["trace_id"]
    # The one row of the trace names nothing: no mark, no link.
    context.monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({trace_id: [(_content(), "{}", "{}")]}),
    )
    context.monkeypatch.setattr(
        span_views, "read_physical_span_detail", lambda **_kwargs: row
    )
    response = context.client.get(
        f"/tracer/observation-span/{row['id']}/",
        {
            "project_id": str(context.observe_project.id),
            "trace_id": trace_id,
            "start_hour": row["start_hour"].isoformat(),
            "observation_type": row["observation_type"],
            "service_name": row["service_name"],
            "expected_start_time": row["start_time"].isoformat(),
            "expected_version": row["_version"],
        },
    )
    assert response.status_code == 200, response.data
    return response.data["result"]


def test_a_physical_span_detail_is_withheld_by_its_own_resource_marks_alone(
    auth_client: Any,
    observe_project: Any,
    project: Any,
    project_version: Any,
    organization: Any,
    workspace: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unkept, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    kept, _ = _run(organization, workspace, RECORDINGS, calls=0)
    context = _context(
        auth_client,
        observe_project,
        project,
        project_version,
        monkeypatch,
        WITHOUT_CALLS,
        organization,
    )
    withheld_resources = _marked({}, {RUN_TEST_ID_KEY: unkept.id})
    kept_resources = _marked({}, {RUN_TEST_ID_KEY: kept.id})

    withheld_calls: list[dict[str, Any]] = []
    withheld = _physical_detail_with_empty_evidence(
        context, withheld_resources, withheld_calls
    )
    kept_calls: list[dict[str, Any]] = []
    served = _physical_detail_with_empty_evidence(context, kept_resources, kept_calls)

    # The evidence read names nothing, so the resource marks handed to the
    # gate are all that withholds the span.
    assert [call["span_resource"] for call in withheld_calls] == [
        recording_resource_marks(withheld_resources)
    ]
    _assert_strict("physical.withheld", _text(withheld))
    assert [call["span_resource"] for call in kept_calls] == [
        recording_resource_marks(kept_resources)
    ]
    assert _url_count(_text(served)) > 0


def test_a_trace_context_is_withheld_by_the_resource_marks_of_its_spans(
    organization: Any, workspace: Any
) -> None:
    served: dict[str, str] = {}
    for fixture in _fixtures(organization, workspace):
        spans = [
            SimpleNamespace(
                span_attributes=dict(fixture.attributes),
                metadata=fixture.metadata or {},
                resource_attributes=dict(fixture.resources or {}),
            )
        ]
        if fixture.child is not None:
            spans.append(
                SimpleNamespace(
                    span_attributes=dict(fixture.child),
                    metadata={},
                    resource_attributes=dict(fixture.child_resources or {}),
                )
            )
        trace_context = {
            "metadata": {},
            "input": "https://docs.example.test/page",
            "output": "https://recordings.example.test/call.wav",
        }
        result = trace_context_for_run(trace_context, spans, organization)
        served[fixture.name] = _text(result)

    assert _url_count(served[CONTROL]) > 0
    for name in (WITHHELD, WITHHELD_ON_CHILD):
        _assert_strict(f"trace_context.{name}", served[name])
    for name in (KEPT, KEPT_ON_CHILD):
        assert _url_count(served[name]) >= _url_count(served[CONTROL]), name


# --- An organization with no run: the resource mark probe ------------------------


def _statements_of(
    monkeypatch: pytest.MonkeyPatch,
    spans_by_trace: dict[str, list[tuple[Any, Any, Any]]],
    failure: Exception | None = None,
) -> list[str]:
    """Stand in for the evidence executor over ``spans_by_trace``
    (``evidence_execute_for``). Returns the list the kind of each statement
    sent is appended to; with ``failure``, every statement raises it."""
    sent: list[str] = []
    answer = evidence_execute_for(spans_by_trace)

    def execute(sql: str, params: Any, settings: Any, timeout_ms: int) -> Any:
        sent.append(_statement_kind(sql))
        if failure is not None:
            raise failure
        return answer(sql, params, settings, timeout_ms)

    monkeypatch.setattr(simulation_recordings, "evidence_execute", execute)
    return sent


def _other_span_resources(marked: bool) -> dict[str, Any]:
    """The resource attributes of the other span of the trace: the origin mark
    with a run reference that names no run of the organization, or nothing."""
    return _marked({}, {RUN_TEST_ID_KEY: uuid.uuid4()}) if marked else {}


def _playground_run_in_trace(
    client: Any,
    project: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    other_resources: dict[str, Any],
    failure: Exception | None = None,
) -> tuple[Any, Mock, list[str]]:
    """An eval playground run on a voice span that names nothing, whose trace
    holds one more span with ``other_resources`` as its resource attributes:
    the response, the judge, and the kind of each evidence statement sent."""
    template = SimpleNamespace(config={}, model=None)
    monkeypatch.setattr(
        playground, "_get_accessible_eval_template", lambda *_a, **_k: template
    )
    monkeypatch.setattr(
        "tfc.ee_gates.turing_oss_gate_for_template", lambda *_args: None
    )
    monkeypatch.setattr(
        playground, "_chspan_to_eval_playground_view", lambda span: span
    )
    judge = Mock(return_value=dict(JUDGE_RESULT))
    monkeypatch.setattr(playground, "run_eval_func", judge)
    trace_id = str(uuid.uuid4())
    span = _reader_span(project, _content(), None, trace_id, "conversation")
    other = _reader_span(
        project,
        dict(CHILD_ATTRIBUTES),
        None,
        trace_id,
        "tts",
        resources=other_resources,
    )
    trace_spans = [span, other]
    monkeypatch.setattr(
        "tracer.services.trajectdb.span_reader.get_reader",
        lambda: _Reader(span, trace_spans),
    )
    sent = _statements_of(
        monkeypatch,
        {
            trace_id: [
                (item.span_attributes, item.metadata, item.resource_attributes)
                for item in trace_spans
            ]
        },
        failure,
    )
    response = client.post(
        "/model-hub/eval-playground/",
        {
            "template_id": str(uuid.uuid4()),
            "call_id": None,
            "run_test_id": None,
            "model": "",
            "config": {"data_injection": {"call_context": True}},
            "span_id": span.id,
        },
        format="json",
    )
    return response, judge, sent


def _playground_span_context_in_trace(
    client: Any,
    project: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    other_resources: dict[str, Any],
) -> tuple[Any, list[str]]:
    """The span context ``_playground_run_in_trace`` hands the judge, and the
    kind of each evidence statement sent."""
    response, judge, sent = _playground_run_in_trace(
        client, project, monkeypatch, other_resources=other_resources
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    judge.assert_called_once()
    return judge.call_args.kwargs["span_context"], sent


def test_the_playground_reads_a_trace_marked_only_in_another_spans_resources(
    auth_client: Any,
    observe_project: Any,
    organization: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _assert_no_run(organization)

    withheld, withheld_sent = _playground_span_context_in_trace(
        auth_client,
        observe_project,
        monkeypatch,
        other_resources=_other_span_resources(True),
    )
    served, served_sent = _playground_span_context_in_trace(
        auth_client,
        observe_project,
        monkeypatch,
        other_resources=_other_span_resources(False),
    )

    # The probe finds the mark, so the trace is read and the span handed over
    # with no URL at all.
    # What earlier states of the spans named is read beside each answer.
    assert withheld_sent == [
        "resource_mark",
        "provenance",
        "probe",
        "evidence",
        "provenance",
    ]
    assert withheld is not None
    assert "recording_url" not in withheld
    _assert_strict("playground.withheld", _text(withheld))
    # The unmarked twin: the probe alone, and the span as stored.
    assert served_sent == ["resource_mark", "provenance"]
    assert served["recording_url"] == RECORDING_URL


def _assert_refused(response: Any, judge: Mock) -> None:
    """No judge ran, and the reply holds no recording and no server text."""
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, response.data
    judge.assert_not_called()
    assert RECORDING_URL not in _text(response.data)
    assert "span_limit_exceeded" not in _text(response.data)
    assert STORE_FAILURE not in _text(response.data)


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError(STORE_FAILURE),
        TrajectDbUnavailableError(STORE_FAILURE, status=503),
        TrajectDbTimeoutError(STORE_FAILURE),
        ReadDeadlineExceeded(STORE_FAILURE),
    ],
    ids=["broken", "unavailable", "server-timeout", "deadline"],
)
def test_the_playground_hands_no_span_context_where_the_resource_mark_probe_fails(
    auth_client: Any,
    observe_project: Any,
    organization: Any,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
) -> None:
    _assert_no_run(organization)

    response, judge, sent = _playground_run_in_trace(
        auth_client,
        observe_project,
        monkeypatch,
        other_resources=_other_span_resources(True),
        failure=failure,
    )

    assert sent == ["resource_mark"]
    _assert_refused(response, judge)
    assert response.data["code"] == "service_unavailable"
    assert (
        response.data["message"]
        == "Trace data is temporarily unavailable. Please retry."
    )
    assert int(response.headers["Retry-After"]) > 0


def test_the_playground_offers_no_retry_where_the_trace_holds_no_answer(
    auth_client: Any,
    observe_project: Any,
    organization: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The evidence read completes and decides nothing of the trace.
    _assert_no_run(organization)
    monkeypatch.setattr(
        simulation_recordings,
        "read_trace_evidence",
        lambda *_args, **_kwargs: simulation_recordings.TraceEvidence(),
    )

    response, judge, sent = _playground_run_in_trace(
        auth_client,
        observe_project,
        monkeypatch,
        other_resources=_other_span_resources(True),
    )

    assert sent == ["resource_mark", "provenance"]
    _assert_refused(response, judge)
    assert response.data["code"] == "trace_content_unsupported"
    assert "Retry-After" not in response.headers


def _explorer_row(span_id: str, trace_id: str) -> dict[str, Any]:
    """A root span as the trace store's reader maps it (``to_django_dict``):
    a voice call's attributes with its recordings and an ordinary URL, and an
    input quoting the recording."""
    return {
        "id": span_id,
        "trace": trace_id,
        "name": "conversation",
        "observation_type": "conversation",
        "input": f"Listen at {RECORDING_URL} for details",
        "output": None,
        "status": "OK",
        "status_message": None,
        "model": None,
        "provider": "vapi",
        "start_time": None,
        "end_time": None,
        "latency_ms": None,
        "cost": None,
        "prompt_tokens": None,
        "completion_tokens": None,
        "total_tokens": None,
        "metadata": {},
        "tags": [],
        "parent_span_id": None,
        "span_attributes": _content(),
    }


def _explorer_span_in_trace(
    organization: Any,
    workspace: Any,
    project: Any,
    monkeypatch: pytest.MonkeyPatch,
    *,
    other_resources: dict[str, Any],
    failure: Exception | None = None,
) -> tuple[Callable[..., Any], list[str]]:
    """``fetch(raise_unavailable=False)``, the span the AI trace explorer
    serves for a root span that names nothing (``None`` where it serves
    none), whose trace holds one more span with ``other_resources`` as its
    resource attributes; and the kind of each evidence statement sent."""
    from ai_tools.tools.web.trace_explorer import _fetch_full_span
    from tfc.middleware.workspace_context import workspace_context

    trace_id = str(uuid.uuid4())
    span_id = uuid.uuid4().hex[:16]
    stored = SimpleNamespace(
        project_id=str(project.id), trace_id=trace_id, resource_attrs="{}"
    )
    reader = SimpleNamespace(get=lambda *_args, **_kwargs: stored)
    monkeypatch.setattr(
        "tracer.services.trajectdb.span_reader.get_reader", lambda: nullcontext(reader)
    )
    monkeypatch.setattr(
        CHSpanReader,
        "to_django_dict",
        staticmethod(lambda _span: _explorer_row(span_id, trace_id)),
    )
    sent = _statements_of(
        monkeypatch,
        {
            trace_id: [
                (_content(), "{}", "{}"),
                (dict(CHILD_ATTRIBUTES), "{}", json.dumps(other_resources)),
            ]
        },
        failure,
    )

    def fetch(raise_unavailable: bool = False) -> Any:
        with workspace_context(workspace, organization=organization):
            return _fetch_full_span(span_id, raise_unavailable=raise_unavailable)

    return fetch, sent


def test_the_explorer_reads_a_trace_marked_only_in_another_spans_resources(
    observe_project: Any,
    organization: Any,
    workspace: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _assert_no_run(organization)

    fetch, sent = _explorer_span_in_trace(
        organization,
        workspace,
        observe_project,
        monkeypatch,
        other_resources=_other_span_resources(True),
    )
    withheld = fetch()

    assert sent == ["probe", "evidence", "provenance"]
    assert withheld is not None
    assert withheld["span_attributes"]["call.status"] == "ended"
    _assert_strict("explorer.withheld", _text(withheld))

    # The unmarked twin: unconditional trace-evidence probe + read, and the span as stored.
    fetch, sent = _explorer_span_in_trace(
        organization,
        workspace,
        observe_project,
        monkeypatch,
        other_resources=_other_span_resources(False),
    )
    served = fetch()

    assert sent == ["probe", "evidence", "provenance"]
    assert served is not None
    assert served["span_attributes"]["recording_url"] == RECORDING_URL
    assert RECORDING_URL in served["input"]


def test_the_explorer_serves_no_span_where_the_resource_mark_probe_fails(
    observe_project: Any,
    organization: Any,
    workspace: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ai_tools.tools.web.trace_explorer import SpanReadUnavailable

    _assert_no_run(organization)

    fetch, sent = _explorer_span_in_trace(
        organization,
        workspace,
        observe_project,
        monkeypatch,
        other_resources=_other_span_resources(True),
        failure=RuntimeError("the trace store is unavailable"),
    )

    assert fetch() is None
    with pytest.raises(SpanReadUnavailable):
        fetch(raise_unavailable=True)
    assert sent == ["probe", "probe"]


# --- The span gate -----------------------------------------------------------


def test_span_for_run_reads_the_resource_marks_of_the_span_it_is_given(
    organization: Any, workspace: Any
) -> None:
    unkept, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    kept, _ = _run(organization, workspace, RECORDINGS, calls=0)
    span = {"id": "s", "span_attributes": _content(), "metadata": {}}

    def marks(run: Any) -> dict[str, Any] | None:
        return recording_resource_marks(_marked({}, {RUN_TEST_ID_KEY: run.id}))

    # With no resource marks the span names nothing.
    assert span_for_run(span, organization) is span
    assert span_for_run(span, organization, span_resource=marks(kept)) is span
    served = span_for_run(span, organization, span_resource=marks(unkept))
    _assert_strict("span", _text(served))
    assert "resource_marks" not in served


def test_span_for_run_reads_the_resource_marks_of_the_trace_spans_it_is_given(
    organization: Any, workspace: Any
) -> None:
    unkept, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    marks = recording_resource_marks(_marked({}, {RUN_TEST_ID_KEY: unkept.id}))
    span = {"id": "s", "span_attributes": _content(), "metadata": {}}
    child = {
        "id": "child",
        "span_attributes": dict(CHILD_ATTRIBUTES),
        "metadata": {},
        "resource_marks": marks,
    }

    served = span_for_run(span, organization, trace_spans=[child])

    _assert_strict("span", _text(served))
    assert "resource_marks" not in served


# --- The voice call detail ---------------------------------------------------


@pytest.fixture
def resource_voice_detail(
    auth_client: Any, observe_project: Any, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., dict[str, Any]]:
    """GET the voice call detail of a call one span of which (the root, its
    child, or another parentless span of the trace) holds ``resources`` as
    the mark and run fields of its resource attributes, as the detail read
    carries them beside the spans. The provider log names a provider call id
    no call holds, and no span links a call."""
    monkeypatch.setattr("tracer.views.trace.TraceViewQueryService", lambda: object())
    monkeypatch.setattr(
        "tracer.views.trace.ObservabilityService.process_raw_logs",
        lambda *_args, **_kwargs: {
            "call_id": "provider-call",
            "recording_url": RECORDING_URL,
        },
    )

    def get(resources: dict[str, Any], *, holder: str = "root") -> dict[str, Any]:
        trace_id = str(uuid.uuid4())
        root = span_row(
            observe_project, linked_attributes(None), span_id="root", trace_id=trace_id
        )
        child = span_row(
            observe_project,
            dict(CHILD_ATTRIBUTES),
            span_id="child",
            trace_id=trace_id,
            parent="root",
        )
        child["observation_type"] = "tts"
        # A parentless span that is not the conversation root.
        other = span_row(observe_project, {}, span_id="other", trace_id=trace_id)
        other["observation_type"] = "llm"
        detail = trace_detail_reads.TraceDetailRead(
            project_id=str(observe_project.id),
            spans=(root, child, other),
            eval_config_ids=(),
            evals=(),
            annotations=(),
            query_count=3,
            elapsed_ms=1.0,
            resource_json_by_span={holder: json.dumps(resources)},
        )
        monkeypatch.setattr(
            "tracer.views.trace.read_trace_detail", lambda **_kwargs: detail
        )
        response = auth_client.get(
            "/tracer/trace/voice_call_detail/", {"trace_id": trace_id}
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        return response.json()["result"]

    return get


@pytest.mark.django_db
@pytest.mark.parametrize("holder", ["root", "child", "other"])
def test_voice_call_detail_reads_marks_held_in_resource_attributes(
    resource_voice_detail: Callable[..., dict[str, Any]],
    organization: Any,
    workspace: Any,
    holder: str,
) -> None:
    unkept, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    kept, _ = _run(organization, workspace, RECORDINGS, calls=0)

    # A run that keeps no recordings, named only in resource attributes and
    # with no call linked: served with no URL at all.
    withheld = resource_voice_detail(
        _marked({}, {RUN_TEST_ID_KEY: unkept.id}), holder=holder
    )
    assert "://" not in json.dumps(withheld, default=str)
    assert withheld["recording_available"] is False

    # The same for a run that keeps its recordings: served with them.
    served = resource_voice_detail(
        _marked({}, {RUN_TEST_ID_KEY: kept.id}), holder=holder
    )
    assert served["recording_available"] is True
    assert served["recording_url"] == RECORDING_URL
