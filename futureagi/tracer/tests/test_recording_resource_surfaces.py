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
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import pytest
from django.core.cache import cache
from rest_framework import status

from model_hub.tests.test_eval_playground_call_recording_gate import (
    RECORDING_URL,
    evidence_execute_for,
)
from model_hub.utils.eval_playground_span_context import (
    span_for_run,
    trace_context_for_run,
)
from tracer.models.trace import Trace
from tracer.services import simulation_recordings
from tracer.services.clickhouse.v2 import trace_detail_reads
from tracer.services.clickhouse.v2.span_reader import CHSpanReader
from tracer.services.simulation_recordings import recording_resource_marks
from tracer.tests.test_recording_responses_tracer import _docs_row
from tracer.tests.test_recording_trace_detail_parity import (
    CONTROL,
    NO_RECORDINGS,
    RECORDINGS,
    RUN_TEST_ID_KEY,
    WITHOUT_CALLS,
    _assert_strict,
    _content,
    _context,
    _Fixture,
    _marked,
    _playground_span_context,
    _run,
    _span_detail_by_reference,
    _text,
    _url_count,
)
from tracer.tests.test_simulation_call_recordings import (
    CHILD_ATTRIBUTES,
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
    context.monkeypatch.setattr(span_views, "V2AnalyticsQueryService", lambda: object())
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
        detail = SimpleNamespace(spans=spans, evals=[], resource_json_by_span=resources)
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
            "tracer.services.clickhouse.v2.get_reader", lambda r=reader: nullcontext(r)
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


@pytest.mark.parametrize("surface", list(SURFACES))
def test_a_resource_mark_naming_a_run_without_recordings_is_served_in_strict_mode(
    surface: str,
    auth_client: Any,
    observe_project: Any,
    project: Any,
    project_version: Any,
    organization: Any,
    workspace: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixtures = _fixtures(organization, workspace)
    context = _context(
        auth_client,
        observe_project,
        project,
        project_version,
        monkeypatch,
        WITHOUT_CALLS,
        organization,
    )

    served = _serve(surface, context, organization, workspace, fixtures)

    # The control, with no mark, is served with its URLs; so every URL the
    # withheld fixtures lack was cut out by the gate.
    assert _url_count(served[CONTROL]) > 0
    # The mark on the span itself, and on a child span only.
    for name in (WITHHELD, WITHHELD_ON_CHILD):
        _assert_strict(f"{surface}.{name}", served[name])


@pytest.mark.parametrize("surface", list(SURFACES))
def test_a_resource_mark_naming_a_run_with_recordings_is_served_with_its_urls(
    surface: str,
    auth_client: Any,
    observe_project: Any,
    project: Any,
    project_version: Any,
    organization: Any,
    workspace: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixtures = _fixtures(organization, workspace)
    context = _context(
        auth_client,
        observe_project,
        project,
        project_version,
        monkeypatch,
        WITHOUT_CALLS,
        organization,
    )

    served = _serve(surface, context, organization, workspace, fixtures)

    baseline = _url_count(served[CONTROL])
    assert baseline > 0
    for name in (KEPT, KEPT_ON_CHILD):
        assert _url_count(served[name]) >= baseline, (surface, name)


# --- What only the resource arguments decide ----------------------------------


def _physical_detail_with_empty_evidence(
    context: Any, resources: dict[str, Any], calls: list[dict[str, Any]]
) -> dict[str, Any]:
    """The span detail of a root span by its physical reference, whose resource
    attributes are ``resources``, while the evidence read of its trace finds
    nothing: only the span's own resource marks can withhold it. The keyword
    arguments of each ``span_for_run`` call are appended to ``calls``."""
    context.monkeypatch.setattr(span_views, "V2AnalyticsQueryService", object)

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
    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", lambda: object())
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
