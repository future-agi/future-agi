"""The public shared trace link decides recordings by every stored version of
its trace, as the trace detail does.

The link serves the latest stored version of each span. For every trace of a
known organization it also reads the evidence of every stored row of the
trace (not its content), whatever stored rows the identity read saw, under
the one wall the link's reads share: an earlier version linking a call whose
run keeps no recordings serves the trace with no URL at all, also where the
latest version is stored after the identity read, an earlier version naming
nothing serves it as stored, a trace over the evidence bounds is served in
strict mode, its header included, and a read that fails or runs out of time
serves no trace. The trace detail gives the same outcome for the same trace.
So does a span id stored under two live start times of the same hour, which
the latest-state read serves as one row: the link reads the evidence and
serves the trace with no URL, where the trace detail answers unavailable
(the recording outcome, no URL, is the same; the availability is not).
A trace whose every stored row is served is read all the same, and served as
its rows decide. So is a trace none of whose stored rows the evidence read
selects, in an organization with no call: its evidence statement is sent,
and the trace is served as stored. A client of the trace store that keeps its
server's read-only mode is sent no evidence statement: the read is declined,
and no trace is served. A link whose organization is unknown reads no
evidence: every span of it is served with no URL at all.

The links are opened through the public endpoint, and the trace store is the
test database's real ``spans`` table, its merges stopped so that both stored
versions of a span stay physical rows. The identity read is stood in for
where a version is stored after it, and where the evidence read runs on a
stand-in client, which the identity read would run on too. No stored link
has an unknown organization, so that link is resolved directly, with
stand-ins.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_driver.errors import NetworkError
from django.core.cache import cache
from rest_framework import status

from model_hub.tests.test_eval_playground_call_recording_gate import (
    NO_RECORDING_LEVELS,
    STEREO_URL,
    evidence_execute_for,
)
from tracer.models.trace import Trace
from tracer.services import simulation_recordings
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.services.clickhouse.v2 import trace_detail_reads
from tracer.services.clickhouse.v2.span_reader import CHSpanReader
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryReadState,
    pinned_read_state,
)
from tracer.tests._ch_seed import _get_ch_client, seed_ch_spans
from tracer.tests.test_recording_trace_detail_parity import (
    NO_RECORDINGS,
    RUN_TEST_ID_KEY,
    _marked,
    _run,
)
from tracer.tests.test_recording_trace_evidence import _client_on, _Driver
from tracer.tests.test_simulation_call_recordings import (
    CALL_URL,
    CHILD_ATTRIBUTES,
    _trace_row,
    linked_attributes,
    linked_call,
)
from tracer.tests.test_simulation_call_recordings_lists import _Seeded, _shared_link
from tracer.views import shared_link

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


def _served(payload: Any) -> str:
    return json.dumps(payload, default=str)


@pytest.fixture
def versioned_trace(observe_project: Any) -> Iterator[Callable[..., str]]:
    """Seed a trace of one span stored in two versions; returns its id.

    The earlier version holds ``earlier`` as its attributes, and the later
    one, which the link serves, ``latest`` where given, else those of a
    pulled call that names no call. Both keep the one identity of the span,
    so the store reads the later one as its latest version, unless ``apart``
    is given: the later version is then a second identity of the span, of the
    same hour, which the latest-state read still serves as one row.
    ``trace_row``, when given, is the trace's Postgres trace row. Merges of
    the spans table stay stopped until the test ends, so both versions stay
    physical rows.
    """
    client = _get_ch_client()
    client.command("SYSTEM STOP MERGES spans")
    seeded = _Seeded(observe_project)

    def seed(
        earlier: dict[str, Any],
        *,
        latest: dict[str, Any] | None = None,
        trace_row: dict[str, Any] | None = None,
        apart: timedelta | None = None,
    ) -> str:
        trace_id = str(uuid.uuid4())
        if trace_row is not None:
            Trace.objects.create(
                id=trace_id, project=observe_project, name="versioned", **trace_row
            )
        # With ``apart`` the later version is stored at a later start time of
        # the same hour: a second identity of the span, which the latest-state
        # read still serves as one row.
        start = seeded.start
        if apart is not None:
            start = start.replace(minute=0, second=1, microsecond=0)
        attributes = linked_attributes(None) if latest is None else latest
        root = seeded._span(trace_id, None, "conversation", attributes, start)
        root["resource_attributes"] = {}
        # Strictly after the earlier version's own write, so the later one
        # holds the higher version whichever start time it has.
        later = start + timedelta(seconds=1)
        moved = {}
        if apart is not None:
            moved = {
                "start_time": start + apart,
                "end_time": start + apart + timedelta(seconds=30),
            }
        versions = [
            {**root, "name": "earlier content", "span_attributes": earlier},
            {
                **root,
                "name": "latest content",
                "created_at": later,
                "updated_at": later,
                **moved,
            },
        ]
        # One insert per version: ClickHouse collapses versions written in one
        # insert block.
        for version in versions:
            seed_ch_spans([version], version_from_created_at=True)
        stored = client.query(
            "SELECT count() FROM spans WHERE trace_id = %(trace_id)s",
            parameters={"trace_id": trace_id},
        ).result_rows[0][0]
        assert stored == 2
        cache.clear()
        return trace_id

    try:
        yield seed
    finally:
        client.command("SYSTEM START MERGES spans")
        client.close()


def _open(api_client: Any, path: str) -> Any:
    """The link as a signed-out visitor opens it."""
    cache.clear()
    return api_client.get(path)


def _record_statements(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every evidence statement sent to the trace store from now on, each
    still sent."""
    execute = simulation_recordings.evidence_execute
    sent: list[str] = []

    def recorded(sql, params, settings, timeout_ms):
        sent.append(sql)
        return execute(sql, params, settings, timeout_ms)

    monkeypatch.setattr(simulation_recordings, "evidence_execute", recorded)
    return sent


