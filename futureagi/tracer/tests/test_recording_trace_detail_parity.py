"""Compare each surface's recording verdict on a small trace with the trace detail's.

The trace detail reads every span of a trace (at most its own content bound)
and builds one ``PageRecordingGate`` from them, so for a trace of a few spans
its verdict is the reference. Except for the listed divergence below, each
surface's verdict on a fixture (its URLs against those of a control that names
no call, no mark and no provider call id, on the same surface) equals the
trace detail's.

The trace detail is read through the stand-in its own tests use: the spans of
the fixture's trace are handed to the view as the trace read returns them, so
the gate on the request thread is the one that runs.

A fixture sits on a page row or in an organization with a call. A link or
mark held only by a span off the page of an organization with no call is not
compared. The trace detail reads resource marks and run references beside
each span, not as served content. They are compared too, except for the one
listed resource-only fixture in an organization with no call: only the trace
detail's strict-mode verdict is required there.

Every withheld row is served in strict mode: no ``://`` anywhere in it, and no
URL under any recording-named key.
"""

from __future__ import annotations

import csv
import io
import json
import re
import uuid
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from django.core.cache import cache
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.tests.test_eval_playground_call_recording_gate import (
    _Reader,
    evidence_execute_for,
)
from model_hub.views import separate_evals as playground
from simulate.models.test_execution import CallExecution
from simulate.tests.test_call_recording_read_paths import _own, _voice_run
from tracer.models.trace import Trace
from tracer.services import simulation_recordings
from tracer.services.clickhouse.v2 import trace_detail_reads
from tracer.services.clickhouse.v2.trace_detail_reads import TraceDetailRead
from tracer.services.simulation_visibility import (
    RESOURCE_MARK_KEY,
    SIMULATION_FILTER_INCLUDE,
    SIMULATION_MARK_KEY,
    SIMULATION_ORIGIN_VALUE,
    SIMULATION_RUN_ID_KEY,
)
from tracer.tests.test_recording_responses_tracer import (
    DOCS_URL,
    _trace_rows,
    _with_docs,
)
from tracer.tests.test_simulation_call_recordings import (
    CHILD_ATTRIBUTES,
    _trace_row,
    linked_attributes,
    linked_call,
    span_row,
)
from tracer.tests.test_simulation_call_recordings_lists import (
    _provider_call,
    _Seeded,
    provider_call_attributes,
    run_trace_list,
    span_rows,
    trace_export,
    trace_list,
    voice_export,
    voice_list,
)
from tracer.views import observation_span as span_views

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

CONTROL = "control"
WITH_CALLS = "org-with-calls"
WITHOUT_CALLS = "org-without-calls"
UNKNOWN_ORGANIZATION = "org-unknown"
# In an organization with no call, the lists' evidence trigger reads no span
# resources, so a mark held only there does not start the read. This is tracked
# separately; the trace detail's own verdict is still asserted.
KNOWN_DIVERGENCES = {f"{WITHOUT_CALLS}.resource-run-without-recordings"}
KEEP = "KEEP"
WITHHOLD = "WITHHOLD"
# The level of a run that keeps no recordings, and of one that keeps them.
NO_RECORDINGS = "traces"
RECORDINGS = "full"
# A run reference by its run test; ``SIMULATION_RUN_ID_KEY`` names the run
# itself (a hosted harness run, or else the test execution).
RUN_TEST_ID_KEY = "fi.simulation.run_test_id"
# The provider call id field a provider call id fixture's call holds.
PROVIDER_ID_FIELD = "customer_call_id"
# A URL as served in JSON or CSV text: a scheme, "://", then every character
# up to the first space, quote, backslash or angle bracket.
URL_PATTERN: re.Pattern[str] = re.compile(
    r"[A-Za-z][A-Za-z0-9+.-]*://[^\s\x22\x27\\<>]+"
)
# What the stand-in judge of the playground answers.
JUDGE_RESULT: dict[str, Any] = {
    "output": "Passed",
    "reason": "model-free capture",
    "model": "",
    "metadata": {},
    "output_type": "Pass/Fail",
    "log_id": None,
}


