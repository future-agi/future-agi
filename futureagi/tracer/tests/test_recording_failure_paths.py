"""What the recording gate serves when its evidence read cannot decide a trace.

A page of traces is decided by one evidence read on TrajectDB: a size probe,
the evidence statement, and what the spans named before they were replaced
(the provenance statement). These tests stand in front of ``evidence_execute``
(looked up when the read runs), pass each statement on to the test's server
and make one kind of them fail, pass the server's memory limit, or drop one
trace, so the gate itself always runs. On every surface:

- a read that fails or runs out of time serves no row (503), no span, no
  value holding a URL, or an incomplete catalog page;
- a trace whose own statement passes the memory limit, a trace over the
  evidence bound and a trace the page budget sets aside are served in strict
  mode, with no URL at all, while the rest of the page is served as stored;
  on the session list, a page whose size probe passes the limit is served
  with every session of it in strict mode;
- a trace the read returns no row of is unavailable where its rows come from
  the trace store, and strict where its row comes from Postgres;
- a link that names no call of the organization, and any link where the
  organization is unknown, withhold the trace, however large it is.

Every strict test has a keep twin: the same page without the fault serves
every trace as stored, so the strict row is the fault's doing.
"""

from __future__ import annotations

import csv
import io
import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

import pytest
from django.core import signing
from django.core.cache import cache
from rest_framework import status

from model_hub.tests.test_eval_playground_call_recording_gate import STEREO_URL
from model_hub.utils.eval_playground_span_context import (
    TraceSpansUnavailable,
    span_for_run,
    trace_spans_for_run,
)
from tracer.services import simulation_recordings
from tracer.services.property_catalog.attribute_catalog_codec import (
    encode_catalog_scalar,
)
from tracer.services.property_catalog.value_cursor import (
    PROPERTY_CATALOG_VALUE_CURSOR_SALT,
)
from tracer.services.property_catalog.value_reader import PropertyCatalogValueReader
from tracer.services.read_deadlines import ReadDeadlineExceeded
from tracer.services.simulation_visibility import (
    SIMULATION_FILTER_INCLUDE,
    SIMULATION_MARK_KEY,
)
from tracer.services.trajectdb.client import get_trajectdb_client
from tracer.services.trajectdb.errors import (
    TrajectDbRateLimitError,
    TrajectDbUnavailableError,
)
from tracer.services.trajectdb.params import datetime_text
from tracer.tests import test_session_recording_evidence as session_tests
from tracer.tests._tdb_seed import seed_spans
from tracer.tests.test_recording_responses_tracer import (
    _statement_kind,
    _trace_list_response,
    _trace_rows,
)
from tracer.tests.test_simulation_call_recordings import (
    ALL_URLS,
    CALL_URL,
    CHILD_ATTRIBUTES,
    OTHER_KEY,
    _call_with_own_urls,
    _trace_row,
    linked_attributes,
    linked_call,
)
from tracer.tests.test_simulation_call_recordings_lists import (
    CONVERSATION_ONLY,
    _Seeded,
    _value_suggestions,
)

pytestmark = [pytest.mark.integration, pytest.mark.django_db]


# --- Shared: faults at the evidence executor --------------------------------------


class EvidenceFaults:
    """Stands in for ``simulation_recordings.evidence_execute``.

    Every statement is passed on to ``base`` unless a fault applies to it.
    ``statement`` is the kind the faults act on: ``"resource_mark"``,
    ``"probe"``, ``"evidence"`` or ``"provenance"``, or several of them. With
    ``error`` set, each such statement raises it. A statement over a trace of
    ``overrun`` passes the memory limit, whether it lists one trace or several.
    A statement answers no row of the traces in ``dropped``. Only the
    statements that list trace keys (``ev_key_traces``) are touched. ``sent``
    records every such statement as ``(kind, trace ids)``, ``fired`` those a
    fault acted on.
    """

    def __init__(
        self, base: Callable[..., Any], statement: str | tuple[str, ...] = "evidence"
    ) -> None:
        self.base = base
        self.acts_on = (statement,) if isinstance(statement, str) else statement
        self.error: Exception | None = None
        self.overrun: set[str] = set()
        self.dropped: set[str] = set()
        self.sent: list[tuple[str, tuple[str, ...]]] = []
        self.fired: list[tuple[str, tuple[str, ...]]] = []

    def __call__(
        self,
        sql: str,
        params: dict[str, Any],
        settings: dict[str, Any],
        timeout_ms: int,
    ) -> list[dict[str, Any]]:
        if "ev_key_traces" not in params:
            return self.base(sql, params, settings, timeout_ms)
        kind = _statement_kind(sql)
        listed = tuple(params["ev_key_traces"])
        self.sent.append((kind, listed))
        acts = kind in self.acts_on
        if acts and self.error is not None:
            self.fired.append((kind, listed))
            raise self.error
        if acts and self.overrun.intersection(listed):
            self.fired.append((kind, listed))
            raise cap_overrun()
        rows = self.base(sql, params, settings, timeout_ms)
        if not (acts and self.dropped):
            return rows
        kept = [row for row in rows if str(row["ev_trace_id"]) not in self.dropped]
        if len(kept) != len(rows):
            self.fired.append((kind, listed))
        return kept

    def statements(self) -> list[str]:
        """The kind of each statement sent, in the order sent."""
        return [kind for kind, _ in self.sent]

    def listed(self, kind: str) -> list[tuple[str, ...]]:
        """The traces each statement of ``kind`` listed, in the order sent."""
        return [traces for sent, traces in self.sent if sent == kind]


def cap_overrun() -> Exception:
    """The server's memory limit: the one failure a one-trace read turns into
    strict mode. TrajectDB has one code for it, so a statement too large for
    the server and a server that is full read alike, and both withhold."""
    return TrajectDbRateLimitError("memory limit exceeded", status=400, code=241)


def deadline_error() -> Exception:
    return ReadDeadlineExceeded("read deadline exceeded")


def store_error() -> Exception:
    """A store error that is no overrun: the server cannot answer now."""
    return TrajectDbUnavailableError("busy", status=503)


FAILURES: dict[str, Callable[[], Exception]] = {
    "deadline": deadline_error,
    "store": store_error,
}
# The statements that decide a trace, in the order sent, and those of them that
# say what it names: a failure of either leaves the page without a verdict.
READ = ["probe", "evidence", "provenance"]
NAMING = ["evidence", "provenance"]
# What a page of trace rows asks where nothing else starts the read.
MARKS = ["resource_mark", "provenance"]


def install_faults(
    monkeypatch, statement: str | tuple[str, ...] = "evidence"
) -> EvidenceFaults:
    faults = EvidenceFaults(simulation_recordings.evidence_execute, statement)
    monkeypatch.setattr(simulation_recordings, "evidence_execute", faults)
    return faults


def forget_organization(monkeypatch) -> None:
    """Make the request's organization unknown to the gate: every read path
    asks ``request_organization`` when it runs."""
    monkeypatch.setattr(
        simulation_recordings, "request_organization", lambda request: None
    )