# --- An earlier version decides --------------------------------------------------


@pytest.mark.parametrize("level", NO_RECORDING_LEVELS)
def test_a_shared_trace_withholds_recordings_an_earlier_version_links(
    api_client, auth_client, versioned_trace, organization, workspace, level
):
    call = linked_call(organization, workspace, level)
    # Only the earlier version links the call; the latest names nothing.
    trace_id = versioned_trace(linked_attributes(call.id), trace_row=_trace_row())

    resolved = _open(api_client, _shared_link(auth_client, trace_id))
    detail = auth_client.get(f"/tracer/trace/{trace_id}/")

    assert resolved.status_code == status.HTTP_200_OK, resolved.content
    data = resolved.json()["data"]
    # The link serves the latest version alone, with no URL at all.
    assert data["summary"]["total_spans"] == 1
    (entry,) = data["observation_spans"]
    assert entry["observation_span"]["name"] == "latest content"
    assert "://" not in _served(data)
    assert "customer-ended-call" in _served(data)
    assert data["trace"]["metadata"]["note"] == "kept"
    # The trace detail gives the same outcome for the same trace.
    assert detail.status_code == status.HTTP_200_OK, detail.content
    assert "://" not in _served(detail.json())


def test_a_shared_trace_reads_every_identity_of_a_span_stored_at_two_start_times(
    api_client, auth_client, versioned_trace, organization, workspace
):
    # Guard: the two versions here are two live identities of the span (two
    # start times of the same hour), each with one stored row, and the
    # latest-state read serves them as one row, so the earlier version's link
    # is read only by the evidence read. That read runs for every trace, so
    # it reads this one. The test also passes where the read runs only for a
    # trace with stored rows the link does not serve, if a span id under two
    # identities counts as such rows; it fails where no evidence is read.
    call = linked_call(organization, workspace, "traces")
    trace_id = versioned_trace(
        linked_attributes(call.id), apart=timedelta(milliseconds=500)
    )

    resolved = _open(api_client, _shared_link(auth_client, trace_id))
    detail = auth_client.get(f"/tracer/trace/{trace_id}/")

    assert resolved.status_code == status.HTTP_200_OK, resolved.content
    data = resolved.json()["data"]
    assert data["summary"]["total_spans"] == 1
    # The latest version, which names nothing, is the one served: only the
    # evidence read can see the earlier version's link.
    (entry,) = data["observation_spans"]
    assert entry["observation_span"]["name"] == "latest content"
    assert "://" not in _served(data)
    # The trace detail refuses a span id under two live identities: no URL on
    # either side.
    assert detail.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