@dataclass(frozen=True)
class _Fixture:
    """A trace with the given attributes, metadata and resources on its root,
    and one child span holding ``child`` and ``child_resources`` where given."""

    name: str
    attributes: dict[str, Any]
    metadata: dict[str, Any] | None = None
    child: dict[str, Any] | None = None
    resources: dict[str, Any] | None = None
    child_resources: dict[str, Any] | None = None


@dataclass(frozen=True)
class _Context:
    """What a surface's requests need: the signed-in client, the projects the
    fixtures are seeded into, and the test's monkeypatch."""

    client: Any
    observe_project: Any
    project: Any
    project_version: Any
    monkeypatch: pytest.MonkeyPatch


# --- Fixtures -----------------------------------------------------------------


def _content(extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """A pulled voice call's attributes, its recordings and an ordinary URL
    among them, with ``extra``; no link unless ``extra`` holds one."""
    return {**_with_docs(linked_attributes(None)), **(extra or {})}


def _linking(call_id: object) -> dict[str, Any]:
    """``_content`` linked to ``call_id``."""
    return _content({SIMULATION_MARK_KEY: str(call_id)})


def _provider_content(provider_call_id: str) -> dict[str, Any]:
    """``_content`` whose raw provider log names ``provider_call_id``, with no
    link."""
    return _with_docs(provider_call_attributes(provider_call_id))


def _marked(
    attributes: dict[str, Any], references: dict[str, object] | None = None
) -> dict[str, Any]:
    """``attributes`` with the origin mark and the run references given."""
    marked = {**attributes, RESOURCE_MARK_KEY: SIMULATION_ORIGIN_VALUE}
    for key, value in (references or {}).items():
        marked[key] = str(value)
    return marked


def _run(
    organization: Any, workspace: Any, level: str | None, calls: int = 1
) -> tuple[Any, Any]:
    """A run test owned at ``level`` (owned by no environment for ``None``),
    with ``calls`` calls, and its test execution."""
    run_test, execution, _ = _voice_run(organization, workspace, calls=calls)
    _own(run_test, level, organization, workspace)
    return run_test, execution


def _other_organization_call(user: Any) -> Any:
    """A call of another organization, of a run that keeps no recordings."""
    suffix = uuid.uuid4().hex[:8]
    other = Organization.objects.create(name=f"Other Org {suffix}")
    other_workspace = Workspace.objects.create(
        name=f"Other Workspace {suffix}",
        organization=other,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    return linked_call(other, other_workspace, NO_RECORDINGS)


def _with_calls(organization: Any, workspace: Any, user: Any) -> list[_Fixture]:
    """The fixtures of an organization with calls (no two name the same call).

    ``mark-only`` and ``run-reference-without-recordings`` carry the origin
    mark, match no call and name no run that keeps recordings. The last two
    link a call that keeps recordings beside a run reference to a run of the
    organization that keeps none: by its run test, and by its test execution,
    as the hosted runner names its run.
    """
    without = linked_call(organization, workspace, NO_RECORDINGS)
    kept = linked_call(organization, workspace, RECORDINGS)
    unowned = linked_call(organization, workspace, None)
    other = _other_organization_call(user)
    in_metadata = linked_call(organization, workspace, NO_RECORDINGS)
    on_child = linked_call(organization, workspace, NO_RECORDINGS)
    marked_call = linked_call(organization, workspace, RECORDINGS)
    beside_run = linked_call(organization, workspace, RECORDINGS)
    beside_execution = linked_call(organization, workspace, RECORDINGS)
    provider_without = _provider_call(
        organization, workspace, NO_RECORDINGS, PROVIDER_ID_FIELD
    )
    provider_kept = _provider_call(
        organization, workspace, RECORDINGS, PROVIDER_ID_FIELD
    )
    kept_run, _ = _run(organization, workspace, RECORDINGS)
    unkept_run, unkept_execution = _run(organization, workspace, NO_RECORDINGS)
    _, unowned_execution = _run(organization, workspace, None)
    return [
        _Fixture(CONTROL, _content()),
        _Fixture("resource-mark-only", _content(), resources=_marked({})),
        _Fixture(
            "resource-run-without-recordings",
            _content(),
            resources=_marked({}, {SIMULATION_RUN_ID_KEY: unkept_execution.id}),
        ),
        _Fixture(
            "resource-run-without-recordings-on-child",
            _content(),
            child=dict(CHILD_ATTRIBUTES),
            child_resources=_marked({}, {SIMULATION_RUN_ID_KEY: unkept_execution.id}),
        ),
        _Fixture(
            "resource-run-with-recordings",
            _content(),
            resources=_marked({}, {RUN_TEST_ID_KEY: kept_run.id}),
        ),
        _Fixture("call-without-recordings", _linking(without.id)),
        _Fixture("call-with-recordings", _linking(kept.id)),
        _Fixture("call-of-unowned-run", _linking(unowned.id)),
        _Fixture("call-id-of-no-call", _linking(uuid.uuid4())),
        _Fixture("call-of-other-organization", _linking(other.id)),
        _Fixture("link-not-a-call-id", _linking("not-a-call-id")),
        _Fixture(
            "call-in-span-metadata",
            _content(),
            metadata={"call_execution_id": str(in_metadata.id)},
        ),
        _Fixture(
            "call-on-child-span",
            _content(),
            child={**CHILD_ATTRIBUTES, SIMULATION_MARK_KEY: str(on_child.id)},
        ),
        _Fixture(
            "provider-id-without-recordings",
            _provider_content(provider_without),
        ),
        _Fixture("provider-id-with-recordings", _provider_content(provider_kept)),
        _Fixture(
            "provider-id-of-no-call",
            _provider_content(f"provider-{uuid.uuid4().hex}"),
        ),
        _Fixture(
            "mark-with-call-with-recordings",
            _marked(_linking(marked_call.id)),
        ),
        _Fixture(
            "run-reference-with-recordings",
            _marked(_content(), {RUN_TEST_ID_KEY: kept_run.id}),
        ),
        _Fixture(
            "execution-reference-of-unowned-run",
            _marked(_content(), {SIMULATION_RUN_ID_KEY: unowned_execution.id}),
        ),
        _Fixture("mark-only", _marked(_content())),
        _Fixture(
            "run-reference-without-recordings",
            _marked(_content(), {RUN_TEST_ID_KEY: unkept_run.id}),
        ),
        _Fixture(
            "call-beside-run-without-recordings",
            _marked(_linking(beside_run.id), {RUN_TEST_ID_KEY: unkept_run.id}),
        ),
        _Fixture(
            "call-beside-execution-without-recordings",
            _marked(
                _linking(beside_execution.id),
                {SIMULATION_RUN_ID_KEY: unkept_execution.id},
            ),
        ),
    ]


def _without_calls(organization: Any, workspace: Any, user: Any) -> list[_Fixture]:
    """The fixtures of an organization with no simulation call: its one run,
    which keeps no recordings, has no call."""
    unkept_run, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    return [
        _Fixture(CONTROL, _content()),
        _Fixture(
            "resource-run-without-recordings",
            _content(),
            resources=_marked({}, {RUN_TEST_ID_KEY: unkept_run.id}),
        ),
        _Fixture("call-id-of-no-call", _linking(uuid.uuid4())),
        _Fixture(
            "provider-id-of-no-call",
            _provider_content(f"provider-{uuid.uuid4().hex}"),
        ),
        _Fixture("mark-only", _marked(_content())),
        _Fixture(
            "run-reference-without-recordings",
            _marked(_content(), {RUN_TEST_ID_KEY: unkept_run.id}),
        ),
    ]


def _unknown_organization(
    organization: Any, workspace: Any, user: Any
) -> list[_Fixture]:
    """The fixtures read where the organization is unknown."""
    return [
        _Fixture(CONTROL, _content()),
        _Fixture("call-id-of-no-call", _linking(uuid.uuid4())),
        _Fixture(
            "provider-id-of-no-call",
            _provider_content(f"provider-{uuid.uuid4().hex}"),
        ),
        _Fixture("mark-only", _marked(_content())),
    ]


STATES: dict[str, Callable[[Any, Any, Any], list[_Fixture]]] = {
    WITH_CALLS: _with_calls,
    WITHOUT_CALLS: _without_calls,
    UNKNOWN_ORGANIZATION: _unknown_organization,
}


def _fixtures_of(
    state: str, organization: Any, workspace: Any, user: Any
) -> list[_Fixture]:
    """The fixtures of ``state``, each named ``<state>.<fixture>``."""
    return [
        replace(fixture, name=f"{state}.{fixture.name}")
        for fixture in STATES[state](organization, workspace, user)
    ]


# --- What a surface serves ----------------------------------------------------


def _text(value: Any) -> str:
    """``value`` as served text, for its URLs to be counted."""
    return json.dumps(value, default=str)


def _url_count(text: str) -> int:
    """How many distinct URLs ``text`` holds."""
    return len({url.rstrip(".,;:)]}") for url in URL_PATTERN.findall(text)})


def _seeded(
    project: Any, fixtures: list[_Fixture], root_type: str, version: Any = None
) -> _Seeded:
    """Every fixture seeded into the ``spans`` table as a trace of
    ``project`` (and ``version``), its root span of ``root_type``."""
    seeded = _Seeded(project, version)
    for fixture in fixtures:
        seeded.add(
            fixture.name,
            fixture.attributes,
            root_type,
            children=() if fixture.child is None else (fixture.child,),
            metadata=fixture.metadata,
            resource_attributes=fixture.resources,
            child_resource_attributes=fixture.child_resources,
        )
    return seeded


def _header(name: str) -> dict[str, Any]:
    """The Postgres trace row of every fixture: ``_trace_row``, which holds
    recordings, with ``DOCS_URL`` too, its input naming the fixture so the
    comparison reads each trace as a case of its own."""
    row = _trace_row()
    row["metadata"] = {**row["metadata"], "help": DOCS_URL}
    row["input"] = {**row["input"], "case": name}
    return row


def _add_headers(seeded: _Seeded, project: Any, version: Any = None) -> None:
    """A Postgres trace row (``_header``) for every trace seeded, named as its
    fixture."""
    for name, trace_id in seeded.trace_ids.items():
        Trace.objects.create(
            id=trace_id,
            project=project,
            project_version=version,
            name=name,
            **_header(name),
        )


def _by_name(rows: dict[str, Any]) -> dict[str, str]:
    """Each fixture's row, by its fixture's name, as served text."""
    return {name: _text(row) for name, row in rows.items()}


def _by_trace_id(seeded: _Seeded, rows: dict[str, Any]) -> dict[str, str]:
    """Each fixture's row of an export keyed by trace id, as served text."""
    return {
        name: _text(rows[trace_id])
        for name, trace_id in seeded.trace_ids.items()
        if trace_id in rows
    }


def _by_trace(
    seeded: _Seeded, rows: Iterable[dict[str, Any]], key: str
) -> dict[str, str]:
    """Every row of each fixture's trace, by the trace id under ``key``, as
    served text."""
    names = {trace_id: name for name, trace_id in seeded.trace_ids.items()}
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        name = names.get(str(row.get(key)))
        if name is not None:
            grouped.setdefault(name, []).append(row)
    return {name: _text(group) for name, group in grouped.items()}


def _csv_records(response: Any) -> list[dict[str, Any]]:
    """Every row of a CSV export, its body read as the export tests read it."""
    assert response.status_code == status.HTTP_200_OK, response.content
    body = (
        b"".join(response.streaming_content)
        if getattr(response, "streaming", False)
        else response.content
    )
    return list(csv.DictReader(io.StringIO(body.decode())))


# --- Surfaces -----------------------------------------------------------------


def _span_list(context: _Context, fixtures: list[_Fixture]) -> dict[str, str]:
    seeded = _seeded(context.observe_project, fixtures, "conversation")
    return _by_trace(seeded, span_rows(context.client, seeded), "trace_id")


def _span_csv(context: _Context, fixtures: list[_Fixture]) -> dict[str, str]:
    seeded = _seeded(context.observe_project, fixtures, "conversation")
    response = context.client.get(
        "/tracer/observation-span/get_spans_export_data/",
        {
            "project_id": str(seeded.project.id),
            "filters": json.dumps(seeded.time_filter()),
        },
    )
    return _by_trace(seeded, _csv_records(response), "trace_id")


def _voice_list(context: _Context, fixtures: list[_Fixture]) -> dict[str, str]:
    seeded = _seeded(context.observe_project, fixtures, "conversation")
    return _by_name(voice_list(context.client, seeded))


def _voice_csv(context: _Context, fixtures: list[_Fixture]) -> dict[str, str]:
    seeded = _seeded(context.observe_project, fixtures, "conversation")
    return _by_trace_id(seeded, voice_export(context.client, seeded))


def _traces_of_session_list(
    context: _Context, fixtures: list[_Fixture]
) -> dict[str, str]:
    seeded = _seeded(context.observe_project, fixtures, "conversation")
    return _by_name(trace_list(context.client, seeded))


def _trace_csv(context: _Context, fixtures: list[_Fixture]) -> dict[str, str]:
    # Roots that are not conversations, so the export is the trace export. It
    # leaves simulated traces out by default; they are read in, so every
    # fixture reaches it.
    context.monkeypatch.setattr(
        "tracer.views.trace.resolve_simulation_filter",
        lambda *_args, **_kwargs: SIMULATION_FILTER_INCLUDE,
    )
    seeded = _seeded(context.observe_project, fixtures, "chain")
    return _by_trace_id(seeded, trace_export(context.client, seeded))


def _run_trace_list(context: _Context, fixtures: list[_Fixture]) -> dict[str, str]:
    seeded = _seeded(context.project, fixtures, "chain", context.project_version)
    return _by_name(run_trace_list(context.client, seeded))


def _trace_row_list(context: _Context, fixtures: list[_Fixture]) -> dict[str, str]:
    seeded = _seeded(context.observe_project, fixtures, "conversation")
    _add_headers(seeded, context.observe_project)
    return _by_name(_trace_rows(context.client, context.observe_project))


def _trace_comparison(context: _Context, fixtures: list[_Fixture]) -> dict[str, str]:
    """Each fixture's trace as the comparison of one run serves it, a case a
    request, walked by ``index``."""
    seeded = _seeded(context.project, fixtures, "chain", context.project_version)
    _add_headers(seeded, context.project, context.project_version)
    names = {trace_id: name for name, trace_id in seeded.trace_ids.items()}
    served: dict[str, str] = {}
    for index in range(len(fixtures)):
        response = context.client.post(
            "/tracer/trace/compare_traces/",
            {
                "project_version_ids": [str(context.project_version.id)],
                "index": index,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        result = response.json()["result"]
        assert result["total_traces"] == len(fixtures)
        assert result["index"] == index
        for entry in result["trace_comparison"].values():
            served[names[str(entry["id"])]] = _text(entry)
    return served


def _span_detail(context: _Context, fixture: _Fixture) -> Any:
    """The span detail of the fixture's root span by its physical reference,
    its trace decided by the evidence read, which answers from the trace's
    spans."""
    row = span_row(context.observe_project, fixture.attributes)
    row["metadata_json"] = json.dumps(fixture.metadata or {})
    row["resource_attrs"] = json.dumps(fixture.resources or {})
    trace_id = row["trace_id"]
    # The trace is decided by the evidence read of its rows, which answers from
    # the fixture's spans.
    spans: list[tuple[Any, ...]] = [
        (fixture.attributes, row["metadata_json"], row["resource_attrs"])
    ]
    if fixture.child is not None:
        spans.append((fixture.child, "{}", json.dumps(fixture.child_resources or {})))
    context.monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for({trace_id: spans}),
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
    assert response.status_code == status.HTTP_200_OK, response.data
    return response.data["result"]


def _span_detail_by_reference(
    context: _Context, fixtures: list[_Fixture]
) -> dict[str, str]:
    # The reference read is stood in for below, so no store is opened.
    context.monkeypatch.setattr(span_views, "V2AnalyticsQueryService", object)
    return {item.name: _text(_span_detail(context, item)) for item in fixtures}


def _reader_span(
    project: Any,
    attributes: dict[str, Any],
    metadata: dict[str, Any] | None,
    trace_id: str,
    observation_type: str,
    resources: dict[str, Any] | None = None,
) -> SimpleNamespace:
    """A span as the stand-in reader of the playground's tests returns it."""
    return SimpleNamespace(
        id=str(uuid.uuid4()),
        project_id=str(project.id),
        trace_id=trace_id,
        name=observation_type,
        observation_type=observation_type,
        input=None,
        output=None,
        span_attributes=dict(attributes),
        resource_attributes=dict(resources or {}),
        status="OK",
        status_message=None,
        model=None,
        provider="vapi",
        start_time=None,
        end_time=None,
        latency_ms=None,
        cost=None,
        prompt_tokens=None,
        completion_tokens=None,
        total_tokens=None,
        metadata=dict(metadata or {}),
        tags=[],
    )


def _handed_span_context(context: _Context, judge: Mock, fixture: _Fixture) -> Any:
    """The span context the judge is handed for the fixture's root span, its
    trace read from the stand-in reader, which holds the trace's spans."""
    project = context.observe_project
    trace_id = str(uuid.uuid4())
    span = _reader_span(
        project,
        fixture.attributes,
        fixture.metadata,
        trace_id,
        "conversation",
        resources=fixture.resources,
    )
    trace_spans = [span]
    if fixture.child is not None:
        trace_spans.append(
            _reader_span(
                project,
                fixture.child,
                None,
                trace_id,
                "tts",
                resources=fixture.child_resources,
            )
        )
    context.monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader",
        lambda: _Reader(span, trace_spans),
    )
    # The span is read through the reader; its trace is decided by the evidence
    # read of the trace's rows, which answers from the same spans.
    context.monkeypatch.setattr(
        simulation_recordings,
        "evidence_execute",
        evidence_execute_for(
            {
                trace_id: [
                    (item.span_attributes, item.metadata, item.resource_attributes)
                    for item in trace_spans
                ]
            }
        ),
    )
    judge.reset_mock()
    response = context.client.post(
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
    assert response.status_code == status.HTTP_200_OK, response.data
    judge.assert_called_once()
    span_context = judge.call_args.kwargs["span_context"]
    # A trace the gate withholds still hands over a context; none is handed
    # over only where the span's trace is not read at all.
    assert span_context is not None
    return span_context


def _playground_span_context(
    context: _Context, fixtures: list[_Fixture]
) -> dict[str, str]:
    template = SimpleNamespace(config={}, model=None)
    context.monkeypatch.setattr(
        playground, "_get_accessible_eval_template", lambda *_a, **_k: template
    )
    context.monkeypatch.setattr(
        "tfc.ee_gates.turing_oss_gate_for_template", lambda *_args: None
    )
    context.monkeypatch.setattr(
        playground, "_chspan_to_eval_playground_view", lambda span: span
    )
    judge = Mock(return_value=dict(JUDGE_RESULT))
    context.monkeypatch.setattr(playground, "run_eval_func", judge)
    return {
        fixture.name: _text(_handed_span_context(context, judge, fixture))
        for fixture in fixtures
    }


SURFACES: dict[str, Callable[[_Context, list[_Fixture]], dict[str, str]]] = {
    "span_list": _span_list,
    "span_csv": _span_csv,
    "voice_list": _voice_list,
    "voice_csv": _voice_csv,
    "traces_of_session_list": _traces_of_session_list,
    "trace_csv": _trace_csv,
    "run_trace_list": _run_trace_list,
    "trace_row_list": _trace_row_list,
    "trace_comparison": _trace_comparison,
    "span_detail_by_reference": _span_detail_by_reference,
    "playground_span_context": _playground_span_context,
}
# Surfaces that take their organization elsewhere than from
# ``request_organization``: the unknown state does not reach their gate.
OWN_ORGANIZATION_SURFACES = ("span_detail_by_reference", "playground_span_context")
# Surfaces that serve trace rows from the Postgres trace table: no span of a
# trace is on their page, so in an organization with no call a link or mark
# held by a span is never read there (the accepted read condition), and the
# trace detail, which reads every span, may differ.
HEADER_ROW_SURFACES = ("trace_row_list", "trace_comparison")
CASES: list[Any] = [
    pytest.param(
        state,
        surface,
        resource_only_page,
        id=f"{state}-{surface}" + ("-resource-only" if resource_only_page else ""),
    )
    for state in STATES
    for surface in SURFACES
    if not (state == UNKNOWN_ORGANIZATION and surface in OWN_ORGANIZATION_SURFACES)
    and not (state == WITHOUT_CALLS and surface in HEADER_ROW_SURFACES)
    for resource_only_page in ((False, True) if state == WITHOUT_CALLS else (False,))
]


# --- The trace detail, the reference ------------------------------------------


def _detail_reader(detail: TraceDetailRead) -> Callable[..., TraceDetailRead]:
    """A stand-in for the trace detail's store read: it answers ``detail``."""

    def read(**_kwargs: Any) -> TraceDetailRead:
        return detail

    return read


def _trace_detail(context: _Context, fixtures: list[_Fixture]) -> dict[str, str]:
    """Each fixture's trace as the trace detail serves it: every span of the
    trace (its root, and its child span where it has one) handed to the view,
    and the fixture's Postgres trace row (``_header``) as its header."""
    project = context.observe_project
    context.monkeypatch.setattr(
        "tracer.views.trace.V2AnalyticsQueryService", lambda: object()
    )
    served: dict[str, str] = {}
    for fixture in fixtures:
        trace_id = str(uuid.uuid4())
        Trace.objects.create(
            id=trace_id,
            project=project,
            name=f"detail.{fixture.name}",
            **_header(fixture.name),
        )
        root = span_row(project, fixture.attributes, span_id="root", trace_id=trace_id)
        root["metadata_json"] = json.dumps(fixture.metadata or {})
        spans = [root]
        resources = {}
        if fixture.resources:
            resources[root["id"]] = json.dumps(fixture.resources)
        if fixture.child is not None:
            child = span_row(
                project,
                fixture.child,
                span_id="child",
                trace_id=trace_id,
                parent="root",
            )
            spans.append(child)
            if fixture.child_resources:
                resources[child["id"]] = json.dumps(fixture.child_resources)
        detail = TraceDetailRead(
            project_id=str(project.id),
            spans=tuple(spans),
            resource_json_by_span=resources,
            eval_config_ids=(),
            evals=(),
            annotations=(),
            query_count=3,
            elapsed_ms=1.0,
        )
        context.monkeypatch.setattr(
            trace_detail_reads, "read_trace_detail", _detail_reader(detail)
        )
        response = context.client.get(f"/tracer/trace/{trace_id}/")
        assert response.status_code == status.HTTP_200_OK, response.data
        served[fixture.name] = _text(response.data["result"])
    return served


# --- Verdicts -------------------------------------------------------------------


def _verdicts(
    served: dict[str, str], fixtures: list[_Fixture], control: str, where: str
) -> dict[str, str]:
    """Each fixture's verdict on ``where``: KEEP where it serves at least as
    many distinct URLs as the control, WITHHOLD where it serves fewer."""
    missing = [fixture.name for fixture in fixtures if fixture.name not in served]
    assert not missing, (where, missing)
    baseline = _url_count(served[control])
    # A surface that served the stored trace with no URL would read every
    # fixture as kept.
    assert baseline > 0, where
    return {
        fixture.name: (
            KEEP if _url_count(served[fixture.name]) >= baseline else WITHHOLD
        )
        for fixture in fixtures
    }


def _urls_under_recording_keys(value: Any) -> list[str]:
    """The URLs held under a key that names a recording, anywhere in
    ``value``; an empty or absent value holds none."""
    found: list[str] = []
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, child in item.items():
                if "record" in str(key).lower() and "://" in _text(child):
                    found.append(str(key))
                stack.append(child)
        elif isinstance(item, list):
            stack.extend(item)
    return found


def _assert_strict(name: str, text: str) -> None:
    """A withheld row is served in strict mode: no ``://`` anywhere in it, and
    no URL under any recording-named key."""
    assert "://" not in text, name
    assert not _urls_under_recording_keys(json.loads(text)), name


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


def _context(
    auth_client: Any,
    observe_project: Any,
    project: Any,
    project_version: Any,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    organization: Any,
) -> _Context:
    if state == WITHOUT_CALLS:
        assert not CallExecution._base_manager.filter(
            test_execution__run_test__organization=organization
        ).exists()
    if state == UNKNOWN_ORGANIZATION:
        # The gates' input only: the request's project scope is read with the
        # request's own organization still.
        monkeypatch.setattr(
            simulation_recordings, "request_organization", lambda _request: None
        )
    return _Context(auth_client, observe_project, project, project_version, monkeypatch)


@pytest.mark.parametrize(("state", "surface", "resource_only_page"), CASES)
def test_trace_verdicts_match_the_trace_detail(
    state: str,
    surface: str,
    resource_only_page: bool,
    auth_client: Any,
    observe_project: Any,
    project: Any,
    project_version: Any,
    organization: Any,
    workspace: Any,
    user: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixtures = _fixtures_of(state, organization, workspace, user)
    control = f"{state}.{CONTROL}"
    if state == WITHOUT_CALLS:
        # A link or mark on another row starts the evidence read for the whole
        # page. Seed the resource-only trace with just the unmarked control.
        fixtures = [
            fixture
            for fixture in fixtures
            if fixture.name == control
            or (fixture.name in KNOWN_DIVERGENCES) == resource_only_page
        ]
    context = _context(
        auth_client,
        observe_project,
        project,
        project_version,
        monkeypatch,
        state,
        organization,
    )

    # The surface first, so the trace rows the detail reads are not on its page.
    served = SURFACES[surface](context, fixtures)
    surface_verdicts = _verdicts(served, fixtures, control, surface)
    detail = _trace_detail(context, fixtures)
    reference = _verdicts(detail, fixtures, control, "trace_detail")

    # The comparison holds both ways: the control keeps, and a fixture the
    # detail withholds is withheld, so it cannot pass by keeping everything.
    assert KEEP in reference.values()
    assert WITHHOLD in reference.values()
    differing = {
        name: (surface_verdicts[name], verdict)
        for name, verdict in reference.items()
        if name not in KNOWN_DIVERGENCES and surface_verdicts[name] != verdict
    }
    assert not differing
    for name, verdict in surface_verdicts.items():
        if name in KNOWN_DIVERGENCES:
            assert reference[name] == WITHHOLD, name
            _assert_strict(name, detail[name])
        if verdict == WITHHOLD:
            _assert_strict(name, served[name])


def test_the_trace_detail_reference_withholds_and_keeps_the_fixtures_it_should(
    auth_client: Any,
    observe_project: Any,
    project: Any,
    project_version: Any,
    organization: Any,
    workspace: Any,
    user: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The reference itself: a call of a run that keeps no recordings, and a
    # call id that names no call, are withheld in strict mode; the control
    # and a call of a run that keeps its recordings are kept.
    state = WITH_CALLS
    fixtures = _fixtures_of(state, organization, workspace, user)
    context = _context(
        auth_client,
        observe_project,
        project,
        project_version,
        monkeypatch,
        state,
        organization,
    )

    served = _trace_detail(context, fixtures)

    reference = _verdicts(served, fixtures, f"{state}.{CONTROL}", "trace_detail")
    assert reference[f"{state}.{CONTROL}"] == KEEP
    assert reference[f"{state}.call-with-recordings"] == KEEP
    for name in (
        "call-without-recordings",
        "call-id-of-no-call",
        "resource-run-without-recordings-on-child",
    ):
        assert reference[f"{state}.{name}"] == WITHHOLD
        _assert_strict(name, served[f"{state}.{name}"])