def recording_key_urls(node: Any) -> list[tuple[str, Any]]:
    """Every value that holds a URL under a recording-named key, nested too."""
    found: list[tuple[str, Any]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            text = json.dumps(value, default=str)
            if "record" in str(key).lower() and "://" in text:
                found.append((str(key), value))
            found.extend(recording_key_urls(value))
    elif isinstance(node, list):
        for item in node:
            found.extend(recording_key_urls(item))
    return found


def assert_no_url(row: Any) -> None:
    """No ``://`` anywhere in ``row`` and no URL under a recording-named key
    (an empty value and an absent one both mean no URL)."""
    assert "://" not in json.dumps(row, default=str)
    assert recording_key_urls(row) == []


def holds_a_url(rows: list[dict[str, Any]]) -> bool:
    return any("://" in json.dumps(row, default=str) for row in rows)


# --- Shared: the surfaces that read the trace store --------------------------------


class Surface(NamedTuple):
    """One list or export of the voice and trace pages.

    ``fetch(client, seeded, only_roots)`` sends the request; ``parse`` turns
    a 200 answer into rows; ``trace_column`` names the column holding a
    row's trace id; ``root_type`` is the observation type of the roots the
    page reads; ``run`` marks the list that reads one run (project version).
    """

    name: str
    root_type: str
    trace_column: str
    fetch: Callable[..., Any]
    parse: Callable[[Any], list[dict[str, Any]]]
    run: bool = False


def _json_rows(key: str) -> Callable[[Any], list[dict[str, Any]]]:
    def parse(response) -> list[dict[str, Any]]:
        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        return list(body.get("result", body)[key])

    return parse


def _csv_rows(response) -> list[dict[str, Any]]:
    assert response.status_code == status.HTTP_200_OK, response.content
    body = (
        b"".join(response.streaming_content)
        if getattr(response, "streaming", False)
        else response.content
    ).decode()
    return list(csv.DictReader(io.StringIO(body)))


def _list_body(seeded, **extra) -> dict[str, Any]:
    return {
        "project_id": str(seeded.project.id),
        "page_size": 25,
        "cursor_mode": True,
        "filters": seeded.time_filter(),
        **extra,
    }


def _fetch_voice(client, seeded, only_roots=False):
    return client.post(
        "/tracer/trace/list_voice_calls/", _list_body(seeded), format="json"
    )


def _fetch_spans(client, seeded, only_roots=False):
    body = _list_body(seeded)
    if only_roots:
        body["filters"] = [*body["filters"], CONVERSATION_ONLY]
    return client.post(
        "/tracer/observation-span/list_spans_observe/", body, format="json"
    )


def _fetch_traces(client, seeded, only_roots=False):
    return client.post(
        "/tracer/trace/list_traces_of_session/",
        _list_body(seeded, simulation_filter=SIMULATION_FILTER_INCLUDE),
        format="json",
    )


def _fetch_run_traces(client, seeded, only_roots=False):
    return client.post(
        "/tracer/trace/list_traces/",
        {
            "project_version_id": str(seeded.project_version.id),
            "page_size": 25,
            "filters": seeded.time_filter(),
        },
        format="json",
    )


def _fetch_span_export(client, seeded, only_roots=False):
    filters = seeded.time_filter()
    if only_roots:
        filters = [*filters, CONVERSATION_ONLY]
    return client.get(
        "/tracer/observation-span/get_spans_export_data/",
        {"project_id": str(seeded.project.id), "filters": json.dumps(filters)},
    )


def _fetch_voice_export(client, seeded, only_roots=False):
    return client.get(
        "/tracer/trace/get_trace_export_data/",
        {
            "project_id": str(seeded.project.id),
            "filters": json.dumps(seeded.time_filter()),
            "attribute_keys": json.dumps(
                ["conversation.recording.stereo", OTHER_KEY, "call.status"]
            ),
        },
    )


def _fetch_trace_export(client, seeded, only_roots=False):
    return client.get(
        "/tracer/trace/get_trace_export_data/",
        {
            "project_id": str(seeded.project.id),
            "filters": json.dumps(seeded.time_filter()),
        },
    )


SURFACES = [
    Surface(
        "span-list",
        "conversation",
        "trace_id",
        _fetch_spans,
        _json_rows("table"),
    ),
    Surface(
        "span-export",
        "conversation",
        "trace_id",
        _fetch_span_export,
        _csv_rows,
    ),
    Surface(
        "trace-list",
        "conversation",
        "trace_id",
        _fetch_traces,
        _json_rows("table"),
    ),
    Surface(
        "voice-list",
        "conversation",
        "trace_id",
        _fetch_voice,
        _json_rows("results"),
    ),
    Surface(
        "voice-export",
        "conversation",
        "ID",
        _fetch_voice_export,
        _csv_rows,
    ),
    Surface(
        "trace-export",
        "chain",
        "trace_id",
        _fetch_trace_export,
        _csv_rows,
    ),
    Surface(
        "run-trace-list",
        "chain",
        "trace_id",
        _fetch_run_traces,
        _json_rows("table"),
        run=True,
    ),
]


def surface_id(surface: Surface) -> str:
    return surface.name


@pytest.fixture
def env(request, monkeypatch):
    """``env(surface)``: the seeding helper of the project the surface reads.

    The trace export leaves simulated traces out by default; it reads them
    in here, so the linked rows reach it."""
    made: list[_Seeded] = []

    def make(surface: Surface) -> _Seeded:
        if surface.run:
            seeded = _Seeded(
                request.getfixturevalue("project"),
                request.getfixturevalue("project_version"),
            )
        else:
            seeded = _Seeded(request.getfixturevalue("observe_project"))
        if surface.name == "trace-export":
            monkeypatch.setattr(
                "tracer.views.trace.resolve_simulation_filter",
                lambda *_args, **_kwargs: SIMULATION_FILTER_INCLUDE,
            )
        made.append(seeded)
        return seeded

    yield make
    cache.clear()


def seed_trace(
    seeded: _Seeded,
    surface: Surface,
    name: str,
    attributes: dict[str, Any],
    *,
    children: int = 0,
    last: dict[str, Any] | None = None,
) -> str:
    """A trace named ``name`` whose root holds ``attributes``, with
    ``children`` ordinary child spans and then a last child span holding
    ``last`` when given. The children start an hour before the root, so the
    roots are the newest spans of the window. Returns the trace id."""
    kids: list[dict[str, Any]] = [{"tts.voice": "alloy"} for _ in range(children)]
    if last is not None:
        kids.append(last)
    return seeded.add(
        name,
        attributes,
        surface.root_type,
        children=kids,
        children_started=seeded.start - timedelta(hours=1),
    )


def fetch(surface: Surface, client, seeded: _Seeded, *, only_roots: bool = False):
    cache.clear()
    return surface.fetch(client, seeded, only_roots)


def served_rows(
    surface: Surface, client, seeded: _Seeded, *, only_roots: bool = False
) -> dict[str, list[dict[str, Any]]]:
    """The rows of a 200 page, grouped by the name of their trace."""
    rows = surface.parse(fetch(surface, client, seeded, only_roots=only_roots))
    names = {trace: name for name, trace in seeded.trace_ids.items()}
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        name = names.get(str(row.get(surface.trace_column)))
        if name is not None:
            grouped.setdefault(name, []).append(row)
    return grouped


def assert_strict(rows: list[dict[str, Any]]) -> None:
    """A trace served in strict mode: its rows are served, still hold what is
    not a URL, and hold no URL at all."""
    assert rows
    assert any(row.get("call.status") == "ended" for row in rows)
    for row in rows:
        assert_no_url(row)


def assert_stored(rows: list[dict[str, Any]]) -> None:
    """A trace served as stored: its recording is there."""
    assert rows
    assert any(row.get("conversation.recording.stereo") == STEREO_URL for row in rows)


def assert_unavailable_answer(response) -> None:
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "service_unavailable"
    assert "://" not in response.content.decode()


# --- 5.8: a failed read serves nothing ---------------------------------------------


@pytest.mark.parametrize("statement", NAMING)
@pytest.mark.parametrize("failure", list(FAILURES))
@pytest.mark.parametrize("surface", SURFACES, ids=surface_id)
def test_evidence_failure_never_serves_urls(
    auth_client, env, organization, workspace, monkeypatch, surface, failure, statement
):
    seeded = env(surface)
    call = linked_call(organization, workspace, "full")
    seed_trace(seeded, surface, "linked", linked_attributes(call.id))
    seed_trace(seeded, surface, "other", linked_attributes(None))
    faults = install_faults(monkeypatch, statement)

    # Keep twin: with no fault every trace is served as stored.
    served = served_rows(surface, auth_client, seeded)
    assert_stored(served["linked"])
    assert_stored(served["other"])
    assert set(faults.statements()) == set(READ)

    faults.error = FAILURES[failure]()
    response = fetch(surface, auth_client, seeded)

    assert_unavailable_answer(response)
    assert faults.fired
    assert {kind for kind, _ in faults.fired} == {statement}


# --- 5.8b: one trace's own cap overrun ---------------------------------------------


@pytest.mark.parametrize("statement", ["probe", "evidence"])
@pytest.mark.parametrize("surface", SURFACES, ids=surface_id)
def test_evidence_cap_overrun_withholds_only_that_trace(
    auth_client, env, organization, workspace, monkeypatch, surface, statement
):
    seeded = env(surface)
    call = linked_call(organization, workspace, "full")
    big = seed_trace(seeded, surface, "big", linked_attributes(call.id), children=2)
    other = seed_trace(seeded, surface, "other", linked_attributes(call.id))
    faults = install_faults(monkeypatch, statement)

    # Keep twin: both traces link a call that keeps its recordings.
    served = served_rows(surface, auth_client, seeded)
    assert_stored(served["big"])
    assert_stored(served["other"])

    faults.overrun = {big}
    faults.sent.clear()
    served = served_rows(surface, auth_client, seeded)

    # No 503: that trace is strict, the rest of the page is served as stored.
    assert_strict(served["big"])
    assert_stored(served["other"])
    # The statement over both traces overran, and each trace was then read on
    # its own: only the trace's own statement overran again.
    listed = [traces for kind, traces in faults.sent if kind == statement]
    if statement == "probe":
        assert any(set(traces) == {big, other} for traces in listed)
    assert (big,) in listed
    assert (other,) in listed
    assert faults.fired
    assert all(big in traces for _kind, traces in faults.fired)


# --- 5.8c: a trace over the evidence bound -----------------------------------------


@pytest.mark.parametrize("surface", SURFACES, ids=surface_id)
def test_trace_over_the_evidence_bound_is_withheld_without_failing_the_page(
    auth_client, env, organization, workspace, monkeypatch, surface
):
    seeded = env(surface)
    call = linked_call(organization, workspace, "full")
    seed_trace(seeded, surface, "big", linked_attributes(call.id), children=2)
    seed_trace(seeded, surface, "small", linked_attributes(call.id))

    # Keep twin: within the bound both are served as stored.
    served = served_rows(surface, auth_client, seeded)
    assert_stored(served["big"])
    assert_stored(served["small"])

    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 2)
    served = served_rows(surface, auth_client, seeded)

    assert_strict(served["big"])
    assert_stored(served["small"])


# --- 5.8d: the executor drops one trace ----------------------------------------------


