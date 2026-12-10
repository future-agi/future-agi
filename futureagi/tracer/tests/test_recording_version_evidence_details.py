"""The trace detail, the span detail by its bare id and the voice call detail
read every stored version of the spans of their trace for its recording
verdict, as the lists do.

The detail read serves the latest version of each span. Where a span of the
trace also has a superseded or deleted stored row, and a stored row of the
trace can link a call of the organization, the evidence of every stored row is
read (not its content): an earlier version naming a run that keeps no
recordings withholds them, one naming a run that keeps them serves them, and a
read that fails leaves the detail unavailable. A trace with no such row reads
no evidence, and neither does one of an organization with no simulation run or
hosted job whose served rows name no call or simulation mark; an unknown
organization reads it. In each case the latest version names nothing, and,
unless a test says otherwise, the organization has runs and no call.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from django.core.cache import cache
from rest_framework import status

from model_hub.tests.test_eval_playground_call_recording_gate import (
    RECORDING_URL,
    evidence_execute_for,
)
from simulate.models import HostedHarnessJob, RunTest
from tracer.models.trace import Trace
from tracer.services import simulation_recordings
from tracer.services.clickhouse.read_budget import ReadDeadline
from tracer.services.clickhouse.v2 import trace_detail_reads
from tracer.tests.test_recording_resource_trigger import _job_without_run_test
from tracer.tests.test_recording_trace_detail_parity import (
    NO_RECORDINGS,
    RECORDINGS,
    RUN_TEST_ID_KEY,
    _assert_strict,
    _content,
    _marked,
    _run,
    _text,
    _url_count,
)
from tracer.tests.test_simulation_call_recordings import (
    CHILD_ATTRIBUTES,
    linked_attributes,
    span_row,
)
from tracer.views import observation_span as span_views

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


def _evidence(
    monkeypatch: pytest.MonkeyPatch,
    trace_id: str,
    earlier: dict[str, Any] | None,
    sent: list | None = None,
) -> None:
    """The evidence read of ``trace_id`` finds one earlier stored row whose
    resource attributes are ``earlier``; with ``None`` it finds no row of the
    trace, so the read fails."""
    rows: dict[str, list[Any]] = {}
    if earlier is not None:
        rows[trace_id] = [({}, {}, earlier)]
    monkeypatch.setattr(
        simulation_recordings, "evidence_execute", evidence_execute_for(rows, sent)
    )


def _assert_no_run(organization: Any) -> None:
    """The organization has no simulation run and no hosted harness job, so no
    stored row of a trace can link one of its calls."""
    assert not RunTest._base_manager.filter(organization_id=organization.id).exists()
    assert not HostedHarnessJob._base_manager.filter(
        organization_id=organization.id
    ).exists()


def _run_lookup_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """The organization's run lookup (``organization_has_calls``) fails."""

    def fail(*_args: Any, **_kwargs: Any) -> bool:
        raise simulation_recordings.RecordingLookupUnavailable(
            "recording lookup unavailable"
        )

    monkeypatch.setattr(
        "simulate.utils.recording_visibility.organization_has_calls", fail
    )


def _earlier_run() -> dict[str, Any]:
    """The resource attributes of an earlier stored row that names a run."""
    return _marked({}, {RUN_TEST_ID_KEY: uuid.uuid4()})


# --- The one gate of the evidence read -------------------------------------------


def test_the_detail_read_asks_nothing_where_the_trace_has_no_unserved_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No organization lookup and no statement: a trace with every row served
    # reads no evidence, whatever the organization is.
    _run_lookup_fails(monkeypatch)
    sent: list = []
    trace_id = str(uuid.uuid4())
    _evidence(monkeypatch, trace_id, _earlier_run(), sent)

    evidence = simulation_recordings.read_detail_trace_evidence(
        None,
        [({}, {}, None)],
        str(uuid.uuid4()),
        trace_id,
        unserved_rows=False,
        deadline=ReadDeadline.start(5_000),
    )

    assert evidence == simulation_recordings.DetailTraceEvidence()
    assert sent == []