def test_a_shared_trace_serves_recordings_where_no_stored_version_links_a_call(
    api_client, auth_client, versioned_trace, organization, workspace, monkeypatch
):
    # The organization has a call whose run keeps no recordings, and no
    # version of the trace names it, or anything else.
    linked_call(organization, workspace, "traces")
    trace_id = versioned_trace(linked_attributes(None))
    path = _shared_link(auth_client, trace_id)
    sent = _record_statements(monkeypatch)

    resolved = _open(api_client, path)

    assert resolved.status_code == status.HTTP_200_OK, resolved.content
    # The evidence of every stored version was read, and it named nothing.
    assert sent
    assert STEREO_URL in _served(resolved.json()["data"])
    detail = auth_client.get(f"/tracer/trace/{trace_id}/")
    assert detail.status_code == status.HTTP_200_OK, detail.content
    assert STEREO_URL in _served(detail.json())


def test_a_shared_trace_reads_a_version_stored_after_its_identity_read(
    api_client,
    auth_client,
    versioned_trace,
    observe_project,
    organization,
    workspace,
    monkeypatch,
):
    """The evidence read runs whatever stored rows the identity read saw: a
    latest version stored after that read still leaves the earlier one's
    link read, and the trace is served with no URL at all."""
    call = linked_call(organization, workspace, "traces")
    # Only the earlier version links the call; the latest names nothing.
    trace_id = versioned_trace(linked_attributes(call.id), trace_row=_trace_row())
    path = _shared_link(auth_client, trace_id)
    # The identity read ran while only the earlier version was stored: it
    # finds the trace's one project, and no stored row the link does not
    # serve. Both helper names are stood in for, the one that also reports
    # such rows with none, so the test fails wherever the evidence read
    # depends on that report.
    project_id = str(observe_project.id)
    monkeypatch.setattr(
        shared_link,
        "_get_shared_trace_project_id",
        lambda *_: project_id,
        raising=False,
    )
    monkeypatch.setattr(
        shared_link,
        "_shared_trace_identity",
        lambda *_: (project_id, False),
        raising=False,
    )
    sent = _record_statements(monkeypatch)

    resolved = _open(api_client, path)

    assert resolved.status_code == status.HTTP_200_OK, resolved.content
    data = resolved.json()["data"]
    # The latest version is served, and the earlier one's link is read by
    # the evidence read: no URL at all, the trace row's included.
    (entry,) = data["observation_spans"]
    assert entry["observation_span"]["name"] == "latest content"
    assert data["trace"]["metadata"]["note"] == "kept"
    assert sent
    assert "://" not in _served(data)


def test_a_shared_trace_with_every_stored_row_served_still_reads_the_evidence(
    api_client, auth_client, observe_project, organization, workspace, monkeypatch
):
    """With no superseded or deleted row, the latest rows are every stored
    row of the trace; the evidence of every stored row is read all the same,
    and the link serves the trace as its rows decide."""
    call = linked_call(organization, workspace, "traces")
    seeded = _Seeded(observe_project)
    trace_ids = {
        "linked": seeded.add(
            "linked", linked_attributes(call.id), children=[CHILD_ATTRIBUTES]
        ),
        "plain": seeded.add(
            "plain", linked_attributes(None), children=[CHILD_ATTRIBUTES]
        ),
    }
    paths = {
        name: _shared_link(auth_client, trace_id)
        for name, trace_id in trace_ids.items()
    }
    sent = _record_statements(monkeypatch)

    served: dict[str, Any] = {}
    for name, path in paths.items():
        sent.clear()
        served[name] = _open(api_client, path)
        # The evidence statements of this trace were sent.
        assert sent, name

    for response in served.values():
        assert response.status_code == status.HTTP_200_OK, response.content
    assert "://" not in _served(served["linked"].json()["data"])
    assert STEREO_URL in _served(served["plain"].json()["data"])