@pytest.mark.parametrize("statement", ["probe", "evidence"])
@pytest.mark.parametrize("surface", SURFACES, ids=surface_id)
def test_missing_evidence_row_fails_closed(
    auth_client, env, organization, workspace, monkeypatch, surface, statement
):
    seeded = env(surface)
    call = linked_call(organization, workspace, "full")
    target = seed_trace(seeded, surface, "target", linked_attributes(call.id))
    seed_trace(seeded, surface, "other", linked_attributes(call.id))
    faults = install_faults(monkeypatch, statement)

    # Keep twin: with every row answered, both are served as stored.
    served = served_rows(surface, auth_client, seeded)
    assert_stored(served["target"])
    assert_stored(served["other"])

    faults.dropped = {target}
    response = fetch(surface, auth_client, seeded)

    # A trace of the page the read decided nothing of reaches no verdict: the
    # page takes its unavailable path, whatever the other traces hold.
    assert_unavailable_answer(response)
    assert faults.fired


# --- 5.8f: a link that resolves to no call, and an unknown organization ------------


@pytest.mark.parametrize("surface", SURFACES, ids=surface_id)
def test_unresolved_link_withholds(auth_client, env, organization, workspace, surface):
    seeded = env(surface)
    call = linked_call(organization, workspace, "full")
    seed_trace(seeded, surface, "resolved", linked_attributes(call.id))
    seed_trace(seeded, surface, "unresolved", linked_attributes(uuid.uuid4()))
    seed_trace(seeded, surface, "other", linked_attributes(None))

    served = served_rows(surface, auth_client, seeded)

    # A call id that names no call of the organization cannot be checked.
    assert_strict(served["unresolved"])
    # Keep twins: a link to a call that keeps its recordings, and no link.
    assert_stored(served["resolved"])
    assert_stored(served["other"])


@pytest.mark.parametrize("surface", SURFACES, ids=surface_id)
def test_unknown_organization_with_evidence_withholds_large_trace(
    auth_client, env, organization, workspace, monkeypatch, surface
):
    seeded = env(surface)
    call = linked_call(organization, workspace, "full")
    # 1,500 spans, the only link on the last of them.
    seed_trace(
        seeded,
        surface,
        "large",
        linked_attributes(None),
        children=1_498,
        last={SIMULATION_MARK_KEY: str(call.id)},
    )
    seed_trace(seeded, surface, "other", linked_attributes(None))

    # Keep twin: the organization is known and the link names its call, which
    # keeps its recordings.
    served = served_rows(surface, auth_client, seeded, only_roots=True)
    assert_stored(served["large"])
    assert_stored(served["other"])

    forget_organization(monkeypatch)
    served = served_rows(surface, auth_client, seeded, only_roots=True)

    # No link can be checked: any evidence withholds the trace. A trace with
    # no evidence is still served as stored.
    assert_strict(served["large"])
    assert_stored(served["other"])


# --- 5.8h: a page of traces near the bound -----------------------------------------


@pytest.mark.parametrize("surface", SURFACES, ids=surface_id)
def test_page_of_traces_near_the_bound_is_served_without_503(
    auth_client, env, organization, workspace, monkeypatch, surface
):
    seeded = env(surface)
    call = linked_call(organization, workspace, "full")
    # Traces of 4, 3, 2 and 1 rows; none is over the bound of 4.
    sizes = {"rows-4": 4, "rows-3": 3, "rows-2": 2, "rows-1": 1}
    for name, rows in sizes.items():
        seed_trace(seeded, surface, name, linked_attributes(call.id), children=rows - 1)

    # Keep twin: within the budget every trace is served as stored.
    served = served_rows(surface, auth_client, seeded)
    assert set(served) == set(sizes)
    for rows in served.values():
        assert_stored(rows)

    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 4)
    # Room for fewer rows than the page holds (10): the largest are set aside
    # first, until the rest fit.
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_PAGE_ROWS", 5)
    chosen = []
    for _ in range(2):
        served = served_rows(surface, auth_client, seeded)
        chosen.append({name for name, rows in served.items() if not holds_a_url(rows)})

    assert chosen[0] == {"rows-4", "rows-3"}
    assert chosen[1] == chosen[0]
    assert_strict(served["rows-4"])
    assert_strict(served["rows-3"])
    assert_stored(served["rows-2"])
    assert_stored(served["rows-1"])


# --- The trace row list and the trace comparison (rows from Postgres) -------------


# Every recording a trace row of ``_trace_row`` or a span of
# ``linked_attributes`` holds, and the linked call's own.
WITHHELD_URLS = (CALL_URL, *ALL_URLS)

# Where a trace links its call: its root span, a child span, or the trace row's
# own metadata.
LINK_PLACES = ("root", "child", "row-metadata")


@pytest.fixture
def header_store(monkeypatch) -> EvidenceFaults:
    """The faults in front of the store the trace rows are decided by."""
    return install_faults(monkeypatch)


def _add_trace(project, name, spans, row=None, project_version=None) -> str:
    """A Postgres trace row named ``name`` holding ``row`` (``_trace_row`` where
    none is given), whose trace holds one span for each of ``spans`` (their
    attributes) in TrajectDB; none given, the store has no row of it."""
    from tracer.models.trace import Trace

    trace_id = str(uuid.uuid4())
    Trace.objects.create(
        id=trace_id,
        project=project,
        project_version=project_version,
        name=name,
        **(row or _trace_row()),
    )
    seeded = _Seeded(project, project_version)
    parent = None
    rows = []
    for attributes in spans:
        rows.append(seeded._span(trace_id, parent, "llm", attributes, seeded.start))
        parent = parent or rows[0]["id"]
    if rows:
        seed_spans(rows)
    return trace_id


def _linked_trace(project, name, call_id, place) -> dict[str, Any]:
    """A trace row linked to ``call_id`` at ``place``; returns the row as
    stored."""
    spans = [linked_attributes(call_id if place == "root" else None)]
    if place == "child":
        spans.append({**CHILD_ATTRIBUTES, SIMULATION_MARK_KEY: str(call_id)})
    row = _trace_row()
    if place == "row-metadata":
        row["metadata"] = {**row["metadata"], "call_execution_id": str(call_id)}
    _add_trace(project, name, spans, row)
    return row


def _compare(client, versions):
    return client.post(
        "/tracer/trace/compare_traces/",
        {"project_version_ids": [str(version.id) for version in versions]},
        format="json",
    )


def assert_served_as_stored(row, stored=None) -> None:
    stored = stored or _trace_row()
    assert row["metadata"] == stored["metadata"]
    assert row["input"] == stored["input"]
    assert row["output"] == stored["output"]


def assert_no_recording(row) -> None:
    served = json.dumps(row, default=str)
    for url in WITHHELD_URLS:
        assert url not in served
    # Everything that is not a recording is served as before.
    assert row["metadata"]["note"] == "kept"
    assert row["input"]["transcript"] == "hello"
    assert "done" in json.dumps(row["output"], default=str)


def assert_unavailable(response) -> None:
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "service_unavailable"
    served = response.content.decode()
    for url in WITHHELD_URLS:
        assert url not in served


def header_rows(client, project):
    cache.clear()
    return _trace_rows(client, project)


def assert_header_strict(row) -> None:
    """A trace row served in strict mode: no URL at all, the rest as stored."""
    assert_no_recording(row)
    assert_no_url(row)


def spans_of(size: int, *attributes: dict[str, Any]) -> list[dict[str, Any]]:
    """``size`` spans of a trace: ``attributes`` first, then spans naming
    nothing."""
    assert size >= len(attributes)
    return [*attributes, *({} for _ in range(size - len(attributes)))]


@pytest.mark.parametrize("statement", NAMING)
@pytest.mark.parametrize("failure", list(FAILURES))
def test_evidence_failure_never_serves_urls_on_the_trace_row_list(
    auth_client,
    observe_project,
    organization,
    workspace,
    header_store,
    failure,
    statement,
):
    call = _call_with_own_urls(organization, workspace, "full")
    _add_trace(observe_project, "linked", [linked_attributes(call.id)])
    # Keep twin: with no fault the row is served as stored, after the whole read.
    assert_served_as_stored(header_rows(auth_client, observe_project)["linked"])
    assert header_store.statements() == READ

    header_store.sent.clear()
    header_store.acts_on = (statement,)
    header_store.error = FAILURES[failure]()
    cache.clear()
    response = _trace_list_response(auth_client, observe_project)

    assert_unavailable(response)
    assert "://" not in response.content.decode()
    assert header_store.statements() == READ[: READ.index(statement) + 1]


@pytest.mark.parametrize("statement", ["probe", "evidence"])
def test_evidence_cap_overrun_withholds_only_that_trace_on_the_trace_row_list(
    auth_client, observe_project, organization, workspace, header_store, statement
):
    call = _call_with_own_urls(organization, workspace, "full")
    big = _add_trace(observe_project, "big", [linked_attributes(call.id)])
    other = _add_trace(observe_project, "other", [linked_attributes(call.id)])
    header_store.acts_on = (statement,)
    # Keep twin: both link a call that keeps its recordings.
    rows = header_rows(auth_client, observe_project)
    assert_served_as_stored(rows["big"])
    assert_served_as_stored(rows["other"])

    header_store.overrun = {big}
    header_store.sent.clear()
    rows = header_rows(auth_client, observe_project)

    # No 503: that trace is strict, the other row is served as stored.
    assert_header_strict(rows["big"])
    assert_served_as_stored(rows["other"])
    listed = header_store.listed(statement)
    if statement == "probe":
        assert any(set(traces) == {big, other} for traces in listed)
    assert (big,) in listed
    assert (other,) in listed