def test_the_detail_read_does_not_run_where_no_stored_row_can_link_a_call(
    organization: Any,
) -> None:
    _assert_no_run(organization)

    def started() -> ReadDeadline:
        raise AssertionError("the wall of a read that does not run was started")

    evidence = simulation_recordings.read_detail_trace_evidence(
        organization,
        [({}, {}, None)],
        str(uuid.uuid4()),
        str(uuid.uuid4()),
        unserved_rows=True,
        deadline=started,
    )

    assert evidence == simulation_recordings.DetailTraceEvidence()


def test_the_detail_read_runs_where_a_served_row_names_a_simulation_mark(
    organization: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _assert_no_run(organization)
    # The mark alone starts the read: the organization is not asked.
    _run_lookup_fails(monkeypatch)
    sent: list = []
    project_id, trace_id = str(uuid.uuid4()), str(uuid.uuid4())
    _evidence(monkeypatch, trace_id, _earlier_run(), sent)

    evidence = simulation_recordings.read_detail_trace_evidence(
        organization,
        [(_marked({}), {}, None)],
        project_id,
        trace_id,
        unserved_rows=True,
        deadline=ReadDeadline.start(5_000),
    )

    assert sent
    assert len(evidence.elements) == 1


def test_the_detail_read_runs_for_an_unknown_organization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list = []
    project_id, trace_id = str(uuid.uuid4()), str(uuid.uuid4())
    _evidence(monkeypatch, trace_id, _earlier_run(), sent)

    evidence = simulation_recordings.read_detail_trace_evidence(
        None,
        [({}, {}, None)],
        project_id,
        trace_id,
        unserved_rows=True,
        deadline=ReadDeadline.start(5_000),
    )

    assert sent
    assert len(evidence.elements) == 1


def test_the_detail_read_runs_where_the_organization_has_a_run(
    organization: Any, workspace: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run(organization, workspace, NO_RECORDINGS, calls=0)
    sent: list = []
    project_id, trace_id = str(uuid.uuid4()), str(uuid.uuid4())
    _evidence(monkeypatch, trace_id, _earlier_run(), sent)

    evidence = simulation_recordings.read_detail_trace_evidence(
        organization,
        [({}, {}, None)],
        project_id,
        trace_id,
        unserved_rows=True,
        deadline=ReadDeadline.start(5_000),
    )

    assert sent
    assert len(evidence.elements) == 1


def test_the_detail_read_starts_a_deadline_function_once_where_it_runs(
    organization: Any, workspace: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run(organization, workspace, NO_RECORDINGS, calls=0)
    sent: list = []
    project_id, trace_id = str(uuid.uuid4()), str(uuid.uuid4())
    _evidence(monkeypatch, trace_id, _earlier_run(), sent)
    started: list[ReadDeadline] = []

    def start() -> ReadDeadline:
        started.append(ReadDeadline.start(5_000))
        return started[-1]

    evidence = simulation_recordings.read_detail_trace_evidence(
        organization,
        [({}, {}, None)],
        project_id,
        trace_id,
        unserved_rows=True,
        deadline=start,
    )

    # The function is called, once, and its wall is the read's.
    assert len(started) == 1
    assert sent
    assert len(evidence.elements) == 1


def test_the_detail_read_runs_where_the_organization_has_only_a_hosted_job(
    organization: Any, workspace: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _job_without_run_test(organization, workspace)
    assert not RunTest._base_manager.filter(organization_id=organization.id).exists()
    sent: list = []
    project_id, trace_id = str(uuid.uuid4()), str(uuid.uuid4())
    _evidence(monkeypatch, trace_id, _earlier_run(), sent)

    evidence = simulation_recordings.read_detail_trace_evidence(
        organization,
        [({}, {}, None)],
        project_id,
        trace_id,
        unserved_rows=True,
        deadline=ReadDeadline.start(5_000),
    )

    assert sent
    assert len(evidence.elements) == 1


def test_a_detail_read_that_fails_leaves_the_detail_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _evidence(monkeypatch, str(uuid.uuid4()), None)

    with pytest.raises(trace_detail_reads.TraceDetailReadUnavailable) as raised:
        simulation_recordings.read_detail_trace_evidence(
            None,
            [({}, {}, None)],
            str(uuid.uuid4()),
            str(uuid.uuid4()),
            unserved_rows=True,
            deadline=ReadDeadline.start(5_000),
        )

    assert raised.value.code == "recording_evidence_unavailable"


def test_a_failed_run_lookup_leaves_the_detail_unavailable(
    organization: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_lookup_fails(monkeypatch)
    sent: list = []
    _evidence(monkeypatch, str(uuid.uuid4()), _earlier_run(), sent)

    with pytest.raises(simulation_recordings.RecordingLookupUnavailable):
        simulation_recordings.read_detail_trace_evidence(
            organization,
            [({}, {}, None)],
            str(uuid.uuid4()),
            str(uuid.uuid4()),
            unserved_rows=True,
            deadline=ReadDeadline.start(5_000),
        )

    assert sent == []


# --- The trace detail ------------------------------------------------------------


@pytest.fixture
def trace_detail(
    auth_client: Any, observe_project: Any, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., Any]:
    """GET the trace detail of a trace whose latest version of its one span
    names nothing (or ``attributes``), as the detail read serves it.
    ``unserved``, ``earlier`` and ``sent`` as for ``span_detail``."""
    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", lambda: object())

    def get(
        *,
        unserved: bool,
        earlier: dict[str, Any] | None = None,
        sent: list | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> Any:
        trace_id = str(uuid.uuid4())
        root = span_row(
            observe_project, attributes or _content(), span_id="root", trace_id=trace_id
        )
        detail = trace_detail_reads.TraceDetailRead(
            project_id=str(observe_project.id),
            spans=(root,),
            eval_config_ids=(),
            evals=(),
            annotations=(),
            query_count=3,
            elapsed_ms=1.0,
            has_unserved_span_rows=unserved,
        )
        monkeypatch.setattr(
            trace_detail_reads, "read_trace_detail", lambda **_kwargs: detail
        )
        _evidence(monkeypatch, trace_id, earlier, sent)
        return auth_client.get(f"/tracer/trace/{trace_id}/")

    return get


def test_trace_detail_withholds_recordings_an_earlier_version_names(
    trace_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    unkept, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)

    control = trace_detail(unserved=False)
    assert control.status_code == status.HTTP_200_OK, control.content
    assert _url_count(_text(control.data["result"])) > 0
    sent: list = []

    response = trace_detail(
        unserved=True, earlier=_marked({}, {RUN_TEST_ID_KEY: unkept.id}), sent=sent
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    # The read ran (the organization has a run), and withheld the recordings.
    assert sent
    _assert_strict("trace_detail", _text(response.data["result"]))


def test_trace_detail_serves_recordings_an_earlier_version_keeps(
    trace_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    kept, _ = _run(organization, workspace, RECORDINGS, calls=0)
    baseline = _url_count(_text(trace_detail(unserved=False).data["result"]))
    assert baseline > 0
    sent: list = []

    response = trace_detail(
        unserved=True, earlier=_marked({}, {RUN_TEST_ID_KEY: kept.id}), sent=sent
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert sent
    assert _url_count(_text(response.data["result"])) >= baseline


def test_trace_detail_reads_no_version_evidence_where_the_organization_has_no_run(
    trace_detail: Callable[..., Any], organization: Any
) -> None:
    _assert_no_run(organization)
    sent: list = []

    response = trace_detail(unserved=True, earlier=_earlier_run(), sent=sent)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert sent == []
    assert _url_count(_text(response.data["result"])) > 0


def test_trace_detail_reads_version_evidence_where_a_served_row_names_a_mark(
    trace_detail: Callable[..., Any], organization: Any
) -> None:
    _assert_no_run(organization)
    sent: list = []

    response = trace_detail(
        unserved=True,
        earlier=_earlier_run(),
        sent=sent,
        attributes=_marked(_content()),
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert sent


def test_trace_detail_reads_version_evidence_where_the_organization_is_unknown(
    trace_detail: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The gates' input only: the request's project scope is read with the
    # request's own organization still.
    monkeypatch.setattr(
        simulation_recordings, "request_organization", lambda _request: None
    )
    sent: list = []

    response = trace_detail(unserved=True, earlier=_earlier_run(), sent=sent)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert sent
    assert "://" not in _text(response.data["result"])


def test_trace_detail_is_unavailable_when_the_version_evidence_read_fails(
    trace_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    _run(organization, workspace, NO_RECORDINGS, calls=0)

    response = trace_detail(unserved=True, earlier=None)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


def test_trace_detail_is_unavailable_when_the_run_lookup_fails(
    trace_detail: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_lookup_fails(monkeypatch)
    # Nothing else of the detail asks the lookup: with every row served it
    # answers.
    control = trace_detail(unserved=False)
    assert control.status_code == status.HTTP_200_OK, control.content
    sent: list = []

    response = trace_detail(unserved=True, earlier=_earlier_run(), sent=sent)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert sent == []


# --- The span detail by its bare id ----------------------------------------------


@pytest.fixture
def span_detail(
    auth_client: Any, observe_project: Any, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., Any]:
    """GET the span detail of a root span by its bare id. The detail read holds
    the latest version of the span, which names nothing; ``unserved`` says
    whether the trace has stored rows it does not serve, and ``earlier`` is
    the resource attributes of the one earlier row the evidence read finds
    (``_evidence``); ``attributes`` replace what the latest version names.
    With ``unknown_organization`` the request's organization is unknown to the
    gate only: the view reads it for the project scope before the detail read
    and for the gate after it, so the stand-in of the detail read flips it.

    What the gate may read beyond the served root, each held only there:
    ``others`` are the attributes of one more served span of the trace each,
    ``root_resources`` and ``other_resources`` the resource attributes the
    detail read holds for the root and for each of ``others``, and
    ``trace_metadata`` the metadata of the Postgres trace row of the trace."""
    monkeypatch.setattr(span_views, "V2AnalyticsQueryService", lambda: object())

    def get(
        *,
        unserved: bool,
        earlier: dict[str, Any] | None = None,
        sent: list | None = None,
        attributes: dict[str, Any] | None = None,
        unknown_organization: bool = False,
        others: tuple[dict[str, Any], ...] = (),
        root_resources: dict[str, Any] | None = None,
        other_resources: dict[str, Any] | None = None,
        trace_metadata: dict[str, Any] | None = None,
    ) -> Any:
        trace_id = str(uuid.uuid4())
        root = span_row(observe_project, attributes or _content(), trace_id=trace_id)
        root["metadata_json"] = "{}"
        rows = [root]
        resources: dict[str, str] = {}
        if root_resources is not None:
            resources[root["id"]] = json.dumps(root_resources)
        for index, other_attributes in enumerate(others):
            other = span_row(
                observe_project,
                other_attributes,
                span_id=f"other-{index}",
                trace_id=trace_id,
            )
            rows.append(other)
            if other_resources is not None:
                resources[other["id"]] = json.dumps(other_resources)
        if trace_metadata is not None:
            Trace.objects.create(
                id=trace_id,
                project=observe_project,
                name="call",
                metadata=trace_metadata,
            )
        detail = SimpleNamespace(
            spans=rows,
            evals=[],
            resource_json_by_span=resources,
            has_unserved_span_rows=unserved,
        )

        def read_span_detail(**_kwargs: Any) -> Any:
            if unknown_organization:
                monkeypatch.setattr(
                    span_views, "_get_request_organization", lambda _request: None
                )
            return detail

        monkeypatch.setattr(trace_detail_reads, "read_span_detail", read_span_detail)
        _evidence(monkeypatch, trace_id, earlier, sent)
        return auth_client.get(f"/tracer/observation-span/{root['id']}/")

    return get


def test_span_detail_withholds_recordings_an_earlier_version_names(
    span_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    unkept, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)

    control = span_detail(unserved=False)
    assert control.status_code == status.HTTP_200_OK, control.data
    assert _url_count(_text(control.data["result"])) > 0
    sent: list = []

    response = span_detail(
        unserved=True, earlier=_marked({}, {RUN_TEST_ID_KEY: unkept.id}), sent=sent
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    # The read ran (the organization has a run), and withheld the recordings.
    assert sent
    _assert_strict("span_detail", _text(response.data["result"]))


def test_span_detail_serves_recordings_an_earlier_version_keeps(
    span_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    kept, _ = _run(organization, workspace, RECORDINGS, calls=0)
    baseline = _url_count(_text(span_detail(unserved=False).data["result"]))
    assert baseline > 0
    sent: list = []

    response = span_detail(
        unserved=True, earlier=_marked({}, {RUN_TEST_ID_KEY: kept.id}), sent=sent
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    # The evidence of the earlier version was read, and kept the recordings.
    assert sent
    assert _url_count(_text(response.data["result"])) >= baseline


def test_span_detail_is_unavailable_when_the_version_evidence_read_fails(
    span_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    _run(organization, workspace, NO_RECORDINGS, calls=0)

    response = span_detail(unserved=True, earlier=None)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


def test_span_detail_reads_no_version_evidence_without_unserved_rows(
    span_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    unkept, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    sent: list = []

    response = span_detail(
        unserved=False,
        earlier=_marked({}, {RUN_TEST_ID_KEY: unkept.id}),
        sent=sent,
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    assert sent == []
    assert _url_count(_text(response.data["result"])) > 0


def test_span_detail_reads_no_version_evidence_where_the_organization_has_no_run(
    span_detail: Callable[..., Any], organization: Any
) -> None:
    _assert_no_run(organization)
    sent: list = []

    response = span_detail(unserved=True, earlier=_earlier_run(), sent=sent)

    assert response.status_code == status.HTTP_200_OK, response.data
    assert sent == []
    assert _url_count(_text(response.data["result"])) > 0


def test_span_detail_reads_version_evidence_where_a_served_row_names_a_mark(
    span_detail: Callable[..., Any], organization: Any
) -> None:
    _assert_no_run(organization)
    sent: list = []

    response = span_detail(
        unserved=True,
        earlier=_earlier_run(),
        sent=sent,
        attributes=_marked(_content()),
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    assert sent


# The simulation mark is held off the served root, which names nothing. The
# view must hand each of these to the gate with the rows it reads. The root's
# own resource attributes are handed twice (as its row and as one of the
# trace's spans), so that case fails only where the view drops both.
_SPAN_GATE_INPUTS = [
    pytest.param({"others": (_marked({}),)}, id="another-served-span"),
    pytest.param({"root_resources": _marked({})}, id="root-resource-attributes"),
    pytest.param(
        {"others": (_content(),), "other_resources": _marked({})},
        id="another-span-resource-attributes",
    ),
    pytest.param({"trace_metadata": _marked({})}, id="trace-row-metadata"),
]


@pytest.mark.parametrize("held", _SPAN_GATE_INPUTS)
def test_span_detail_reads_version_evidence_where_the_mark_is_held_off_the_root(
    span_detail: Callable[..., Any], organization: Any, held: dict[str, Any]
) -> None:
    _assert_no_run(organization)
    sent: list = []

    response = span_detail(unserved=True, earlier=_earlier_run(), sent=sent, **held)

    assert response.status_code == status.HTTP_200_OK, response.data
    assert sent


def test_span_detail_reads_version_evidence_where_the_organization_is_unknown(
    span_detail: Callable[..., Any],
) -> None:
    sent: list = []

    response = span_detail(
        unserved=True,
        earlier=_earlier_run(),
        sent=sent,
        unknown_organization=True,
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    assert sent
    assert "://" not in _text(response.data["result"])


def test_span_detail_is_unavailable_when_the_run_lookup_fails(
    span_detail: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_lookup_fails(monkeypatch)
    # Nothing else of the detail asks the lookup: with every row served it
    # answers.
    control = span_detail(unserved=False)
    assert control.status_code == status.HTTP_200_OK, control.data
    sent: list = []

    response = span_detail(unserved=True, earlier=_earlier_run(), sent=sent)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert sent == []


# --- The voice call detail -------------------------------------------------------


@pytest.fixture
def voice_detail(
    auth_client: Any, observe_project: Any, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., Any]:
    """GET the voice call detail of a call whose spans, as the detail read
    serves them, name nothing; the provider log names a provider call id no
    call holds. ``unserved``, ``earlier``, ``sent``, ``attributes``, ``others``,
    ``other_resources``, ``root_resources`` and ``trace_metadata`` as for
    ``span_detail``; ``others`` are children of the root, or parentless spans
    of the trace with ``other_parent=""``, and ``unserved_resources`` are the
    resource attributes the detail read holds for a span it served no row of."""
    monkeypatch.setattr("tracer.views.trace.V2AnalyticsQueryService", lambda: object())
    monkeypatch.setattr(
        "tracer.views.trace.ObservabilityService.process_raw_logs",
        lambda *_args, **_kwargs: {
            "call_id": "provider-call",
            "recording_url": RECORDING_URL,
        },
    )

    def get(
        *,
        unserved: bool,
        earlier: dict[str, Any] | None = None,
        sent: list | None = None,
        attributes: dict[str, Any] | None = None,
        others: tuple[dict[str, Any], ...] = (),
        other_parent: str = "root",
        root_resources: dict[str, Any] | None = None,
        other_resources: dict[str, Any] | None = None,
        unserved_resources: dict[str, Any] | None = None,
        trace_metadata: dict[str, Any] | None = None,
    ) -> Any:
        trace_id = str(uuid.uuid4())
        root = span_row(
            observe_project,
            attributes or linked_attributes(None),
            span_id="root",
            trace_id=trace_id,
        )
        child = span_row(
            observe_project,
            dict(CHILD_ATTRIBUTES),
            span_id="child",
            trace_id=trace_id,
            parent="root",
        )
        child["observation_type"] = "tts"
        rows = [root, child]
        resources: dict[str, str] = {}
        if root_resources is not None:
            resources["root"] = json.dumps(root_resources)
        for index, other_attributes in enumerate(others):
            other = span_row(
                observe_project,
                other_attributes,
                span_id=f"other-{index}",
                trace_id=trace_id,
                parent=other_parent,
            )
            # A parentless span that is no conversation is no root of the call.
            other["observation_type"] = "tts" if other_parent else "llm"
            rows.append(other)
            if other_resources is not None:
                resources[other["id"]] = json.dumps(other_resources)
        if unserved_resources is not None:
            resources["unserved-span"] = json.dumps(unserved_resources)
        if trace_metadata is not None:
            Trace.objects.create(
                id=trace_id,
                project=observe_project,
                name="call",
                metadata=trace_metadata,
            )
        detail = trace_detail_reads.TraceDetailRead(
            project_id=str(observe_project.id),
            spans=tuple(rows),
            eval_config_ids=(),
            evals=(),
            annotations=(),
            query_count=3,
            elapsed_ms=1.0,
            resource_json_by_span=resources,
            has_unserved_span_rows=unserved,
        )
        monkeypatch.setattr(
            "tracer.views.trace.read_trace_detail", lambda **_kwargs: detail
        )
        _evidence(monkeypatch, trace_id, earlier, sent)
        return auth_client.get(
            "/tracer/trace/voice_call_detail/", {"trace_id": trace_id}
        )

    return get


def test_voice_call_detail_withholds_recordings_an_earlier_version_names(
    voice_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    unkept, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    sent: list = []

    response = voice_detail(
        unserved=True, earlier=_marked({}, {RUN_TEST_ID_KEY: unkept.id}), sent=sent
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    # The read ran (the organization has a run), and withheld the recordings.
    assert sent
    result = response.json()["result"]
    assert "://" not in json.dumps(result, default=str)
    assert result["recording_available"] is False


def test_voice_call_detail_serves_recordings_an_earlier_version_keeps(
    voice_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    kept, _ = _run(organization, workspace, RECORDINGS, calls=0)
    sent: list = []

    response = voice_detail(
        unserved=True, earlier=_marked({}, {RUN_TEST_ID_KEY: kept.id}), sent=sent
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    # The evidence of the earlier version was read, and kept the recordings.
    assert sent
    result = response.json()["result"]
    assert result["recording_available"] is True
    assert result["recording_url"] == RECORDING_URL


def test_voice_call_detail_is_unavailable_when_the_version_evidence_read_fails(
    voice_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    _run(organization, workspace, NO_RECORDINGS, calls=0)

    response = voice_detail(unserved=True, earlier=None)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


def test_voice_call_detail_reads_no_version_evidence_without_unserved_rows(
    voice_detail: Callable[..., Any], organization: Any, workspace: Any
) -> None:
    unkept, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    sent: list = []

    response = voice_detail(
        unserved=False,
        earlier=_marked({}, {RUN_TEST_ID_KEY: unkept.id}),
        sent=sent,
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert sent == []
    assert response.json()["result"]["recording_url"] == RECORDING_URL


def test_voice_call_detail_reads_no_version_evidence_where_the_organization_has_no_run(
    voice_detail: Callable[..., Any], organization: Any
) -> None:
    _assert_no_run(organization)
    sent: list = []

    response = voice_detail(unserved=True, earlier=_earlier_run(), sent=sent)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert sent == []
    assert response.json()["result"]["recording_url"] == RECORDING_URL


def test_voice_call_detail_reads_version_evidence_where_a_served_row_names_a_mark(
    voice_detail: Callable[..., Any], organization: Any
) -> None:
    _assert_no_run(organization)
    sent: list = []

    response = voice_detail(
        unserved=True,
        earlier=_earlier_run(),
        sent=sent,
        attributes=_marked(linked_attributes(None)),
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert sent


# The simulation mark is held off the served root, which names nothing. The
# view must hand each of these to the gate with the rows it reads: a child of
# the root, a parentless span that is not the root, the resource attributes of
# the root, of a child and of a span the read served no row of, and the trace
# row. The root's own resource attributes are handed twice (as its row and as
# the first of the call's spans), so that case fails only where the view drops
# both.
_VOICE_GATE_INPUTS = [
    pytest.param({"others": (_marked({}),)}, id="child-span"),
    pytest.param(
        {"others": (_marked({}),), "other_parent": ""}, id="parentless-other-span"
    ),
    pytest.param({"root_resources": _marked({})}, id="root-resource-attributes"),
    pytest.param(
        {
            "others": (linked_attributes(None),),
            "other_resources": _marked({}),
        },
        id="child-resource-attributes",
    ),
    pytest.param(
        {
            "others": (linked_attributes(None),),
            "other_parent": "",
            "other_resources": _marked({}),
        },
        id="parentless-other-span-resource-attributes",
    ),
    pytest.param(
        {"unserved_resources": _marked({})}, id="unserved-span-resource-attributes"
    ),
    pytest.param({"trace_metadata": _marked({})}, id="trace-row-metadata"),
]


@pytest.mark.parametrize("held", _VOICE_GATE_INPUTS)
def test_voice_call_detail_reads_version_evidence_where_the_mark_is_held_off_the_root(
    voice_detail: Callable[..., Any], organization: Any, held: dict[str, Any]
) -> None:
    _assert_no_run(organization)
    sent: list = []

    response = voice_detail(unserved=True, earlier=_earlier_run(), sent=sent, **held)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert sent


def test_voice_call_detail_reads_version_evidence_where_the_organization_is_unknown(
    voice_detail: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The gates' input only: the request's project scope is read with the
    # request's own organization still.
    monkeypatch.setattr(
        simulation_recordings, "request_organization", lambda _request: None
    )
    sent: list = []

    response = voice_detail(unserved=True, earlier=_earlier_run(), sent=sent)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert sent
    assert "://" not in json.dumps(response.json()["result"], default=str)


def test_voice_call_detail_is_unavailable_when_the_run_lookup_fails(
    voice_detail: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _run_lookup_fails(monkeypatch)
    # Nothing else of the detail asks the lookup: with every row served it
    # answers.
    control = voice_detail(unserved=False)
    assert control.status_code == status.HTTP_200_OK, control.content
    sent: list = []

    response = voice_detail(unserved=True, earlier=_earlier_run(), sent=sent)

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert sent == []
