"""What the recording gate costs the trace row list and the session trace list.

Each page is seeded with real spans (ClickHouse) in an organization that has a
simulation call whose run keeps no recordings, so the gate's evidence read
may run on every page. A page shape says which rows hold a URL, which traces
link the call on a span the row does not show, and whether every row names
the call itself:

- ``url_free``: no row holds a URL, a recording field or an attachment;
- ``mixed``: a few rows hold a URL, no trace links the call;
- ``mixed_linked``: as ``mixed``, and two URL-holding traces link the call on
  a child span;
- ``all_url``: every row holds a URL;
- ``all_link``: as ``mixed``, and every row names the call itself.

``test_gate_cost_numbers`` (opt-in, ``-m benchmark``) only records: the wall
time of each request over repeated runs (p50, p95), the ClickHouse
statements sent by kind and the rows each returned, the Postgres queries,
the time spent in ``strict_mode_payload`` by the gate, and the time spent in
the verdict-free predicate (``served_alike_in_strict_mode``, where it
exists). It asserts nothing about them. ``test_after_change_statement_counts``
asserts which statements a smaller page of each shape sends: none and no
recording lookup where no row needs a verdict, the URL-holding traces first
elsewhere, the other traces in a second read only where the first names a
call, and every trace in one read where a row names the call itself.
"""

from __future__ import annotations

import json
import math
import statistics
import time
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from django.core.cache import cache
from django.db import connection, connections
from django.test.utils import CaptureQueriesContext
from psycopg.pq import TransactionStatus
from rest_framework import status

from model_hub.models.ai_model import AIModel
from simulate.utils import recording_visibility
from tfc.tests.lagging_replica import lagging_replica  # noqa: F401  (fixture)
from tracer.models.project import Project
from tracer.models.trace import Trace, TraceOverlay
from tracer.services import simulation_recordings
from tracer.services.clickhouse.client import ClickHouseClient
from tracer.services.simulation_visibility import (
    SIMULATION_FILTER_INCLUDE,
    SIMULATION_MARK_KEY,
)
from tracer.tests._ch_seed import seed_ch_spans
from tracer.tests.test_simulation_call_recordings import linked_call
from tracer.tests.test_simulation_call_recordings_lists import _Seeded
from tracer.views import trace as trace_views

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

TRACE_ROWS = "trace_rows"
SESSION_LIST = "session_list"
SURFACES = (TRACE_ROWS, SESSION_LIST)

# Requests measured per page, after one warm-up request.
RUNS = 25
# About 3 KB of plain text per side, so the strict-mode pass has work to do.
_FILLER = "The customer asked about the order and the agent answered. " * 50


@dataclass(frozen=True)
class Shape:
    """A page: ``url_rows`` rows (the last ones) hold a URL, of which the
    last ``linked`` traces link the call on a child span, and with
    ``rows_link`` every row names the call itself."""

    name: str
    url_rows: int = 0
    linked: int = 0
    rows_link: bool = False


SHAPE_NAMES = ("url_free", "mixed", "mixed_linked", "all_url", "all_link")


def _shapes(traces: int, url_rows: int, linked: int) -> dict[str, Shape]:
    return {
        shape.name: shape
        for shape in (
            Shape("url_free"),
            Shape("mixed", url_rows=url_rows),
            Shape("mixed_linked", url_rows=url_rows, linked=linked),
            Shape("all_url", url_rows=traces),
            Shape("all_link", url_rows=url_rows, rows_link=True),
        )
    }


@dataclass
class _Page:
    project: Project
    seeded: _Seeded
    trace_ids: list[str]