def test_trace_over_the_evidence_bound_is_withheld_on_the_trace_row_list(
    auth_client, observe_project, organization, workspace, header_store, monkeypatch
):
    call = _call_with_own_urls(organization, workspace, "full")
    _add_trace(
        observe_project,
        "big",
        spans_of(3, linked_attributes(call.id)),
    )
    _add_trace(observe_project, "small", [linked_attributes(call.id)])
    # Keep twin: within the bound both are served as stored.
    rows = header_rows(auth_client, observe_project)
    assert_served_as_stored(rows["big"])
    assert_served_as_stored(rows["small"])

    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 2)
    header_store.sent.clear()
    rows = header_rows(auth_client, observe_project)

    assert_header_strict(rows["big"])
    assert_served_as_stored(rows["small"])
    # The trace over the bound is counted and not read.
    read = {trace for traces in header_store.listed("evidence") for trace in traces}
    assert len(read) == 1


def test_page_of_trace_rows_near_the_bound_is_served_without_503(
    auth_client, observe_project, organization, workspace, header_store, monkeypatch
):
    call = _call_with_own_urls(organization, workspace, "full")
    sizes = {"rows-4": 4, "rows-3": 3, "rows-2": 2, "rows-1": 1}
    for name, size in sizes.items():
        _add_trace(
            observe_project,
            name,
            spans_of(size, linked_attributes(call.id)),
        )
    # Keep twin: within the budget every row is served as stored.
    rows = header_rows(auth_client, observe_project)
    for name in sizes:
        assert_served_as_stored(rows[name])

    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 4)
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_PAGE_ROWS", 5)
    chosen = []
    for _ in range(2):
        rows = header_rows(auth_client, observe_project)
        chosen.append(
            {name for name in sizes if "://" not in json.dumps(rows[name], default=str)}
        )

    assert chosen[0] == {"rows-4", "rows-3"}
    assert chosen[1] == chosen[0]
    assert_header_strict(rows["rows-4"])
    assert_header_strict(rows["rows-3"])
    assert_served_as_stored(rows["rows-2"])
    assert_served_as_stored(rows["rows-1"])


def test_trace_header_with_a_link_and_no_evidence_row_is_strict(
    auth_client, observe_project, organization, workspace, header_store
):
    # The link names a call that keeps its recordings, so the row's own link
    # would keep it: it is strict because its trace has no row in the store.
    call = _call_with_own_urls(organization, workspace, "full")
    linked = _trace_row()
    linked["metadata"] = {**linked["metadata"], "call_execution_id": str(call.id)}
    _add_trace(observe_project, "no-rows", [], linked)
    _add_trace(observe_project, "read", [{"call.status": "ended"}], linked)

    rows = header_rows(auth_client, observe_project)

    assert_header_strict(rows["no-rows"])
    # Keep twin: the same header over a trace whose rows were read.
    assert_served_as_stored(rows["read"], linked)


def test_trace_header_with_no_link_and_no_evidence_row_is_strict(
    auth_client, observe_project, organization, workspace, header_store
):
    # The header names no call and holds recording URLs; the organization has
    # a call, so a trace the store holds no row of may link one.
    linked_call(organization, workspace, "full")
    _add_trace(observe_project, "no-rows", [])
    _add_trace(observe_project, "read", [{"call.status": "ended"}])

    rows = header_rows(auth_client, observe_project)

    assert_header_strict(rows["no-rows"])
    assert_served_as_stored(rows["read"])


def test_trace_header_with_no_link_and_no_evidence_row_is_stored_without_calls(
    auth_client, observe_project, header_store
):
    # The control of the test above: with no call in the organization only the
    # resource mark probe is sent, with what its spans named before, no trace is
    # read, and the header is served as stored.
    _add_trace(observe_project, "no-rows", [])

    rows = header_rows(auth_client, observe_project)

    assert_served_as_stored(rows["no-rows"])
    assert header_store.statements() == MARKS


def test_resource_mark_probe_cap_overrun_starts_the_read_on_the_trace_row_list(
    auth_client, observe_project, header_store
):
    # No simulation call in the organization, and no trace is marked anywhere:
    # the store holds no resource mark at all. Only the cap overrun of the
    # resource mark probe over one trace can mark it, and so start the evidence
    # read, which sets that trace aside in strict mode.
    big = _add_trace(observe_project, "big", [{"call.status": "ended"}])
    _add_trace(observe_project, "plain", [{"call.status": "ended"}])
    # Keep twin: with no overrun both rows are served as stored, and only the
    # resource mark probe is sent.
    rows = header_rows(auth_client, observe_project)
    assert_served_as_stored(rows["big"])
    assert_served_as_stored(rows["plain"])
    assert header_store.statements() == MARKS

    # The resource mark probe over the trace overruns too, as the evidence
    # statement does.
    header_store.acts_on = ("resource_mark", "evidence")
    header_store.overrun = {big}
    header_store.sent.clear()
    rows = header_rows(auth_client, observe_project)

    # No 503: the overrun trace is strict, the other row is served as stored.
    assert_header_strict(rows["big"])
    assert_served_as_stored(rows["plain"])
    assert "://" in json.dumps(rows["plain"], default=str)
    listed = header_store.listed("resource_mark")
    assert any(set(traces) == {big} for traces in listed)
    # The overrun started the evidence read of the page.
    assert "evidence" in header_store.statements()
    assert big in {t for traces in header_store.listed("evidence") for t in traces}


@pytest.mark.parametrize("place", LINK_PLACES)
def test_unresolved_link_withholds_on_the_trace_row_list(
    auth_client, observe_project, organization, workspace, header_store, place
):
    call = _call_with_own_urls(organization, workspace, "full")
    resolved = _linked_trace(observe_project, "resolved", call.id, place)
    _linked_trace(observe_project, "unresolved", uuid.uuid4(), place)
    _add_trace(observe_project, "other", [linked_attributes(None)])

    rows = header_rows(auth_client, observe_project)

    # A call id that names no call of the organization cannot be checked.
    assert_header_strict(rows["unresolved"])
    # Keep twins: a link to a call that keeps its recordings, and no link.
    assert_served_as_stored(rows["resolved"], resolved)
    assert_served_as_stored(rows["other"])


def test_unknown_organization_with_evidence_withholds_large_trace_on_the_trace_row_list(
    auth_client, observe_project, organization, workspace, header_store, monkeypatch
):
    call = _call_with_own_urls(organization, workspace, "full")
    # 1,500 spans, the only link on the last of them.
    large = [
        linked_attributes(None),
        *spans_of(1_498),
        {SIMULATION_MARK_KEY: str(call.id)},
    ]
    _add_trace(observe_project, "large", large)
    _add_trace(observe_project, "other", [linked_attributes(None)])
    assert len(large) == 1_500

    # Keep twin: the organization is known and the link names its call.
    rows = header_rows(auth_client, observe_project)
    assert_served_as_stored(rows["large"])
    assert_served_as_stored(rows["other"])

    forget_organization(monkeypatch)
    rows = header_rows(auth_client, observe_project)

    assert_header_strict(rows["large"])
    assert_served_as_stored(rows["other"])


def _two_versions(project, project_version, first_spans, second_spans):
    """Two versions of the project, each with one trace row whose trace holds
    the given spans in the trace store."""
    from tracer.models.project_version import ProjectVersion

    second = ProjectVersion.objects.create(
        project=project, name="Second Run", version="v2", metadata={}
    )
    for version, spans in ((project_version, first_spans), (second, second_spans)):
        _add_trace(project, f"call-{version.version}", spans, project_version=version)
    return project_version, second


def test_evidence_failure_never_serves_urls_on_the_trace_comparison(
    auth_client, project, project_version, organization, workspace, header_store
):
    call = _call_with_own_urls(organization, workspace, "full")
    first, second = _two_versions(
        project,
        project_version,
        [linked_attributes(call.id)],
        [linked_attributes(call.id)],
    )
    # Keep twin: with no fault both versions are served as stored.
    response = _compare(auth_client, [first, second])
    assert response.status_code == status.HTTP_200_OK, response.content
    comparison = response.json()["result"]["trace_comparison"]
    assert_served_as_stored(comparison[str(first.id)])
    assert_served_as_stored(comparison[str(second.id)])

    header_store.error = deadline_error()
    response = _compare(auth_client, [first, second])

    assert_unavailable(response)
    assert "://" not in response.content.decode()


def test_trace_over_the_evidence_bound_is_withheld_on_the_trace_comparison(
    auth_client,
    project,
    project_version,
    organization,
    workspace,
    header_store,
    monkeypatch,
):
    call = _call_with_own_urls(organization, workspace, "full")
    first, second = _two_versions(
        project,
        project_version,
        spans_of(3, linked_attributes(call.id)),
        [linked_attributes(call.id)],
    )
    # Keep twin: within the bound both versions are served as stored.
    response = _compare(auth_client, [first, second])
    assert response.status_code == status.HTTP_200_OK, response.content
    comparison = response.json()["result"]["trace_comparison"]
    assert_served_as_stored(comparison[str(first.id)])

    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 2)
    response = _compare(auth_client, [first, second])

    assert response.status_code == status.HTTP_200_OK, response.content
    comparison = response.json()["result"]["trace_comparison"]
    assert_header_strict(comparison[str(first.id)])
    assert_served_as_stored(comparison[str(second.id)])


# --- The explorer, the value pickers and the smart filter -------------------------


@pytest.fixture
def seeded(observe_project):
    yield _Seeded(observe_project)
    cache.clear()