def test_a_shared_trace_reads_the_evidence_of_the_spans_it_leaves_out(
    api_client, auth_client, observe_project, organization, workspace, monkeypatch
):
    """A trace past the span limit opens with its first spans; a call or a
    run that only a later span names, in its attributes or in its resource
    attributes, still decides its recordings."""
    call = linked_call(organization, workspace, "traces")
    run_test, _ = _run(organization, workspace, NO_RECORDINGS, calls=0)
    seeded = _Seeded(observe_project)
    monkeypatch.setattr(shared_link, "SHARED_TRACE_MAX_SPANS", 1)

    def opened(name, last_span, resources=None):
        trace_id = seeded.add(
            name,
            linked_attributes(None),
            children=[last_span],
            children_started=seeded.start + timedelta(minutes=30),
            child_resource_attributes=resources,
        )
        resolved = _open(api_client, _shared_link(auth_client, trace_id))
        assert resolved.status_code == status.HTTP_200_OK, resolved.content
        data = resolved.json()["data"]
        assert data["spans_truncated"] is True
        (entry,) = data["observation_spans"]
        assert entry["children"] == []
        return _served(data)

    assert STEREO_URL in opened("plain", CHILD_ATTRIBUTES)
    assert "://" not in opened("linked", linked_attributes(call.id))
    marked = _marked({}, {RUN_TEST_ID_KEY: run_test.id})
    assert "://" not in opened("marked", CHILD_ATTRIBUTES, marked)


# Attributes of a span version that the evidence read selects nothing in
# (``evidence_aliases_sql``): string values only, so ``attributes_extra``
# holds none, under keys that are no link spelling, simulation mark, raw
# provider log, metadata or eval attributes, and no URL.
EARLIER_PLAIN = {"call.status": "ringing", "tts.voice": "alloy"}
LATEST_PLAIN = {"call.status": "ended", "tts.voice": "alloy"}


def test_a_shared_trace_whose_every_stored_row_names_nothing_is_still_read(
    api_client, auth_client, versioned_trace, monkeypatch
):
    # Guard: no stored row of the trace, its earlier version included, is one
    # the evidence read selects (no metadata or resource attributes either),
    # and the organization has no call. The evidence statement is sent for
    # the trace all the same, not only the size probe: the test fails where
    # the link skips the read where no stored row is a candidate, as a read
    # gated on a candidate probe that finds nothing does.
    trace_id = versioned_trace(EARLIER_PLAIN, latest=LATEST_PLAIN)
    path = _shared_link(auth_client, trace_id)
    sent = _record_statements(monkeypatch)

    resolved = _open(api_client, path)

    assert resolved.status_code == status.HTTP_200_OK, resolved.content
    evidence = simulation_recordings.evidence_statement(
        simulation_recordings.EVIDENCE_CAP
    )
    assert evidence in sent
    # Served as stored: the latest version, its content as written.
    data = resolved.json()["data"]
    assert data["summary"]["total_spans"] == 1
    (entry,) = data["observation_spans"]
    span = entry["observation_span"]
    assert span["name"] == "latest content"
    assert span["span_attributes"]["call.status"] == "ended"
    assert span["span_attributes"]["tts.voice"] == "alloy"


# --- No verdict --------------------------------------------------------------------


def _store_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def execute(*_args: Any) -> list[dict[str, Any]]:
        raise NetworkError("store unavailable")

    monkeypatch.setattr(simulation_recordings, "evidence_execute", execute)


def _no_row(monkeypatch: pytest.MonkeyPatch) -> None:
    # The read finds no row of the trace.
    monkeypatch.setattr(
        simulation_recordings, "evidence_execute", evidence_execute_for({})
    )


def _out_of_time(monkeypatch: pytest.MonkeyPatch) -> None:
    # The wall the link's reads share has run out before the span read.
    monkeypatch.setattr(trace_detail_reads, "TRACE_DETAIL_DEADLINE_MS", 1)


def _evidence_out_of_time(monkeypatch: pytest.MonkeyPatch) -> None:
    # The span read left the evidence read too little of the wall.
    def execute(*_args: Any) -> list[dict[str, Any]]:
        raise ReadDeadlineExceeded("read deadline exceeded")

    monkeypatch.setattr(simulation_recordings, "evidence_execute", execute)