def _seed(
    organization,
    workspace,
    call,
    surface: str,
    shape: Shape,
    *,
    traces: int,
    spans: int,
    onto: _Page | None = None,
) -> _Page:
    """One project holding ``traces`` traces of ``spans`` spans each, shaped
    by ``shape``; on the trace row list each trace has its Postgres row.
    With ``onto``, the traces are added to that page's project, after its
    own."""
    if onto is None:
        project = Project.objects.create(
            name=f"Gate cost {surface} {shape.name}",
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
            metadata={},
        )
        onto = _Page(project, _Seeded(project), [])
    project, seeded, trace_ids = onto.project, onto.seeded, onto.trace_ids
    seeded_spans: list[dict[str, Any]] = []
    first = len(trace_ids)
    for offset in range(traces):
        index = first + offset
        trace_id = str(uuid.uuid4())
        trace_ids.append(trace_id)
        holds_url = offset >= traces - shape.url_rows
        links_call = holds_url and offset >= traces - shape.linked
        url = f"https://recordings.example.test/{trace_id[:8]}.wav"
        question = f"Question {index}. {_FILLER}"
        answer = f"Answer {index}. {_FILLER}" + (f" Heard {url}." if holds_url else "")
        root_attributes: dict[str, Any] = {"tts.voice": "alloy", "note": "plain"}
        if holds_url:
            root_attributes["gen_ai.audio.url"] = url
        if shape.rows_link:
            root_attributes[SIMULATION_MARK_KEY] = str(call.id)
        started = seeded.start + timedelta(seconds=index)
        root = seeded._span(trace_id, None, "conversation", root_attributes, started)
        root.update(input=question, output=answer)
        seeded_spans.append(root)
        for number in range(1, spans):
            attributes: dict[str, Any] = {"tts.voice": "alloy", "turn": number}
            if links_call and number == spans - 1:
                attributes[SIMULATION_MARK_KEY] = str(call.id)
            child = seeded._span(trace_id, root["id"], "llm", attributes, started)
            child.update(input=f"turn {number}", output=f"reply {number}")
            seeded_spans.append(child)
        if surface == TRACE_ROWS:
            metadata: dict[str, Any] = {"note": "kept"}
            if shape.rows_link:
                metadata["call_execution_id"] = str(call.id)
            Trace.objects.create(
                id=trace_id,
                project=project,
                name=f"trace-{index}",
                metadata=metadata,
                input={"text": question},
                output=answer,
            )
    seed_ch_spans(seeded_spans)
    cache.clear()
    return onto


def _request(client, surface: str, page: _Page, traces: int):
    if surface == TRACE_ROWS:
        return client.get(
            "/tracer/trace/", {"project_id": str(page.project.id), "limit": traces}
        )
    return client.post(
        "/tracer/trace/list_traces_of_session/",
        {
            "project_id": str(page.project.id),
            "page_size": traces,
            "cursor_mode": True,
            "filters": page.seeded.time_filter(),
            "simulation_filter": SIMULATION_FILTER_INCLUDE,
        },
        format="json",
    )


def _served_rows(surface: str, response) -> list[dict[str, Any]]:
    body = response.json()
    result = body.get("result", body)
    rows: list[dict[str, Any]] = (
        result["results"] if surface == TRACE_ROWS else result["table"]
    )
    return rows


def _kind(sql: str) -> str:
    """Which statement of the evidence read ``sql`` is, without its
    ``SETTINGS`` clause."""
    statement = sql.rpartition("\nSETTINGS ")[0] or sql
    if statement == simulation_recordings.resource_mark_statement():
        return "resource_mark"
    if statement == simulation_recordings.probe_statement():
        return "probe"
    cap = simulation_recordings.EVIDENCE_CAP
    if statement == simulation_recordings.evidence_statement(cap):
        return "evidence"
    return "other_gate"


class _Meter:
    """Records, per request: each gate statement (kind, traces listed, rows
    returned), every ClickHouse read, each recording lookup, and the time
    spent in ``strict_mode_payload`` outside the verdict-free predicate and in
    the predicate."""

    def __init__(self, monkeypatch):
        self.reset()
        meter = self

        execute = simulation_recordings.evidence_execute

        def recorded(sql, params, settings, timeout_ms):
            rows = execute(sql, params, settings, timeout_ms)
            listed = len((params or {}).get("ev_pairs") or ())
            meter.gate.append((_kind(sql), listed, len(rows)))
            return rows

        monkeypatch.setattr(simulation_recordings, "evidence_execute", recorded)

        for name in ("_execute_read", "execute_read_block_stream"):
            original = getattr(ClickHouseClient, name)

            def counted(client, *args, _original=original, **kwargs):
                meter.clickhouse += 1
                return _original(client, *args, **kwargs)

            monkeypatch.setattr(ClickHouseClient, name, counted)

        has_calls = recording_visibility.organization_has_calls

        def asked(*args, **kwargs):
            meter.lookups += 1
            return has_calls(*args, **kwargs)

        monkeypatch.setattr(recording_visibility, "organization_has_calls", asked)

        strict = simulation_recordings.strict_mode_payload
        in_predicate = False

        def timed(payload):
            if in_predicate:
                return strict(payload)
            started = time.perf_counter()
            try:
                return strict(payload)
            finally:
                meter.strict_ms += (time.perf_counter() - started) * 1000

        # The views import it by name, so both bindings are timed.
        monkeypatch.setattr(simulation_recordings, "strict_mode_payload", timed)
        monkeypatch.setattr(trace_views, "strict_mode_payload", timed)

        # The verdict-free predicate is timed on its own (it does not exist
        # before the change); the strict passes inside it are its time.
        alike = getattr(simulation_recordings, "served_alike_in_strict_mode", None)
        if alike is not None:

            def timed_alike(value):
                nonlocal in_predicate
                started = time.perf_counter()
                in_predicate = True
                try:
                    return alike(value)
                finally:
                    in_predicate = False
                    meter.predicate_ms += (time.perf_counter() - started) * 1000

            monkeypatch.setattr(
                simulation_recordings, "served_alike_in_strict_mode", timed_alike
            )
            monkeypatch.setattr(trace_views, "served_alike_in_strict_mode", timed_alike)

    def reset(self) -> None:
        self.gate: list[tuple[str, int, int]] = []
        self.clickhouse = 0
        self.lookups = 0
        self.strict_ms = 0.0
        self.predicate_ms = 0.0