def kept_url(label: str) -> str:
    return f"https://files.example.test/{label}-{uuid.uuid4().hex[:8]}.wav"


def recent_trace(
    seeded: _Seeded,
    name: str,
    url: str,
    *,
    call_id: Any = None,
    rows: int = 2,
) -> dict[str, Any]:
    """A recent trace of ``rows`` spans, named ``name``, whose root holds
    ``url`` under a key that names no recording, in its attributes and its
    input. The first child span links the call ``call_id`` when given.
    Returns the root span."""
    started = datetime.now(UTC) - timedelta(minutes=3)
    trace_id = str(uuid.uuid4())
    root = seeded._span(
        trace_id,
        None,
        "chain",
        {OTHER_KEY: url, "call.status": "ended"},
        started,
    )
    root["input"] = f"Listen at {url} for details"
    spans = [root]
    for index in range(rows - 1):
        attributes: dict[str, Any] = {"tts.voice": "alloy"}
        if index == 0 and call_id is not None:
            attributes = {SIMULATION_MARK_KEY: str(call_id)}
        spans.append(seeded._span(trace_id, root["id"], "tts", attributes, started))
    seed_spans(spans)
    cache.clear()
    seeded.trace_ids[name] = trace_id
    return root


def fetch_span(span_id: str, organization, workspace):
    """The span the explorer serves; ``None`` where it serves none."""
    from ai_tools.tools.web.trace_explorer import _fetch_full_span
    from tfc.middleware.workspace_context import workspace_context

    with workspace_context(workspace, organization=organization):
        return _fetch_full_span(span_id)


def assert_explorer_strict(span: Any, url: str) -> None:
    assert span is not None
    assert span["span_attributes"]["call.status"] == "ended"
    assert_no_url(span)
    assert url not in json.dumps(span, default=str)


def assert_explorer_stored(span: Any, url: str) -> None:
    assert span is not None
    assert span["span_attributes"][OTHER_KEY] == url
    assert url in span["input"]


@pytest.mark.parametrize("statement", NAMING)
@pytest.mark.parametrize("failure", list(FAILURES))
def test_evidence_failure_never_serves_urls_on_the_explorer(
    seeded, organization, workspace, monkeypatch, failure, statement
):
    call = linked_call(organization, workspace, "full")
    url = kept_url("kept")
    root = recent_trace(seeded, "kept", url, call_id=call.id)
    faults = install_faults(monkeypatch, statement)
    # Keep twin: with no fault the span is served as stored.
    assert_explorer_stored(fetch_span(root["id"], organization, workspace), url)
    assert set(faults.statements()) == set(READ)

    faults.error = FAILURES[failure]()

    assert fetch_span(root["id"], organization, workspace) is None
    assert faults.fired


@pytest.mark.parametrize("statement", ["probe", "evidence"])
def test_evidence_cap_overrun_withholds_only_that_trace_on_the_explorer(
    seeded, organization, workspace, monkeypatch, statement
):
    call = linked_call(organization, workspace, "full")
    big_url, other_url = kept_url("big"), kept_url("other")
    big = recent_trace(seeded, "big", big_url, call_id=call.id, rows=3)
    other = recent_trace(seeded, "other", other_url, call_id=call.id)
    faults = install_faults(monkeypatch, statement)
    # Keep twin: both are served as stored.
    assert_explorer_stored(fetch_span(big["id"], organization, workspace), big_url)
    assert_explorer_stored(fetch_span(other["id"], organization, workspace), other_url)

    faults.overrun = {seeded.trace_ids["big"]}

    # The span is served, in strict mode; the other trace is served as stored.
    assert_explorer_strict(fetch_span(big["id"], organization, workspace), big_url)
    assert_explorer_stored(fetch_span(other["id"], organization, workspace), other_url)
    assert faults.fired


def test_trace_over_the_evidence_bound_is_withheld_on_the_explorer(
    seeded, organization, workspace, monkeypatch
):
    call = linked_call(organization, workspace, "full")
    big_url, small_url = kept_url("big"), kept_url("small")
    big = recent_trace(seeded, "big", big_url, call_id=call.id, rows=3)
    small = recent_trace(seeded, "small", small_url, call_id=call.id)
    # Keep twin: within the bound both are served as stored.
    assert_explorer_stored(fetch_span(big["id"], organization, workspace), big_url)

    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 2)

    assert_explorer_strict(fetch_span(big["id"], organization, workspace), big_url)
    assert_explorer_stored(fetch_span(small["id"], organization, workspace), small_url)


@pytest.mark.parametrize("statement", ["probe", "evidence"])
def test_missing_evidence_row_serves_no_span_on_the_explorer(
    seeded, organization, workspace, monkeypatch, statement
):
    call = linked_call(organization, workspace, "full")
    url = kept_url("kept")
    root = recent_trace(seeded, "kept", url, call_id=call.id)
    faults = install_faults(monkeypatch, statement)
    # Keep twin: with every row answered the span is served as stored.
    assert_explorer_stored(fetch_span(root["id"], organization, workspace), url)

    faults.dropped = {seeded.trace_ids["kept"]}

    assert fetch_span(root["id"], organization, workspace) is None
    assert faults.fired


def test_unresolved_link_withholds_on_the_explorer(seeded, organization, workspace):
    call = linked_call(organization, workspace, "full")
    resolved_url, unresolved_url = kept_url("resolved"), kept_url("unresolved")
    resolved = recent_trace(seeded, "resolved", resolved_url, call_id=call.id)
    unresolved = recent_trace(
        seeded, "unresolved", unresolved_url, call_id=uuid.uuid4()
    )

    assert_explorer_strict(
        fetch_span(unresolved["id"], organization, workspace), unresolved_url
    )
    # Keep twin: a link to a call that keeps its recordings.
    assert_explorer_stored(
        fetch_span(resolved["id"], organization, workspace), resolved_url
    )


# The explorer serves nothing without an organization in its context, so the
# unknown-organization case has no explorer test.


def value_response_body(client, seeded, surface: str) -> str:
    """The raw answer of a value picker endpoint, whatever its status."""
    if surface == "dashboard":
        response = client.get(
            "/tracer/dashboard/filter_values/",
            {
                "project_ids": str(seeded.project.id),
                "metric_type": "custom_attribute",
                "metric_name": OTHER_KEY,
                "source": "traces",
            },
        )
    else:
        response = client.get(
            "/api/traces/span-attribute-values/",
            {"project_id": str(seeded.project.id), "key": OTHER_KEY},
        )
    return response.content.decode()


def read_selector(organization, seeded):
    from tracer.services.trajectdb.attribute_reads import AttributeReadSelector

    return AttributeReadSelector(
        typed_only=True,
        organization=organization,
        json_attribute_mode="arrays",
    ).read_values([str(seeded.project.id)], OTHER_KEY)


# The smart filter is not listed: it refuses a sampled value read as too broad by
# design, and a typed value read beside the JSON overflow lane is always a
# sample. Its gate is the shared attribute read selector path, covered by the
# selector, dashboard and attribute-values surfaces below.
PICKER_SURFACES = ("selector", "dashboard", "attribute-values")


def served_values(client, seeded, organization) -> dict[str, list[str]]:
    """The values each picker serves for the project's URL key, sorted: the
    attribute reader and both endpoints."""
    cache.clear()
    read = read_selector(organization, seeded)
    answers = {"selector": [row.value for row in read.rows]}
    for surface in ("dashboard", "attribute-values"):
        _response, values = _value_suggestions(client, seeded, surface)
        answers[surface] = values
    return {surface: sorted(values) for surface, values in answers.items()}


def assert_values_unavailable(client, seeded, organization, urls) -> None:
    """No verdict was reached for the values of ``urls`` (the page's only
    values): none is served anywhere, the reader says its page is incomplete,
    and the dashboard answers that the data is unavailable."""
    cache.clear()
    read = read_selector(organization, seeded)
    assert read.metadata.query_complete is False
    assert read.metadata.query_status == "degraded"
    assert read.metadata.query_error_code == "query_failed"
    assert [row.value for row in read.rows] == []
    dashboard = value_response_body(client, seeded, "dashboard")
    attribute_values = value_response_body(client, seeded, "attribute-values")
    for body in (dashboard, attribute_values):
        for url in urls:
            assert url not in body
    response = client.get(
        "/tracer/dashboard/filter_values/",
        {
            "project_ids": str(seeded.project.id),
            "metric_type": "custom_attribute",
            "metric_name": OTHER_KEY,
            "source": "traces",
        },
    )
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


@pytest.mark.parametrize("statement", NAMING)
@pytest.mark.parametrize("failure", list(FAILURES))
def test_evidence_failure_never_serves_urls_on_the_value_pickers(
    auth_client, seeded, organization, workspace, monkeypatch, failure, statement
):
    call = linked_call(organization, workspace, "full")
    url = kept_url("kept")
    recent_trace(seeded, "kept", url, call_id=call.id)
    faults = install_faults(monkeypatch, statement)
    # Keep twin: with no fault every picker serves the value.
    assert served_values(auth_client, seeded, organization) == {
        surface: [url] for surface in PICKER_SURFACES
    }

    faults.error = FAILURES[failure]()

    assert_values_unavailable(auth_client, seeded, organization, [url])
    assert faults.fired


