"""The recording evidence read never takes a short answer for a whole one.

A trace is served with its recordings only where every span of it was looked at
and none names a call that keeps none. A server that stops early, leaves rows
out or refuses a statement must therefore withhold the trace or fail the read,
and never read as "names nothing".

TrajectDB ignores a statement's settings, so no server mode can cut a result
silently, and none is probed for. What bounds a read is the client's (the time
left and the largest reply, ``EVIDENCE_MAX_RESULT_BYTES``), the statements' own
``LIMIT .. BY`` one past ``EVIDENCE_CAP``, and the counted sizes. These tests
hold each of them to one of three outcomes:

* the trace is withheld (``TraceEvidence.strict``), where only that trace is
  too large to decide;
* ``TraceEvidenceUnavailable``, where no verdict was reached;
* the trace's own names, where the read was whole.

``_Store`` answers the statements by kind, so that a test can break one of
them. The last section runs them on the test server.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from tracer.services import simulation_recordings as recordings
from tracer.services.read_deadlines import ReadDeadline, ReadDeadlineExceeded
from tracer.services.simulation_recordings import (
    TraceEvidenceUnavailable,
    read_resource_marked_traces,
    read_trace_evidence,
)
from tracer.services.trajectdb.errors import (
    TrajectDbConnectionError,
    TrajectDbQueryError,
    TrajectDbRateLimitError,
    TrajectDbTimeoutError,
    TrajectDbUnavailableError,
)
from tracer.services.trajectdb.query_builders import session_trace_evidence
from tracer.tests._tdb_doubles import AnsweringClient
from tracer.tests._tdb_seed import seed_spans
from tracer.tests.test_recording_responses_tracer import _statement_kind

PROJECT, OTHER_PROJECT = (str(uuid.UUID(int=n)) for n in (1, 2))
ONE, TWO, THREE = ((PROJECT, str(uuid.UUID(int=n))) for n in (11, 12, 13))
CALL_LINK = recordings.SIMULATOR_CALL_EXECUTION_KEYS[0]
WALL_MS = 20_000

EVIDENCE_READ = ("probe", "evidence", "provenance")
MARK_READ = ("resource_mark", "provenance")
# Each statement, and the read it is part of.
STATEMENTS = [
    *(("evidence", kind) for kind in EVIDENCE_READ),
    *(("marks", kind) for kind in MARK_READ),
]
OVERRUNS = {
    "memory": TrajectDbRateLimitError(code=241),
    "reply-size": TrajectDbQueryError(error_class="payload_too_large"),
}
# Every other failure, the server's limits other than memory included.
FAILURES = {
    "timeout": TrajectDbTimeoutError(),
    "deadline": ReadDeadlineExceeded("read deadline exceeded"),
    "rate-limit": TrajectDbRateLimitError(status=429),
    "too-many-rows": TrajectDbRateLimitError(code=158),
    "unavailable": TrajectDbUnavailableError(status=503),
    "connection": TrajectDbConnectionError(),
    "refused": TrajectDbQueryError(code=62),
    "unknown": RuntimeError("boom"),
}


def _key(key: tuple[str, str]) -> dict[str, str]:
    return {"ev_project_id": key[0], "ev_trace_id": key[1]}


def _span_row(key: tuple[str, str], link: str = "") -> dict[str, Any]:
    """A candidate span as the evidence statement returns it, naming ``link``."""
    values = [""] * len(session_trace_evidence._VALUES)
    row: dict[str, Any] = {
        **_key(key),
        "ev_part": "span",
        "ev_values": [f'"{link}"' if link else "", *values[1:]],
        "ev_extra": values,
        "ev_metadata": "",
        "ev_resource": "",
    }
    for index in range(len(session_trace_evidence._CONTAINERS)):
        for source in ("a", "x"):
            row[f"ev_{source}{index}_fields"] = []
            row[f"ev_{source}{index}_text"] = ""
    return row


def _provenance(key: tuple[str, str], **names: Any) -> dict[str, Any]:
    return {
        **_key(key),
        "call_links": [],
        "provider_call_id": "",
        "simulation_origin": 0,
        "run_ids": [],
        "run_test_ids": [],
        **names,
    }


class _Store:
    """A trace store holding ``sizes`` (spans by trace key) that name nothing.

    ``rows`` adds rows to the answer of a statement kind, ``edit`` changes an
    answer, and ``fail(kind, keys)`` gives the error a statement raises."""

    def __init__(self, *keys: tuple[str, str], **options: Any) -> None:
        self.sizes: dict[tuple[str, str], int] = dict.fromkeys(keys, 1)
        self.rows: dict[str, list[dict[str, Any]]] = options.pop("rows", {})
        self.edit: Callable[..., Any] = options.pop("edit", lambda _kind, rows: rows)
        self.fail: Callable[..., Any] = options.pop("fail", lambda _kind, _keys: None)
        assert not options
        self.sent: list[SimpleNamespace] = []

    def execute(
        self, sql: str, params: dict, settings: dict, timeout_ms: int
    ) -> list[dict[str, Any]]:
        kind = _statement_kind(sql)
        asked = set(params["ev_key_projects"]), set(params["ev_key_traces"])
        self.sent.append(
            SimpleNamespace(
                kind=kind,
                sql=sql,
                traces=params["ev_key_traces"],
                settings=settings,
                timeout_ms=timeout_ms,
            )
        )
        if (error := self.fail(kind, params["ev_key_traces"])) is not None:
            raise error
        found = [key for key in self.sizes if key[0] in asked[0] and key[1] in asked[1]]
        answer = {
            "probe": lambda key: {"ev_rows": self.sizes[key]},
            "resource_mark": lambda key: {"ev_resource_mark": 0},
            "evidence": lambda key: {**_span_row(key), "ev_part": "trace"},
        }.get(kind)
        rows = [{**_key(key), **answer(key)} for key in found] if answer else []
        return self.edit(kind, [*rows, *self.rows.get(kind, [])])

    def kinds(self) -> list[str]:
        return [statement.kind for statement in self.sent]


def _evidence(store: _Store, *keys: tuple[str, str], **options: Any) -> Any:
    options.setdefault("deadline", ReadDeadline.start(WALL_MS))
    return read_trace_evidence(keys, execute=store.execute, **options)


def _marks(store: _Store, *keys: tuple[str, str]) -> frozenset:
    return read_resource_marked_traces(
        keys, execute=store.execute, deadline=ReadDeadline.start(WALL_MS)
    )


READS: dict[str, Callable[..., Any]] = {"evidence": _evidence, "marks": _marks}


def _withholds(evidence: Any, key: tuple[str, str]) -> bool:
    """Whether a page row of ``key`` that names nothing itself is withheld."""
    gate = recordings.TracePageRecordingGate(PROJECT, [{}], [key], evidence=evidence)
    return gate.withholds_trace(key)


# --- What a statement is sent with ------------------------------------------------


def test_every_statement_is_sent_with_the_reply_cap_and_the_time_left() -> None:
    store = _Store(ONE)
    _evidence(store, ONE)
    _marks(store, ONE)

    assert store.kinds() == [*EVIDENCE_READ, *MARK_READ]
    for statement in store.sent:
        assert statement.settings == {
            "max_result_bytes": recordings.EVIDENCE_MAX_RESULT_BYTES
        }
        assert 0 < statement.timeout_ms <= WALL_MS


def test_the_reply_cap_and_the_time_left_reach_the_client(monkeypatch) -> None:
    # The server ignores settings: only what the client is told holds.
    client = AnsweringClient(lambda _sql, _params: [])
    monkeypatch.setattr(
        "tracer.services.trajectdb.query_service.get_trajectdb_client",
        lambda _role: client,
    )

    assert (
        recordings.evidence_execute("SELECT 1", {}, {"max_result_bytes": 9}, 1500) == []
    )

    assert client.options[0]["max_response_bytes"] == 9
    assert client.options[0]["timeout_seconds"] == 1.5


def test_no_statement_asks_the_server_to_leave_rows_out() -> None:
    """No setting, offset, sample or limit but one past the cap, by trace."""
    store = _Store(ONE)
    _evidence(store, ONE)
    _marks(store, ONE)

    past_the_cap = f"LIMIT {recordings.EVIDENCE_CAP + 1} BY ev_project_id, ev_trace_id"
    for statement in store.sent:
        sql = " ".join(statement.sql.split())
        assert not re.search(r"\b(SETTINGS|OFFSET|SAMPLE|TOP|FETCH)\b", sql)
        limits = 1 if statement.kind in ("provenance", "evidence") else 0
        assert len(re.findall(r"\bLIMIT\b", sql)) == limits, statement.kind
        assert sql.count(past_the_cap) == limits, statement.kind


def test_a_trace_within_the_bound_always_fits_one_statement() -> None:
    assert 0 < recordings.EVIDENCE_MAX_ROWS <= recordings.EVIDENCE_BATCH_ROWS
    assert recordings.EVIDENCE_MAX_ROWS <= recordings.EVIDENCE_PAGE_ROWS
    assert recordings.EVIDENCE_CAP > 0 and recordings.EVIDENCE_MAX_RESULT_BYTES > 0


# --- A statement that stops early ---------------------------------------------------


@pytest.mark.parametrize("overrun", OVERRUNS)
@pytest.mark.parametrize("kind", EVIDENCE_READ)
def test_a_statement_that_overruns_withholds_its_trace(kind, overrun) -> None:
    store = _Store(
        ONE, fail=lambda sent, _: OVERRUNS[overrun] if sent == kind else None
    )

    evidence = _evidence(store, ONE)

    assert evidence.strict == {ONE: recordings.STRICT_CAP_OVERRUN}
    assert ONE not in evidence.elements
    assert _withholds(evidence, ONE)


@pytest.mark.parametrize("overrun", OVERRUNS)
@pytest.mark.parametrize("kind", MARK_READ)
def test_a_mark_statement_that_overruns_starts_the_evidence_read(kind, overrun) -> None:
    store = _Store(
        ONE, fail=lambda sent, _: OVERRUNS[overrun] if sent == kind else None
    )

    assert _marks(store, ONE) == {ONE}


@pytest.mark.parametrize("kind", EVIDENCE_READ)
def test_an_overrunning_page_is_read_again_one_trace_at_a_time(kind) -> None:
    def fail(sent: str, traces: list[str]) -> Exception | None:
        return OVERRUNS["memory"] if sent == kind and TWO[1] in traces else None

    store = _Store(ONE, TWO, THREE, fail=fail)

    evidence = _evidence(store, ONE, TWO, THREE)

    assert evidence.strict == {TWO: recordings.STRICT_CAP_OVERRUN}
    assert set(evidence.elements) == {ONE, THREE}
    assert [item.traces for item in store.sent if item.kind == kind] == [
        [ONE[1], TWO[1], THREE[1]],
        [ONE[1]],
        [TWO[1]],
        [THREE[1]],
    ]


@pytest.mark.parametrize("failure", FAILURES)
@pytest.mark.parametrize(("read", "kind"), STATEMENTS)
def test_any_other_failure_reaches_no_verdict(read, kind, failure) -> None:
    store = _Store(
        ONE, fail=lambda sent, _: FAILURES[failure] if sent == kind else None
    )

    with pytest.raises(TraceEvidenceUnavailable):
        READS[read](store, ONE)

    assert store.kinds()[-1] == kind


@pytest.mark.parametrize("read", READS)
def test_a_spent_deadline_sends_nothing_and_reaches_no_verdict(read) -> None:
    store = _Store(ONE)
    spent = ReadDeadline(total_ms=1, started=0.0)
    reader = {
        "evidence": read_trace_evidence,
        "marks": read_resource_marked_traces,
    }[read]

    with pytest.raises(TraceEvidenceUnavailable):
        reader([ONE], execute=store.execute, deadline=spent)

    assert store.sent == []


# --- Rows left out of an answer -----------------------------------------------------


def test_a_trace_the_probe_leaves_out_has_no_verdict() -> None:
    with pytest.raises(TraceEvidenceUnavailable):
        _evidence(_Store(ONE), ONE, TWO)

    evidence = _evidence(_Store(ONE), ONE, TWO, missing="strict")

    assert evidence.strict == {TWO: recordings.STRICT_NO_ROWS}
    assert _withholds(evidence, TWO) and not _withholds(evidence, ONE)


@pytest.mark.parametrize("missing", ["unavailable", "strict"])
def test_a_counted_trace_the_evidence_leaves_out_has_no_verdict(missing) -> None:
    def edit(kind: str, rows: list[dict]) -> list[dict]:
        if kind != "evidence":
            return rows
        return [row for row in rows if row["ev_trace_id"] != TWO[1]]

    with pytest.raises(TraceEvidenceUnavailable):
        _evidence(_Store(ONE, TWO, edit=edit), ONE, TWO, missing=missing)


def test_a_trace_the_read_says_nothing_of_is_withheld() -> None:
    assert _withholds(recordings.TraceEvidence(), ONE)


def test_the_same_trace_id_in_another_project_decides_nothing() -> None:
    twin = (OTHER_PROJECT, ONE[1])
    link = str(uuid.uuid4())
    store = _Store(
        ONE,
        TWO,
        rows={
            "probe": [{**_key(twin), "ev_rows": recordings.EVIDENCE_MAX_ROWS + 1}],
            "resource_mark": [{**_key(twin), "ev_resource_mark": 1}],
            "evidence": [_span_row(twin, link)],
            "provenance": [_provenance(twin, call_links=[link])],
        },
    )

    evidence = _evidence(store, ONE)

    assert evidence.elements == {ONE: ()} and not evidence.strict
    assert _marks(store, ONE) == frozenset()
    # Nor does it stand in for a trace that has no row of its own.
    with pytest.raises(TraceEvidenceUnavailable):
        _evidence(
            _Store(rows={"probe": [{**_key(twin), "ev_rows": 1}]}),
            ONE,
        )


_COLUMNS = {
    "probe": ("ev_project_id", "ev_trace_id", "ev_rows"),
    "resource_mark": ("ev_project_id", "ev_trace_id", "ev_resource_mark"),
    "evidence": tuple(_span_row(ONE)),
    "provenance": tuple(_provenance(ONE)),
}


@pytest.mark.parametrize(
    ("read", "kind", "column"),
    [(read, kind, column) for read, kind in STATEMENTS for column in _COLUMNS[kind]],
)
def test_an_answer_without_one_of_its_columns_reaches_no_verdict(
    read, kind, column
) -> None:
    def edit(sent: str, rows: list[dict]) -> list[dict]:
        if sent != kind:
            return rows
        assert rows
        return [{k: v for k, v in row.items() if k != column} for row in rows]

    store = _Store(
        ONE,
        edit=edit,
        rows={
            "evidence": [_span_row(ONE, str(uuid.uuid4()))],
            "provenance": [_provenance(ONE)],
        },
    )

    with pytest.raises(TraceEvidenceUnavailable):
        READS[read](store, ONE)


@pytest.mark.parametrize("column", recordings._PROVENANCE_COLUMNS)
def test_a_recorded_name_that_cannot_be_read_withholds(column) -> None:
    # TrajectDB answers a column its table lacks with NULL and no error.
    store = _Store(ONE, rows={"provenance": [_provenance(ONE, **{column: None})]})

    evidence = _evidence(store, ONE)

    assert evidence.strict == {ONE: recordings.STRICT_UNREADABLE}
    assert _withholds(evidence, ONE)
    assert _marks(store, ONE) == {ONE}


# --- The bounds -----------------------------------------------------------------------


def test_a_trace_over_the_row_bound_is_withheld_and_not_read(monkeypatch) -> None:
    monkeypatch.setattr(recordings, "EVIDENCE_MAX_ROWS", 5)
    store = _Store(ONE, TWO)
    store.sizes = {ONE: 5, TWO: 6}

    evidence = _evidence(store, ONE, TWO)

    assert evidence.strict == {TWO: recordings.STRICT_OVER_BOUND}
    assert set(evidence.elements) == {ONE}
    assert _withholds(evidence, TWO) and not _withholds(evidence, ONE)
    assert [item.traces for item in store.sent if item.kind != "probe"] == [
        [ONE[1]],
        [ONE[1]],
    ]


def test_the_page_budget_sets_the_largest_trace_aside(monkeypatch) -> None:
    monkeypatch.setattr(recordings, "EVIDENCE_PAGE_ROWS", 5)
    store = _Store(ONE, TWO, THREE)
    store.sizes = {ONE: 2, TWO: 4, THREE: 3}

    evidence = _evidence(store, ONE, TWO, THREE)

    assert evidence.strict == {TWO: recordings.STRICT_PAGE_BUDGET}
    assert set(evidence.elements) == {ONE, THREE}


@pytest.mark.parametrize("kind", ["evidence", "provenance"])
@pytest.mark.parametrize("over", [0, 1], ids=["at-the-cap", "past-the-cap"])
def test_a_trace_naming_more_than_the_cap_is_withheld(monkeypatch, kind, over) -> None:
    monkeypatch.setattr(recordings, "EVIDENCE_CAP", 3)
    links = [str(uuid.uuid4()) for _ in range(3 + over)]
    rows = {
        "evidence": [_span_row(ONE, link) for link in links],
        "provenance": [_provenance(ONE, call_links=[link]) for link in links],
    }

    evidence = _evidence(_Store(ONE, rows={kind: rows[kind]}), ONE)

    if over:
        assert evidence.strict == {ONE: recordings.STRICT_OVERFLOW}
        assert not evidence.elements
    else:
        assert not evidence.strict
        named = {link for element in evidence.elements[ONE] for link in element.links}
        assert named == set(links)


def test_the_cap_counts_both_statements_together(monkeypatch) -> None:
    monkeypatch.setattr(recordings, "EVIDENCE_CAP", 3)
    links = [str(uuid.uuid4()) for _ in range(4)]
    store = _Store(
        ONE,
        rows={
            "evidence": [_span_row(ONE, link) for link in links[:2]],
            "provenance": [_provenance(ONE, call_links=[link]) for link in links[2:]],
        },
    )

    assert _evidence(store, ONE).strict == {ONE: recordings.STRICT_OVERFLOW}


# --- On the server ---------------------------------------------------------------------


def _seeded(**attributes_by_span: dict[str, Any]) -> tuple[str, str]:
    """One stored trace of a project of its own, a span per attributes."""
    key = str(uuid.uuid4()), str(uuid.uuid4())
    start = datetime(2026, 12, 1, 12, tzinfo=UTC)
    seed_spans(
        {
            "project_id": key[0],
            "trace_id": key[1],
            "id": name,
            "name": name,
            "start_time": start,
            "end_time": start + timedelta(seconds=1),
            "created_at": start,
            "span_attributes": attributes,
        }
        for name, attributes in attributes_by_span.items()
    )
    return key


def _live(read: Callable[..., Any], *keys: tuple[str, str]) -> Any:
    return read(
        keys,
        execute=recordings.evidence_execute,
        deadline=ReadDeadline.start(WALL_MS),
    )


@pytest.mark.integration
def test_the_server_answers_every_statement_whole() -> None:
    link = str(uuid.uuid4())
    named = _seeded(root={"a": "b"}, child={CALL_LINK: link}, last={"c": "d"})
    plain = _seeded(root={"a": "b"})

    evidence = _live(read_trace_evidence, named, plain)

    assert not evidence.strict and evidence.elements[plain] == ()
    assert [element.links for element in evidence.elements[named]] == [{link}]
    assert _live(read_resource_marked_traces, named, plain) == {named}
    # The columns read above are the ones the server returns.
    params = recordings._key_params([named])
    for kind, sql in (
        ("probe", recordings.probe_statement()),
        ("resource_mark", recordings.resource_mark_statement()),
        ("provenance", recordings.provenance_statement()),
    ):
        rows = recordings.evidence_execute(sql, params, {}, WALL_MS)
        assert len(rows) == 1 and set(rows[0]) == set(_COLUMNS[kind]), kind
    rows = recordings.evidence_execute(
        recordings.probe_statement(), params, {}, WALL_MS
    )
    assert rows[0]["ev_rows"] == 3


@pytest.mark.integration
def test_the_server_cannot_cut_a_trace_short_of_the_cap(monkeypatch) -> None:
    monkeypatch.setattr(recordings, "EVIDENCE_CAP", 3)
    at, past = (
        _seeded(**{f"s{n}": {CALL_LINK: str(uuid.uuid4())} for n in range(count)})
        for count in (3, 5)
    )

    evidence = _live(read_trace_evidence, at, past)

    assert len(evidence.elements[at]) == 3
    assert evidence.strict == {past: recordings.STRICT_OVERFLOW}


@pytest.mark.integration
def test_a_reply_over_the_cap_is_refused_and_withholds(monkeypatch) -> None:
    key = _seeded(root={"a": "b"})
    monkeypatch.setattr(recordings, "EVIDENCE_MAX_RESULT_BYTES", 1)

    assert _live(read_trace_evidence, key).strict == {
        key: recordings.STRICT_CAP_OVERRUN
    }
    assert _live(read_resource_marked_traces, key) == {key}