FAILURES: dict[str, Callable[[pytest.MonkeyPatch], None]] = {
    "store_error": _store_error,
    "no_row": _no_row,
    "out_of_time": _out_of_time,
    "evidence_out_of_time": _evidence_out_of_time,
}


@pytest.mark.parametrize("failure", list(FAILURES))
def test_a_shared_trace_is_unavailable_when_the_version_evidence_read_fails(
    api_client,
    auth_client,
    versioned_trace,
    organization,
    workspace,
    monkeypatch,
    failure,
):
    call = linked_call(organization, workspace, "traces")
    trace_id = versioned_trace(linked_attributes(call.id), trace_row=_trace_row())
    path = _shared_link(auth_client, trace_id)
    FAILURES[failure](monkeypatch)

    resolved = _open(api_client, path)
    detail = auth_client.get(f"/tracer/trace/{trace_id}/")

    # No verdict, so no trace: the link answers as it does any read it
    # cannot complete, with no span and no trace header at all. A read that
    # ran out of time says so: the trace is there.
    body = resolved.json()
    if failure in ("out_of_time", "evidence_out_of_time"):
        assert resolved.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert body["code"] == "service_unavailable"
    else:
        assert resolved.status_code == status.HTTP_404_NOT_FOUND
        assert "no longer exists" in body["detail"]
    assert "data" not in body
    assert "trace" not in body
    text = resolved.content.decode()
    assert "observation_spans" not in text
    # Neither span content nor the trace row's.
    assert "latest content" not in text
    assert "customer-ended-call" not in text
    assert "transcript" not in text
    assert "://" not in text
    # The trace detail serves no trace either.
    assert detail.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


@pytest.mark.parametrize("rows", ["linked", "plain"])
def test_a_shared_trace_is_unavailable_on_a_client_with_server_read_only_mode(
    api_client,
    auth_client,
    versioned_trace,
    observe_project,
    organization,
    workspace,
    monkeypatch,
    rows,
):
    # Guard: a client of the trace store that keeps its server's read-only
    # mode drops a statement's own settings, so the evidence read sends it
    # nothing and is declined: no verdict, so no trace. The test fails where
    # the link serves the trace when the read is declined, or where a
    # statement reaches that client; with ``plain`` rows, none of which the
    # evidence read selects, it also fails where the read is skipped.
    if rows == "linked":
        call = linked_call(organization, workspace, "traces")
        trace_id = versioned_trace(linked_attributes(call.id), trace_row=_trace_row())
    else:
        trace_id = versioned_trace(EARLIER_PLAIN, latest=LATEST_PLAIN)
    path = _shared_link(auth_client, trace_id)
    # The identity read would run on the stand-in client too: it is stood in
    # for, finding the trace's one project. Both helper names, as above.
    project_id = str(observe_project.id)
    monkeypatch.setattr(
        shared_link,
        "_get_shared_trace_project_id",
        lambda *_: project_id,
        raising=False,
    )
    monkeypatch.setattr(
        shared_link,
        "_shared_trace_identity",
        lambda *_: (project_id, False),
        raising=False,
    )
    # Keep twin: on a client that sends a statement's own settings the
    # evidence statement reaches the store (which answers that no row names
    # anything), and the trace is served.
    kept = _Driver(project_id, trace_id)
    _client_on(monkeypatch, kept, server_enforced_readonly=False)
    served = _open(api_client, path)
    assert served.status_code == status.HTTP_200_OK, served.content
    evidence = simulation_recordings.evidence_statement(
        simulation_recordings.EVIDENCE_CAP
    )
    assert any(query.startswith(evidence) for query, _, _ in kept.sent)

    driver = _Driver(project_id, trace_id)
    client = _client_on(monkeypatch, driver, server_enforced_readonly=True)
    assert client.server_enforced_readonly is True
    # Readers off, as this release ships them: the trajectory read-state probe
    # is not part of this read, and whether it ran here would depend on what
    # an earlier test left in the process-wide state cache.
    with pinned_read_state(TrajectoryReadState.NOT_READY):
        resolved = _open(api_client, path)

    # Nothing reached the store: neither the size probe nor the evidence
    # statement.
    assert driver.sent == []
    # No verdict, so no trace, as where the read fails.
    assert resolved.status_code == status.HTTP_404_NOT_FOUND
    body = resolved.json()
    assert "no longer exists" in body["detail"]
    assert "data" not in body
    assert "trace" not in body
    text = resolved.content.decode()
    assert "observation_spans" not in text
    assert "latest content" not in text
    assert "customer-ended-call" not in text
    assert "transcript" not in text
    assert "://" not in text