@pytest.mark.parametrize("statement", ["probe", "evidence"])
def test_evidence_cap_overrun_withholds_only_that_trace_on_the_value_pickers(
    auth_client, seeded, organization, workspace, monkeypatch, statement
):
    call = linked_call(organization, workspace, "full")
    big_url, other_url = kept_url("big"), kept_url("other")
    recent_trace(seeded, "big", big_url, call_id=call.id, rows=3)
    recent_trace(seeded, "other", other_url, call_id=call.id)
    faults = install_faults(monkeypatch, statement)
    # Keep twin: both values are served.
    both = sorted([big_url, other_url])
    assert served_values(auth_client, seeded, organization) == dict.fromkeys(
        PICKER_SURFACES, both
    )

    faults.overrun = {seeded.trace_ids["big"]}

    # The value of the trace that overran is left out; the page is complete.
    assert served_values(auth_client, seeded, organization) == {
        surface: [other_url] for surface in PICKER_SURFACES
    }
    assert faults.fired


def test_trace_over_the_evidence_bound_is_withheld_on_the_value_pickers(
    auth_client, seeded, organization, workspace, monkeypatch
):
    call = linked_call(organization, workspace, "full")
    big_url, small_url = kept_url("big"), kept_url("small")
    recent_trace(seeded, "big", big_url, call_id=call.id, rows=3)
    recent_trace(seeded, "small", small_url, call_id=call.id)
    # Keep twin: within the bound both values are served.
    assert served_values(auth_client, seeded, organization)["selector"] == sorted(
        [big_url, small_url]
    )

    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 2)

    assert served_values(auth_client, seeded, organization) == {
        surface: [small_url] for surface in PICKER_SURFACES
    }


@pytest.mark.parametrize("statement", ["probe", "evidence"])
def test_missing_evidence_row_fails_closed_on_the_value_pickers(
    auth_client, seeded, organization, workspace, monkeypatch, statement
):
    call = linked_call(organization, workspace, "full")
    target_url = kept_url("target")
    recent_trace(seeded, "target", target_url, call_id=call.id)
    faults = install_faults(monkeypatch, statement)
    # Keep twin: with every row answered the value is served.
    assert served_values(auth_client, seeded, organization)["selector"] == [target_url]

    faults.dropped = {seeded.trace_ids["target"]}

    assert_values_unavailable(auth_client, seeded, organization, [target_url])
    assert faults.fired


def test_unresolved_link_withholds_on_the_value_pickers(
    auth_client, seeded, organization, workspace
):
    call = linked_call(organization, workspace, "full")
    resolved_url, unresolved_url = kept_url("resolved"), kept_url("unresolved")
    recent_trace(seeded, "resolved", resolved_url, call_id=call.id)
    recent_trace(seeded, "unresolved", unresolved_url, call_id=uuid.uuid4())

    answers = served_values(auth_client, seeded, organization)

    # Only the value of the trace that links a call that keeps its recordings.
    for surface in PICKER_SURFACES:
        assert answers[surface] == [resolved_url]


def test_unknown_organization_with_evidence_withholds_large_trace_on_the_value_pickers(
    seeded, organization, workspace
):
    call = linked_call(organization, workspace, "full")
    large_url, other_url = kept_url("large"), kept_url("other")
    # 1,500 spans, the only link on the second.
    recent_trace(seeded, "large", large_url, call_id=call.id, rows=1_500)
    recent_trace(seeded, "other", other_url)
    cache.clear()

    # Keep twin: the organization is known and the link names its call.
    known = sorted(row.value for row in read_selector(organization, seeded).rows)
    assert known == sorted([large_url, other_url])

    # The endpoints always name the request's organization; the attribute
    # reader is given none.
    cache.clear()
    unknown = read_selector(None, seeded)
    assert [row.value for row in unknown.rows] == [other_url]


def test_page_of_traces_near_the_bound_is_served_without_503_on_the_value_pickers(
    auth_client, seeded, organization, workspace, monkeypatch
):
    call = linked_call(organization, workspace, "full")
    sizes = {"rows-4": 4, "rows-3": 3, "rows-2": 2, "rows-1": 1}
    urls = {name: kept_url(name) for name in sizes}
    for name, size in sizes.items():
        recent_trace(seeded, name, urls[name], call_id=call.id, rows=size)
    # Keep twin: within the budget every value is served.
    assert served_values(auth_client, seeded, organization)["selector"] == sorted(
        urls.values()
    )

    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 4)
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_PAGE_ROWS", 5)
    chosen = []
    for _ in range(2):
        answers = served_values(auth_client, seeded, organization)
        for surface in PICKER_SURFACES:
            assert answers[surface] == answers["selector"]
        chosen.append(answers["selector"])

    # The largest traces are set aside first; every run makes the same choice.
    assert chosen[0] == sorted([urls["rows-2"], urls["rows-1"]])
    assert chosen[1] == chosen[0]


# --- The span detail by reference and the playground span context ----------------


def reference_reader(
    monkeypatch,
    organization,
    trace_spans: list[dict[str, Any]],
    statement: str = "evidence",
):
    """The recording gate of one child span whose trace holds ``trace_spans``
    in the trace store (their attributes), as the span detail by reference
    and the playground read it: ``read()`` returns the span as served and
    what the evidence read decided of its trace. Returns the faults, the
    trace id and ``read``."""
    trace_id = str(uuid.uuid4())
    project_id = str(uuid.uuid4())
    # Of the first reader of a test, so no fault of an earlier one is behind it.
    base = getattr(
        simulation_recordings.evidence_execute,
        "base",
        simulation_recordings.evidence_execute,
    )
    faults = EvidenceFaults(base, statement)
    monkeypatch.setattr(simulation_recordings, "evidence_execute", faults)
    seed_spans(
        session_tests.SessionStore.span(
            project_id, str(uuid.uuid4()), trace_id, attributes=attributes
        )
        for attributes in trace_spans
    )
    span = {"id": "child", "span_attributes": dict(CHILD_ATTRIBUTES), "metadata": {}}

    def read(read_organization=organization):
        evidence = trace_spans_for_run(
            trace_id, project_id, read_organization, span=span
        )
        return span_for_run(span, read_organization, trace_spans=evidence), evidence

    return faults, trace_id, read


def assert_reference_strict(served: dict[str, Any]) -> None:
    assert served["span_attributes"]["tts.voice"] == "alloy"
    assert_no_url(served)


def assert_reference_stored(served: dict[str, Any]) -> None:
    assert served["span_attributes"] == CHILD_ATTRIBUTES


@pytest.mark.parametrize("statement", NAMING)
@pytest.mark.parametrize("failure", list(FAILURES))
def test_evidence_failure_never_serves_urls_on_the_span_by_reference(
    organization, workspace, monkeypatch, failure, statement
):
    call = linked_call(organization, workspace, "full")
    faults, _trace, read = reference_reader(
        monkeypatch,
        organization,
        [linked_attributes(call.id), dict(CHILD_ATTRIBUTES)],
        statement,
    )
    # Keep twin: with no fault the span is served as stored.
    served, evidence = read()
    assert_reference_stored(served)
    assert not evidence.strict
    assert set(faults.statements()) == set(READ)

    faults.error = FAILURES[failure]()

    with pytest.raises(TraceSpansUnavailable):
        read()
    assert faults.fired


@pytest.mark.parametrize("statement", ["probe", "evidence"])
def test_evidence_cap_overrun_withholds_the_trace_on_the_span_by_reference(
    organization, workspace, monkeypatch, statement
):
    call = linked_call(organization, workspace, "full")
    faults, trace_id, read = reference_reader(
        monkeypatch,
        organization,
        [linked_attributes(call.id), dict(CHILD_ATTRIBUTES)],
        statement,
    )
    # Keep twin: both link a call that keeps its recordings.
    assert_reference_stored(read()[0])

    faults.overrun = {trace_id}
    served, evidence = read()

    # Strict mode, no failure: the span is served with no URL at all.
    assert evidence.strict is True
    assert_reference_strict(served)
    assert faults.fired


def test_trace_over_the_evidence_bound_is_withheld_on_the_span_by_reference(
    organization, workspace, monkeypatch
):
    call = linked_call(organization, workspace, "full")
    _faults, _trace, read = reference_reader(
        monkeypatch, organization, [linked_attributes(call.id), dict(CHILD_ATTRIBUTES)]
    )
    # Keep twin: within the bound the span is served as stored.
    assert_reference_stored(read()[0])

    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 1)
    served, evidence = read()

    assert evidence.strict is True
    assert_reference_strict(served)


@pytest.mark.parametrize("statement", ["probe", "evidence"])
def test_missing_evidence_row_fails_closed_on_the_span_by_reference(
    organization, workspace, monkeypatch, statement
):
    call = linked_call(organization, workspace, "full")
    faults, trace_id, read = reference_reader(
        monkeypatch,
        organization,
        [linked_attributes(call.id), dict(CHILD_ATTRIBUTES)],
        statement,
    )
    # Keep twin: with every row answered the span is served as stored.
    assert_reference_stored(read()[0])

    faults.dropped = {trace_id}

    with pytest.raises(TraceSpansUnavailable):
        read()
    assert faults.fired