def _measured(meter: _Meter, call: Callable[[], Any]) -> dict[str, Any]:
    meter.reset()
    with CaptureQueriesContext(connection) as queries:
        started = time.perf_counter()
        response = call()
        wall_ms = (time.perf_counter() - started) * 1000
    return {
        "response": response,
        "wall_ms": wall_ms,
        "postgres": len(queries),
        "gate": list(meter.gate),
        "clickhouse": meter.clickhouse,
        "lookups": meter.lookups,
        "strict_ms": meter.strict_ms,
        "predicate_ms": meter.predicate_ms,
    }


def _percentile(values: list[float], share: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


@pytest.fixture
def no_recording_call(organization, workspace):
    """A simulation call of the organization whose run keeps no recordings."""
    return linked_call(organization, workspace, "traces")


# --- Numbers (record only) ----------------------------------------------------------

_NUMBERS_SIZES = {TRACE_ROWS: (100, 40, 5, 2), SESSION_LIST: (50, 40, 5, 2)}


@pytest.mark.benchmark
@pytest.mark.parametrize("shape_name", SHAPE_NAMES)
@pytest.mark.parametrize("surface", SURFACES)
def test_gate_cost_numbers(
    auth_client,
    organization,
    workspace,
    no_recording_call,
    monkeypatch,
    record_property,
    surface,
    shape_name,
):
    traces, spans, url_rows, linked = _NUMBERS_SIZES[surface]
    shape = _shapes(traces, url_rows, linked)[shape_name]
    page = _seed(
        organization,
        workspace,
        no_recording_call,
        surface,
        shape,
        traces=traces,
        spans=spans,
    )
    meter = _Meter(monkeypatch)

    def call():
        return _request(auth_client, surface, page, traces)

    _measured(meter, call)  # warm-up, not counted
    runs = [_measured(meter, call) for _ in range(RUNS)]

    walls = [run["wall_ms"] for run in runs]
    last = runs[-1]
    numbers = {
        "surface": surface,
        "shape": shape_name,
        "traces": traces,
        "spans_per_trace": spans,
        "url_rows": shape.url_rows,
        "linked_traces": shape.linked,
        "rows_link": shape.rows_link,
        "runs": RUNS,
        "status": dict(Counter(run["response"].status_code for run in runs)),
        "rows_served": (
            len(_served_rows(surface, last["response"]))
            if last["response"].status_code == status.HTTP_200_OK
            else None
        ),
        "wall_ms_p50": round(statistics.median(walls), 1),
        "wall_ms_p95": round(_percentile(walls, 0.95), 1),
        "wall_ms_max": round(max(walls), 1),
        "gate_statements": dict(Counter(kind for kind, _, _ in last["gate"])),
        "gate_statement_detail": [
            {"kind": kind, "traces": listed, "rows": rows}
            for kind, listed, rows in last["gate"]
        ],
        "clickhouse_reads": last["clickhouse"],
        "postgres_queries": sorted({run["postgres"] for run in runs}),
        "org_call_lookups": last["lookups"],
        "strict_mode_ms_p50": round(
            statistics.median(run["strict_ms"] for run in runs), 2
        ),
        "predicate_ms_p50": round(
            statistics.median(run["predicate_ms"] for run in runs), 2
        ),
    }
    text = json.dumps(numbers, sort_keys=True)
    record_property("gate_cost_numbers", text)
    out = Path("test-reports") / "trace-gate-numbers"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{surface}-{shape_name}.json").write_text(text)
    print(f"GATE_COST_NUMBERS {text}")


# --- Statement counts after the change ----------------------------------------------

_SMALL = (10, 3, 2, 1)


# Each statement lists its traces and one empty pair after them.
_EMPTY_PAIRS = 1


def _keys_listed(meter: _Meter) -> list[tuple[str, int]]:
    return [(kind, listed - _EMPTY_PAIRS) for kind, listed, _ in meter.gate]


@pytest.mark.parametrize("shape_name", SHAPE_NAMES)
@pytest.mark.parametrize("surface", SURFACES)
def test_after_change_statement_counts(
    auth_client,
    organization,
    workspace,
    no_recording_call,
    monkeypatch,
    surface,
    shape_name,
):
    traces, spans, url_rows, linked = _SMALL
    shape = _shapes(traces, url_rows, linked)[shape_name]
    page = _seed(
        organization,
        workspace,
        no_recording_call,
        surface,
        shape,
        traces=traces,
        spans=spans,
    )
    meter = _Meter(monkeypatch)

    run = _measured(meter, lambda: _request(auth_client, surface, page, traces))

    response = run["response"]
    assert response.status_code == status.HTTP_200_OK, response.content
    assert len(_served_rows(surface, response)) == traces
    others = traces - url_rows
    if shape_name == "url_free":
        # No row needs a verdict: no statement, no recording lookup.
        assert run["gate"] == []
        assert run["lookups"] == 0
    elif shape_name == "mixed":
        # Only the URL-holding traces are read; nothing they name starts a
        # second read.
        assert _keys_listed(meter) == [("probe", url_rows), ("evidence", url_rows)]
    elif shape_name == "mixed_linked":
        # The URL-holding traces first; one of them links the call, so the
        # other traces are read too, for a mark that may withhold it.
        assert _keys_listed(meter) == [
            ("probe", url_rows),
            ("evidence", url_rows),
            ("probe", others),
            ("evidence", others),
        ]
    else:
        # Every row needs a verdict, or a row names the call itself: one read
        # of every trace, as before.
        assert _keys_listed(meter) == [("probe", traces), ("evidence", traces)]


def test_without_a_simulation_run_only_rows_with_a_url_are_probed(
    auth_client, organization, workspace, monkeypatch
):
    """One row with a URL does not have every trace of the page probed."""
    traces, spans, url_rows, linked = _SMALL
    page = _seed(
        organization,
        workspace,
        None,
        TRACE_ROWS,
        _shapes(traces, url_rows, linked)["mixed"],
        traces=traces,
        spans=spans,
    )
    meter = _Meter(monkeypatch)

    response = _request(auth_client, TRACE_ROWS, page, traces)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert len(_served_rows(TRACE_ROWS, response)) == traces
    assert _keys_listed(meter) == [("resource_mark", url_rows)]


# --- No transaction held across the gate's ClickHouse reads -------------------------


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("surface", "replica"),
    [(TRACE_ROWS, False), (TRACE_ROWS, True), (SESSION_LIST, False)],
    ids=["trace_rows-default", "trace_rows-replica", "session_list-default"],
)
def test_no_transaction_is_held_open_across_the_gate_statements(
    request,
    auth_client,
    organization,
    workspace,
    no_recording_call,
    monkeypatch,
    surface,
    replica,
):
    if replica:
        # Trace row reads are routed to a replica connection of their own.
        request.getfixturevalue("lagging_replica")
    traces, spans, url_rows, linked = _SMALL
    page = _seed(
        organization,
        workspace,
        no_recording_call,
        surface,
        _shapes(traces, url_rows, linked)["mixed_linked"],
        traces=traces,
        spans=spans,
    )
    meter = _Meter(monkeypatch)
    default = connections["default"]
    states: list[tuple[bool, bool, TransactionStatus]] = []
    execute = simulation_recordings.evidence_execute

    def observed(sql, params, settings, timeout_ms):
        states.append(
            (
                default.in_atomic_block,
                default.get_autocommit(),
                default.connection.info.transaction_status,
            )
        )
        return execute(sql, params, settings, timeout_ms)

    monkeypatch.setattr(simulation_recordings, "evidence_execute", observed)

    response = _request(auth_client, surface, page, traces)

    assert response.status_code == status.HTTP_200_OK, response.content
    # A recording lookup runs on ``default`` before the gate reads.
    assert meter.lookups > 0
    assert len(states) == len(meter.gate) == 4
    # Autocommit, outside any transaction (the server agrees: idle, not idle
    # in transaction), at every gate statement: no Postgres transaction waits
    # on the trace store.
    assert states == [(False, True, TransactionStatus.IDLE)] * len(states)
    assert (default.in_atomic_block, default.get_autocommit()) == (False, True)