# --- Strict mode -------------------------------------------------------------------


def test_a_shared_trace_over_the_evidence_bounds_serves_no_url(
    api_client, auth_client, versioned_trace, organization, workspace, monkeypatch
):
    # The earlier version links a call whose run keeps its recordings.
    call = linked_call(organization, workspace, "full")
    trace_id = versioned_trace(linked_attributes(call.id), trace_row=_trace_row())
    path = _shared_link(auth_client, trace_id)
    # Keep twin: within the bounds the trace is served as stored.
    kept = _open(api_client, path)
    assert kept.status_code == status.HTTP_200_OK, kept.content
    assert STEREO_URL in _served(kept.json()["data"]["observation_spans"])
    assert CALL_URL in _served(kept.json()["data"]["trace"])

    # Two stored rows, over a bound of one: the trace is not read, and is
    # served in strict mode.
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 1)
    resolved = _open(api_client, path)
    detail = auth_client.get(f"/tracer/trace/{trace_id}/")

    assert resolved.status_code == status.HTTP_200_OK, resolved.content
    data = resolved.json()["data"]
    assert "://" not in _served(data["observation_spans"])
    assert "://" not in _served(data["trace"])
    assert data["trace"]["metadata"]["note"] == "kept"
    assert detail.status_code == status.HTTP_200_OK, detail.content
    assert "://" not in _served(detail.json())


# --- An unknown organization -------------------------------------------------------


def test_a_shared_trace_of_an_unknown_organization_reads_no_version_evidence(
    monkeypatch,
):
    """Guard: where the link's organization is unknown, every span is served
    with no URL at all whatever its stored versions name, so no evidence is
    read, though the trace has stored rows the link does not serve."""
    root_id, child_id = uuid.uuid4().hex[:16], uuid.uuid4().hex[:16]
    spans = [
        {
            "id": root_id,
            "parent_span_id": None,
            "name": "conversation",
            "input": None,
            "output": "customer-ended-call",
            "metadata": {},
            "span_attributes": linked_attributes(None),
        },
        {
            "id": child_id,
            "parent_span_id": root_id,
            "name": "tts",
            "input": "Hello",
            "output": "audio",
            "metadata": {},
            "span_attributes": dict(CHILD_ATTRIBUTES),
        },
    ]
    reader = SimpleNamespace(list_by_trace=lambda *_a, **_k: spans)
    # One project holds the trace, with stored rows the link does not serve.
    # Both helper names are stood in for (the one that also reports such
    # rows is absent here and present where the read depends on them), so
    # the test holds either way.
    project_id = str(uuid.uuid4())
    monkeypatch.setattr(
        shared_link,
        "_shared_trace_identity",
        lambda *_: (project_id, True),
        raising=False,
    )
    monkeypatch.setattr(
        shared_link,
        "_get_shared_trace_project_id",
        lambda *_: project_id,
        raising=False,
    )
    monkeypatch.setattr(
        "tracer.services.clickhouse.v2.get_reader", lambda: nullcontext(reader)
    )
    monkeypatch.setattr(CHSpanReader, "to_django_dict", staticmethod(lambda s: s))
    sent: list = []
    # A read, were one sent, would find no row and leave the link unavailable.
    monkeypatch.setattr(
        simulation_recordings, "evidence_execute", evidence_execute_for({}, sent)
    )
    monkeypatch.setattr(
        "tracer.utils.shared_trace_projection._policy_mode", lambda _pid: None
    )
    link = SimpleNamespace(
        id=uuid.uuid4(),
        resource_type="trace",
        resource_id=str(uuid.uuid4()),
        organization=None,
        workspace=None,
    )

    data = shared_link._resolve_resource(link)

    assert data is not None
    assert sent == []
    assert data["summary"]["total_spans"] == 2
    served = _served(data)
    assert "://" not in served
    assert "customer-ended-call" in served
    assert "alloy" in served