def test_unresolved_link_withholds_on_the_span_by_reference(
    organization, workspace, monkeypatch
):
    call = linked_call(organization, workspace, "full")
    # Keep twin: the link names a call that keeps its recordings.
    _faults, _trace, resolved = reference_reader(
        monkeypatch, organization, [linked_attributes(call.id), dict(CHILD_ATTRIBUTES)]
    )
    assert_reference_stored(resolved()[0])

    _faults, _trace, unresolved = reference_reader(
        monkeypatch,
        organization,
        [linked_attributes(uuid.uuid4()), dict(CHILD_ATTRIBUTES)],
    )
    served, _evidence = unresolved()

    assert_reference_strict(served)


def test_unknown_organization_with_evidence_withholds_large_trace_on_the_span_reference(
    organization, workspace, monkeypatch
):
    call = linked_call(organization, workspace, "full")
    # 1,500 spans, the only link on the last of them.
    large = [
        linked_attributes(None),
        *({} for _ in range(1_498)),
        {SIMULATION_MARK_KEY: str(call.id)},
    ]
    _faults, _trace, read = reference_reader(monkeypatch, organization, large)
    # Keep twin: the organization is known and the link names its call.
    assert_reference_stored(read()[0])

    served, evidence = read(None)

    # No link can be checked: any evidence withholds the trace.
    assert evidence.elements
    assert_reference_strict(served)


# --- The session list ---------------------------------------------------------------


@pytest.fixture
def session_store() -> session_tests.SessionStore:
    return session_tests.SessionStore()


def serve_sessions(sessions, project, store, monkeypatch, organization=None):
    """One page of ``sessions`` through the session list view, in
    ``organization`` (none: the request names no organization)."""
    return session_tests.serve(
        sessions,
        project=project,
        execute=store.execute,
        monkeypatch=monkeypatch,
        organization=organization,
    )


def session_page(store, sizes: list[int]) -> tuple[str, list[str]]:
    """A project with one session of one trace for each of ``sizes``, that many
    spans long and naming nothing."""
    project = str(uuid.uuid4())
    sessions = session_tests.new_ids(len(sizes))
    for session, spans in zip(sessions, sizes, strict=True):
        store.trace(project, session, spans=spans)
    return project, sessions


@pytest.mark.parametrize("statement", ["probe", *NAMING])
@pytest.mark.parametrize("failure", list(FAILURES))
def test_evidence_failure_never_serves_urls_on_the_session_list(
    session_store, monkeypatch, statement, failure
):
    project, sessions = session_page(session_store, [1, 1])
    # Keep twin: with no fault every session is served as stored.
    outcome = serve_sessions(sessions, project, session_store, monkeypatch)
    assert session_tests.recordings(outcome) == dict.fromkeys(
        sessions, session_tests.STORED
    )

    session_store.fail = {statement: FAILURES[failure]()}
    outcome = serve_sessions(sessions, project, session_store, monkeypatch)

    assert outcome == session_tests.UNAVAILABLE
    assert session_store.kinds()[-1] == statement


def test_evidence_cap_overrun_withholds_every_session_of_the_page_on_the_session_list(
    session_store, monkeypatch
):
    project, sessions = session_page(session_store, [1, 1, 1])
    # Keep twin: with no overrun every session is served as stored.
    outcome = serve_sessions(sessions, project, session_store, monkeypatch)
    assert session_tests.recordings(outcome) == dict.fromkeys(
        sessions, session_tests.STORED
    )

    session_store.sent.clear()
    session_store.fail = {"probe": cap_overrun()}
    outcome = serve_sessions(sessions, project, session_store, monkeypatch)

    # No 503: the page probe overran, so no session of the page is counted
    # and every one is served in strict mode, its row still served.
    session_tests.assert_strict(outcome, sessions)
    # The page probe is the last statement: no session is probed alone.
    assert session_store.kinds() == ["aliases", "probe"]


def test_session_over_the_evidence_bound_is_withheld_on_the_session_list(
    session_store, monkeypatch
):
    project, (over, small) = session_page(session_store, [6, 1])
    # Keep twin: within the bound both are served as stored.
    outcome = serve_sessions([over, small], project, session_store, monkeypatch)
    stored = session_tests.STORED
    assert session_tests.recordings(outcome) == {over: stored, small: stored}

    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 5)
    outcome = serve_sessions([over, small], project, session_store, monkeypatch)

    session_tests.assert_strict(outcome, [over])
    assert session_tests.recordings(outcome) == {over: 0, small: stored}


def test_missing_evidence_row_fails_closed_on_the_session_list(
    session_store, monkeypatch
):
    project, sessions = session_page(session_store, [1, 1])
    # Keep twin: with every session counted both are served as stored.
    outcome = serve_sessions(sessions, project, session_store, monkeypatch)
    assert session_tests.recordings(outcome) == dict.fromkeys(
        sessions, session_tests.STORED
    )

    session_store.unseen = {sessions[1]}
    outcome = serve_sessions(sessions, project, session_store, monkeypatch)

    assert outcome == session_tests.UNAVAILABLE


def test_page_of_sessions_near_the_bound_is_served_without_503_on_the_session_list(
    session_store, monkeypatch
):
    project, sessions = session_page(session_store, [4, 3, 2, 1])
    stored = session_tests.STORED
    # Keep twin: within the budget every session is served as stored.
    outcome = serve_sessions(sessions, project, session_store, monkeypatch)
    assert session_tests.recordings(outcome) == dict.fromkeys(sessions, stored)

    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 4)
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_PAGE_ROWS", 5)
    for _ in range(2):
        outcome = serve_sessions(sessions, project, session_store, monkeypatch)

        # The largest sessions are set aside first; every run makes the same
        # choice.
        session_tests.assert_strict(outcome, sessions[:2])
        assert session_tests.recordings(outcome) == dict(
            zip(sessions, (0, 0, stored, stored), strict=True)
        )


def test_unresolved_link_withholds_on_the_session_list(
    session_store, organization, workspace, monkeypatch
):
    call = linked_call(organization, workspace, "full")
    project = str(uuid.uuid4())
    resolved, unresolved, plain = sessions = session_tests.new_ids(3)
    session_store.trace(project, resolved, spans=3, link=call.id)
    session_store.trace(project, unresolved, spans=3, link=uuid.uuid4())
    session_store.trace(project, plain, spans=3)

    outcome = serve_sessions(
        sessions, project, session_store, monkeypatch, organization
    )

    # A call id that names no call of the organization cannot be checked.
    session_tests.assert_strict(outcome, [unresolved])
    # Keep twins: a link to a call that keeps its recordings, and no link.
    stored = session_tests.STORED
    assert session_tests.recordings(outcome) == {
        resolved: stored,
        unresolved: 0,
        plain: stored,
    }


def test_unknown_organization_with_evidence_withholds_large_trace_on_the_session_list(
    session_store, organization, workspace, monkeypatch
):
    call = linked_call(organization, workspace, "full")
    project = str(uuid.uuid4())
    large, plain = sessions = session_tests.new_ids(2)
    # 1,500 spans, one of them links the call.
    session_store.trace(project, large, spans=1_500, link=call.id)
    session_store.trace(project, plain)
    stored = session_tests.STORED

    # Keep twin: the organization is known and the link names its call.
    outcome = serve_sessions(
        sessions, project, session_store, monkeypatch, organization
    )
    assert session_tests.recordings(outcome) == {large: stored, plain: stored}

    outcome = serve_sessions(sessions, project, session_store, monkeypatch)

    # No link can be checked: any evidence withholds the session.
    session_tests.assert_strict(outcome, [large])
    assert session_tests.recordings(outcome) == {large: 0, plain: stored}


# --- The property catalog ------------------------------------------------------------

CATALOG_KEY = "page.url"
CATALOG_AT = datetime.now(UTC).replace(microsecond=0) - timedelta(days=2)


class CatalogStore:
    """The observed value index and the spans of the test's TrajectDB, under one
    new project."""

    def __init__(self, organization: Any = None, workspace: Any = None) -> None:
        self.project = str(uuid.uuid4())
        self.scope = {
            "organization_id": str(getattr(organization, "pk", uuid.uuid4())),
            "workspace_id": str(getattr(workspace, "pk", uuid.uuid4())),
            "project_ids": [self.project],
            "principal_id": "user-1",
            "auth_id": "token-1",
            "auth_type": "api_key",
        }

    def span(self, trace: str, attributes: dict[str, Any], **values: Any) -> dict:
        return {
            "id": uuid.uuid4().hex[:16],
            "trace_id": trace,
            "project_id": self.project,
            "org_id": self.scope["organization_id"],
            "parent_span_id": None,
            "name": "span",
            "observation_type": "span",
            "status": "OK",
            "start_time": CATALOG_AT,
            "end_time": CATALOG_AT,
            "span_attributes": attributes,
            "metadata": {},
            "created_at": CATALOG_AT,
            "updated_at": CATALOG_AT,
            **values,
        }

    def trace(self, url: str, *, spans: int = 1, link: Any = None) -> str:
        """A trace whose ``spans`` spans each hold ``url`` under the catalog
        key, with one more span linking the call ``link`` when given. Returns
        the trace id."""
        trace = str(uuid.uuid4())
        rows = [self.span(trace, {CATALOG_KEY: url}) for _ in range(spans)]
        if link is not None:
            rows.append(self.span(trace, {SIMULATION_MARK_KEY: str(link)}))
        seed_spans(rows)
        return trace

    def index(self, *values: str) -> None:
        """Index the values, as the collector does when it sees them."""
        client = get_trajectdb_client()
        seen = {
            "first_seen": datetime_text(CATALOG_AT),
            "last_seen": datetime_text(CATALOG_AT),
        }
        tenant = {
            "organization_id": self.scope["organization_id"],
            "workspace_id": self.scope["workspace_id"],
            "project_id": self.project,
            "source_kind": "custom_attribute",
            "attribute_key": CATALOG_KEY,
            "attribute_type": "string",
        }
        client.insert_rows(
            "fi_observed_attribute_keys",
            [{**tenant, "key_folded": CATALOG_KEY.casefold(), **seen}],
        )
        rows = []
        for value in values:
            scalar = encode_catalog_scalar(value)
            rows.append(
                {
                    **tenant,
                    "value_fingerprint": scalar.fingerprint,
                    "value_json": scalar.value_json,
                    "value_search_text_folded": scalar.search_text.casefold(),
                    **seen,
                }
            )
        client.insert_rows("fi_observed_attribute_values", rows)

    def pages(self, organization: Any, *, page_size: int = 10) -> list[Any]:
        """Every page of the scope's value index, read through its cursor."""
        reader = PropertyCatalogValueReader(organization=organization)
        found: list[Any] = []
        cursor = None
        for _ in range(20):
            page = reader.read_page(
                scope=self.scope,
                query={
                    "property_id": f"custom_attribute:{CATALOG_KEY}",
                    "source": "traces",
                },
                page_size=page_size,
                cursor_token=cursor,
            )
            found.append(page)
            if not page.has_more:
                return found
            cursor = page.next_cursor
        raise AssertionError("the cursor never reached the end of the index")

    def served(self, organization: Any) -> list[str]:
        """The values of the scope's one page, sorted."""
        (page,) = self.pages(organization)
        return sorted(catalog_values([page]))