# --- A row the bookmark filter drops --------------------------------------------------


def test_a_row_the_bookmark_filter_drops_keeps_its_trace_in_the_first_read(
    auth_client, organization, workspace, no_recording_call, monkeypatch
):
    """An organization-wide session list filtered to bookmarked traces drops
    the other rows after the page is read. A dropped row is not served, but
    its trace still needs a verdict: it is read with the URL-holding trace,
    and only the served URL-free trace is left out of the read."""
    traces = 4
    page = _seed(
        organization,
        workspace,
        no_recording_call,
        SESSION_LIST,
        Shape("mixed", url_rows=1),
        traces=traces,
        spans=3,
    )
    free, dropped_a, dropped_b, holds_url = page.trace_ids
    # Two traces are bookmarked in this project; the other two ids are
    # bookmarked only in another project of the organization, so the
    # bookmark filter of the read keeps their rows here and the list drops
    # them after it.
    other = Project.objects.create(
        name="Gate cost other",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        metadata={},
    )
    for project, trace_id in (
        (page.project, free),
        (page.project, holds_url),
        (other, dropped_a),
        (other, dropped_b),
    ):
        TraceOverlay.objects.create(
            project_id=project.id, trace_id=trace_id, bookmarked=True
        )
    listed: list[set[str]] = []
    execute = simulation_recordings.evidence_execute

    def recorded(sql, params, settings, timeout_ms):
        listed.append({trace for _, trace in (params or {})["ev_pairs"] if trace})
        return execute(sql, params, settings, timeout_ms)

    monkeypatch.setattr(simulation_recordings, "evidence_execute", recorded)

    response = auth_client.post(
        "/tracer/trace/list_traces_of_session/",
        {
            "page_size": traces,
            "cursor_mode": True,
            "bookmarked": True,
            "filters": page.seeded.time_filter(),
            "simulation_filter": SIMULATION_FILTER_INCLUDE,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    served = {row["trace_id"] for row in _served_rows(SESSION_LIST, response)}
    assert served == {free, holds_url}
    # One read (probe, then evidence statement) of the traces needing a
    # verdict; nothing they hold names a call, so no second read.
    assert listed == [{dropped_a, dropped_b, holds_url}] * 2


# --- One URL-free row, served on either path ---------------------------------------


def test_a_url_free_session_row_is_served_alike_with_and_without_the_gate(
    auth_client, organization, workspace, no_recording_call, monkeypatch
):
    """A URL-free row is served from its dry entry where no row of the page
    needs a verdict, and rebuilt through the gate where one does: both give
    the same entry, key for key."""
    page = _seed(
        organization,
        workspace,
        no_recording_call,
        SESSION_LIST,
        Shape("url_free"),
        traces=3,
        spans=3,
    )
    meter = _Meter(monkeypatch)

    dry = _measured(meter, lambda: _request(auth_client, SESSION_LIST, page, 10))
    # A URL-holding trace that links the call joins the page.
    _seed(
        organization,
        workspace,
        no_recording_call,
        SESSION_LIST,
        Shape("mixed_linked", url_rows=1, linked=1),
        traces=1,
        spans=3,
        onto=page,
    )
    gated = _measured(meter, lambda: _request(auth_client, SESSION_LIST, page, 10))

    for run in (dry, gated):
        assert run["response"].status_code == status.HTTP_200_OK
    assert dry["gate"] == []
    assert gated["gate"]
    dry_rows, gated_rows = (
        {row["trace_id"]: row for row in _served_rows(SESSION_LIST, run["response"])}
        for run in (dry, gated)
    )
    assert set(dry_rows) == set(page.trace_ids[:3])
    assert set(gated_rows) == set(page.trace_ids)
    # No field of an entry depends on the page it is served on.
    for trace_id, row in dry_rows.items():
        assert gated_rows[trace_id] == row