def catalog_values(pages: list[Any]) -> list[str]:
    return [value.value for page in pages for value in page.values]


def catalog_order(first: str, second: str) -> tuple[str, str]:
    """A value of each template, the first sorting before the second in the
    index, so a page of one value examines the first alone."""

    def fingerprint(value: str) -> str:
        return encode_catalog_scalar(value).fingerprint

    low = min((first.format(number) for number in range(16)), key=fingerprint)
    high = max((second.format(number) for number in range(16)), key=fingerprint)
    assert fingerprint(low) < fingerprint(high)
    return low, high


@pytest.fixture
def catalog(organization, workspace) -> CatalogStore:
    """The store, in an organization with a call whose run keeps no recordings,
    so that the evidence is read."""
    linked_call(organization, workspace, "traces")
    return CatalogStore(organization, workspace)


def catalog_view(client, catalog: CatalogStore, monkeypatch, **params) -> dict:
    """The page ``filter_values`` serves for the catalog key."""
    monkeypatch.setattr(
        "tracer.views.dashboard.resolve_property_catalog_project_scope",
        lambda *_args, **_kwargs: [catalog.project],
    )
    response = client.get(
        "/tracer/dashboard/filter_values/",
        {
            "project_ids": catalog.project,
            "property_id": f"custom_attribute:{CATALOG_KEY}",
            "metric_name": CATALOG_KEY,
            "metric_type": "custom_attribute",
            "source": "traces",
            "cursor_mode": "true",
            **params,
        },
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["result"]


@pytest.mark.parametrize("statement", NAMING)
@pytest.mark.parametrize("failure", list(FAILURES))
def test_evidence_failure_never_serves_urls_on_the_catalog(
    auth_client, catalog, organization, monkeypatch, failure, statement
):
    url, plain = catalog_order("https://files.example.test/held-{}.wav", "plain-{}")
    catalog.trace(url)
    catalog.trace(plain)
    catalog.index(url, plain)
    faults = install_faults(monkeypatch, statement)
    # Keep twin: with no fault the value is served as stored.
    pages = catalog.pages(organization, page_size=1)
    assert catalog_values(pages) == [url, plain]

    faults.error = FAILURES[failure]()
    pages = catalog.pages(organization, page_size=1)

    # The value is omitted and the page says so; the cursor moves past it and
    # never holds its text.
    assert catalog_values(pages) == [plain]
    first = pages[0]
    assert first.values == ()
    assert first.has_more
    assert first.complete is False
    payload = signing.loads(first.next_cursor, salt=PROPERTY_CATALOG_VALUE_CURSOR_SALT)
    assert payload["order"][2] == "~"
    assert url not in json.dumps(payload)
    assert faults.fired

    # The view says the same: degraded, and its cursor moves past the value.
    view = catalog_view(auth_client, catalog, monkeypatch, page_size=1)
    assert view["values"] == []
    assert view["query_complete"] is False
    assert view["query_status"] == "degraded"
    assert view["has_more"] is True
    assert view["next_cursor"]


@pytest.mark.parametrize("statement", ["probe", "evidence"])
def test_evidence_cap_overrun_withholds_only_that_trace_on_the_catalog(
    catalog, organization, monkeypatch, statement
):
    big_url = "https://files.example.test/overrun-big.wav"
    other_url = "https://files.example.test/overrun-other.wav"
    big = catalog.trace(big_url, spans=3)
    catalog.trace(other_url)
    catalog.index(big_url, other_url)
    faults = install_faults(monkeypatch, statement)
    # Keep twin: with no overrun both values are served.
    assert catalog.served(organization) == sorted([big_url, other_url])

    faults.overrun = {big}
    faults.sent.clear()
    (page,) = catalog.pages(organization)

    # No failure: the value of the trace that overran is left out, and the
    # page is complete.
    assert catalog_values([page]) == [other_url]
    assert page.complete
    listed = faults.listed(statement)
    if statement == "probe":
        assert any(len(traces) == 2 for traces in listed)
    assert (big,) in listed


def test_trace_over_the_evidence_bound_is_withheld_on_the_catalog(
    catalog, organization, monkeypatch
):
    big_url = "https://files.example.test/bound-big.wav"
    small_url = "https://files.example.test/bound-small.wav"
    catalog.trace(big_url, spans=3)
    catalog.trace(small_url)
    catalog.index(big_url, small_url)
    # Keep twin: within the bound both values are served.
    assert catalog.served(organization) == sorted([big_url, small_url])

    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 2)
    (page,) = catalog.pages(organization)

    assert catalog_values([page]) == [small_url]
    assert page.complete


@pytest.mark.parametrize("statement", ["probe", "evidence"])
def test_missing_evidence_row_fails_closed_on_the_catalog(
    catalog, organization, monkeypatch, statement
):
    target_url = "https://files.example.test/missing-target.wav"
    other_url = "https://files.example.test/missing-other.wav"
    target = catalog.trace(target_url)
    catalog.trace(other_url)
    catalog.trace("plain")
    catalog.index(target_url, other_url, "plain")
    faults = install_faults(monkeypatch, statement)
    # Keep twin: with every row answered all three values are served.
    assert catalog.served(organization) == sorted([target_url, other_url, "plain"])

    faults.dropped = {target}
    (page,) = catalog.pages(organization)

    # No verdict was reached for the page's URLs: none is served, and the
    # page says it is incomplete.
    assert catalog_values([page]) == ["plain"]
    assert page.complete is False
    assert faults.fired


def test_unresolved_link_withholds_on_the_catalog(catalog, organization, workspace):
    kept = linked_call(organization, workspace, "full")
    resolved_url = "https://files.example.test/resolved.wav"
    unresolved_url = "https://files.example.test/unresolved.wav"
    catalog.trace(resolved_url, link=kept.id)
    catalog.trace(unresolved_url, link=uuid.uuid4())
    catalog.trace("plain")
    catalog.index(resolved_url, unresolved_url, "plain")

    (page,) = catalog.pages(organization)

    # A call id that names no call of the organization cannot be checked; the
    # value of the trace that links a call that keeps its recordings is kept.
    assert sorted(catalog_values([page])) == sorted([resolved_url, "plain"])
    assert page.complete


def test_unknown_organization_with_evidence_withholds_large_trace_on_the_catalog(
    catalog, organization, workspace
):
    kept = linked_call(organization, workspace, "full")
    large_url = "https://files.example.test/large.wav"
    other_url = "https://files.example.test/large-other.wav"
    # 1,200 spans hold the value, one more links the call.
    catalog.trace(large_url, spans=1_200, link=kept.id)
    catalog.trace(other_url)
    catalog.index(large_url, other_url)
    # Keep twin: the organization is known and the link names its call.
    assert catalog.served(organization) == sorted([large_url, other_url])

    (page,) = catalog.pages(None)

    # No link can be checked: any evidence withholds the value. A trace with
    # no evidence still serves its value.
    assert catalog_values([page]) == [other_url]
    assert page.complete


def test_page_of_values_near_the_bound_is_served_without_unavailable_on_the_catalog(
    catalog, organization, monkeypatch
):
    sizes = {1: 4, 2: 3, 3: 2, 4: 1}
    urls = {index: f"https://files.example.test/rows-{index}.wav" for index in sizes}
    for index, rows in sizes.items():
        catalog.trace(urls[index], spans=rows)
    catalog.index(*urls.values())
    # Keep twin: within the budget every value is served.
    assert catalog.served(organization) == sorted(urls.values())

    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 4)
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_PAGE_ROWS", 5)
    chosen = [catalog.served(organization) for _ in range(2)]

    # The values of the largest traces are left out first; every read makes
    # the same choice.
    assert chosen[0] == sorted([urls[3], urls[4]])
    assert chosen[1] == chosen[0]
