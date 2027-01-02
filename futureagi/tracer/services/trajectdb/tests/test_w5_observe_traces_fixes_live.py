"""Regressions of the Observe trace, span and voice lists, of late spans and of
trace deletes, on a real TrajectDB.

Every expected value is worked out by hand or by a plain Python reading of the
rows, never by the code under test. Rows of the collector and of a migration are
inserted as those write them, since the Python writer would normalise them.

    pytest --noconftest tracer/services/trajectdb/tests/test_w5_observe_traces_fixes_live.py

The server is started here on 127.0.0.1:14482 (``TRAJECTDB_W5_TRACES_PORT``) with
its data in ``/tmp/fagi-w5-traces``, or on a free port and in a folder of its own
when either is taken, and is killed with its data at the end. A server that does
not start fails the run. No test reads PostgreSQL.
"""

# ruff: noqa: E402 - the app's modules need django.setup() first
from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from concurrent.futures import Future
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")

import django

django.setup()

from tracer.selectors.trace_filter_reads import read_bounded_filter_page
from tracer.services.trajectdb.apply_schema import main as apply_schema
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.errors import (
    TrajectDbConnectionError,
    TrajectDbError,
    TrajectDbPermissionError,
)
from tracer.services.trajectdb.query_builders import trace_view_helpers as views
from tracer.services.trajectdb.query_builders.evals import ANNOTATION_TABLE
from tracer.services.trajectdb.query_builders.filters import TrajectDbFilterCompiler
from tracer.services.trajectdb.query_builders.trace_list import TraceListQueryBuilder
from tracer.services.trajectdb.query_builders.trace_usage import (
    repeated_usage_summary_ids,
    trace_totals_sql,
)
from tracer.services.trajectdb.span_reader import (
    SpanReadScope,
    TrajectDbSpanReader,
    UnscopedSpanReadError,
)
from tracer.services.trajectdb.writers import deletes, spans
from tracer.services.trajectdb.writers.adapter import SPAN_FIELDS, epoch_ns

BINARY = (
    os.environ.get("TRAJECTDB_BINARY")
    or os.environ.get("TRAJECTDB_TEST_BINARY")
    or shutil.which("trajectdb")
)
PORT = int(os.environ.get("TRAJECTDB_W5_TRACES_PORT", "14482"))
DATA = Path("/tmp/fagi-w5-traces")

D = datetime(2026, 12, 1, 10, tzinfo=UTC)
S, M, H = timedelta(seconds=1), timedelta(minutes=1), timedelta(hours=1)
START, END = D - H, D + 12 * H
NIL = "00000000-0000-0000-0000-000000000000"


def uid(name: str) -> str:
    """A stable UUID for ``name``."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"w5-traces/{name}"))


def fresh() -> str:
    return str(uuid.uuid4())


ORG, OTHER_ORG = uid("org"), uid("other-org")


# -- the server ------------------------------------------------------------------


def _taken(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(0.5)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture(scope="module")
def db():
    """A TrajectDB of our own; only the process started here is killed."""
    if not BINARY:
        pytest.fail("no trajectdb binary: set TRAJECTDB_BINARY, or put it on PATH")
    own = "PYTEST_XDIST_WORKER" in os.environ or _taken(PORT) or DATA.exists()
    port = _free_port() if own else PORT
    data = Path(tempfile.mkdtemp(prefix=f"{DATA.name}-", dir="/tmp")) if own else DATA
    data.mkdir(exist_ok=True)
    log = data / "server.log"
    # The server also reads TRAJECTDB_* variables; keep the caller's out.
    env = {k: v for k, v in os.environ.items() if not k.startswith("TRAJECTDB_")}
    env["TRAJECTDB_AUTO_COST_ESTIMATION"] = "false"
    with log.open("w") as output:
        process = subprocess.Popen(
            [BINARY, "serve", "--data", str(data / "db")]
            + ["--bind", f"127.0.0.1:{port}"]
            + ["--health-bind", f"127.0.0.1:{_free_port()}"]
            + ["--max-query-memory-mb", "512"],
            stdout=output,
            stderr=subprocess.STDOUT,
            env=env,
        )
    client = TrajectDbClient(f"http://127.0.0.1:{port}", timeout_seconds=20)
    try:
        for _ in range(200):
            if process.poll() is not None:
                pytest.fail(f"TrajectDB stopped: {log.read_text()[-2000:]}")
            with contextlib.suppress(TrajectDbError):
                client.select_one()
                break
            time.sleep(0.05)
        else:
            pytest.fail("TrajectDB did not become ready")
        assert apply_schema(["--url", f"http://127.0.0.1:{port}"]) == 0
        yield client
    finally:
        client.close()
        process.kill()
        process.wait()
        shutil.rmtree(data, ignore_errors=True)


@pytest.fixture
def writers(db, monkeypatch):
    """The writers' default client is the server of this file."""
    monkeypatch.setattr(spans, "get_trajectdb_client", lambda: db)
    monkeypatch.setattr(deletes, "get_trajectdb_client", lambda: db)
    return db


# -- rows ----------------------------------------------------------------------------


def span(project: str, trace: str, span_id: str, at: datetime = D, **fields: Any):
    """A stored span, as the Python writer takes it."""
    return {
        **dict.fromkeys(SPAN_FIELDS),
        "project_id": project,
        "trace_id": trace,
        "id": span_id,
        "name": span_id,
        "observation_type": "chain",
        "start_time": at,
        "end_time": at + S,
        "latency_ms": 1000,
        "status": "OK",
        "created_at": at,
        "updated_at": at,
        "deleted": False,
        "trace_name": "",
        **fields,
    }


def raw_span(project: str, trace: str, span_id: str, at: datetime = D, **fields: Any):
    """A row as the collector or a migration sends it: ids are not changed."""
    return {
        "project_id": project,
        "trace_id": trace,
        "span_id": span_id,
        "id": span_id,
        "name": span_id,
        "start_time": at.strftime("%Y-%m-%d %H:%M:%S.%f"),
        "status": "OK",
        "attributes": {},
        "_version": epoch_ns(at),
        "is_deleted": 0,
        **fields,
    }


def held(db, project: str, column: str = "span_id") -> list[str]:
    rows = db.query(
        f"SELECT {column} FROM spans WHERE project_id = {{p:String}}", {"p": project}
    ).rows
    return sorted(str(row[0]) for row in rows)


# -- the filters of a request -----------------------------------------------------------


def leaf(column: str, op: str, value: Any = None, *, kind="text", col="NORMAL", **more):
    config = {"col_type": col, "filter_type": kind, "filter_op": op, **more}
    if value is not None:
        config["filter_value"] = value
    return {"column_id": column, "filter_config": config}


def attribute(column: str, op: str, value: Any = None, *, kind="number"):
    return leaf(column, op, value, kind=kind, col="SPAN_ATTRIBUTE")


def window(start: datetime = START, end: datetime = END):
    return leaf("start_time", "between", [start, end], kind="datetime")


def page(db, cls: Any, project: Any, *filters: Any, size: int = 50, **given: Any):
    """One page, which must be whole, and whether there are more rows."""
    cursor = {k: given.pop(k) for k in list(given) if k.startswith("cursor_")}
    scope = (
        {"project_id": project}
        if isinstance(project, str)
        else {"project_ids": list(project)}
    )
    made = cls(**scope, filters=[window(), *filters], page_size=size, **given)
    found = read_bounded_filter_page(
        builder=made,
        analytics=views.TraceViewQueryService(db),
        filters=made.filters,
        key_field="trace_id" if made.GRAIN == "trace" else "id",
        page_number=0,
        page_size=size,
        deadline_ms=15_000,
        **cursor,
    )
    assert found.complete, found.error_code
    return found


def listed(db, cls: Any, project: Any, *filters: Any, **given: Any) -> list[str]:
    """The root or span ids of the page, newest first."""
    return [row["id"] for row in page(db, cls, project, *filters, **given).rows]


TRACES, SPANS, CALLS = (
    views.ObserveTraceViewListBuilder,
    views.SpanViewListBuilder,
    views.VoiceViewListBuilder,
)


# -- 1. an eval task with a time window ---------------------------------------------------


@pytest.mark.parametrize(
    ("given", "stored"),
    [
        (
            {"date_range": ["2026-12-30T13:13:05.170Z", "2026-12-30T15:13:05.170Z"]},
            {
                "date_range": [
                    "2026-12-30T13:13:05.170000Z",
                    "2026-12-30T15:13:05.170000Z",
                ]
            },
        ),
        (
            {"created_at": "2026-12-30T18:43:05+05:30"},
            {"created_at": "2026-12-30T13:13:05Z"},
        ),
    ],
)
def test_an_eval_task_keeps_a_time_window_it_can_read_again(given, stored):
    from tracer.serializers.filters import EvalTaskFiltersField

    field = EvalTaskFiltersField()
    once = field.to_internal_value(given)
    assert once == stored
    # Saving a task validates what the first validation returned.
    assert field.to_internal_value(once) == stored


# -- 2. deletes ------------------------------------------------------------------------


def forms(trace: str) -> dict[str, str]:
    return {"dashed": trace, "hex": trace.replace("-", "")}


@pytest.mark.parametrize("theirs", ["dashed", "hex"])
@pytest.mark.parametrize("ours", ["dashed", "hex"])
@pytest.mark.parametrize("asked", ["dashed", "hex"])
def test_a_delete_never_takes_another_projects_spans(db, ours, theirs, asked):
    trace, mine, other = fresh(), fresh(), fresh()
    session = fresh()
    db.insert_rows(
        "spans",
        [
            raw_span(mine, forms(trace)[ours], "mine", trace_session_id=session),
            raw_span(other, forms(trace)[theirs], "theirs"),
        ],
    )
    collected: dict[str, set[str]] = {}
    removed = deletes.delete_traces(
        mine, [forms(trace)[asked]], collect=collected, client=db
    )
    assert removed == 1
    assert collected == {trace: {"mine"}}
    assert held(db, mine) == []
    assert held(db, other) == ["theirs"]
    assert deletes.session_ids_of_traces(mine, [trace], client=db) == [session]


def test_a_trace_only_this_project_holds_is_purged_in_either_form(db):
    project, traces = fresh(), [fresh(), fresh()]
    db.insert_rows(
        "spans",
        [
            raw_span(project, traces[0], "dashed"),
            raw_span(project, traces[1].replace("-", ""), "hex"),
        ],
    )
    assert deletes.live_span_counts(project, traces, client=db) == dict.fromkeys(
        traces, 1
    )
    assert deletes.delete_traces(project, traces, client=db) == 2
    assert held(db, project) == []


def test_a_trace_without_a_session_names_no_session(db):
    project = fresh()
    traces = [fresh() for _ in range(3)]
    session = fresh()
    db.insert_rows(
        "spans",
        [
            raw_span(project, trace, f"s{n}", trace_session_id=held_session)
            for n, (trace, held_session) in enumerate(
                zip(traces, (NIL, "", session), strict=True)
            )
        ],
    )
    # Before the delete, after it, and from a row an earlier version wrote.
    assert deletes.session_ids_of_traces(project, traces, client=db) == [session]
    deletes.delete_traces(project, traces, client=db)
    assert deletes.session_ids_of_traces(project, traces, client=db) == [session]
    sources = db.query(
        "SELECT source FROM deleted_traces WHERE project_id = {p:String}",
        {"p": project},
    ).rows
    assert sorted(row[0] for row in sources) == ["", "", f"session:{session}"]
    deletes.record_deleted_traces(project, {traces[0]: {NIL}}, client=db)
    assert deletes.session_ids_of_traces(project, traces, client=db) == [session]


def saved(db, project: str) -> set[tuple[str, str]]:
    rows = db.query(
        "SELECT entity_type, entity_id FROM saved_tags WHERE project_id = {p:String}",
        {"p": project},
    ).rows
    return {(str(kind), str(entity)) for kind, entity in rows}


def test_the_saved_tags_of_a_deleted_trace_go_with_it(db):
    project, other = fresh(), fresh()
    gone, kept = fresh(), fresh()
    db.insert_rows(
        "spans",
        [
            raw_span(project, gone, "gone-1"),
            raw_span(project, gone, "in-both"),
            raw_span(project, kept, "in-both"),
            raw_span(project, kept, "kept-1"),
            raw_span(other, gone, "gone-1"),
        ],
    )
    db.insert_rows(
        "saved_tags",
        [
            {
                "project_id": of,
                "entity_type": kind,
                "entity_id": entity,
                "tags": '["a name somebody typed"]',
                "version": 1,
                "is_deleted": 0,
            }
            for of, kind, entity in (
                (project, "trace", gone),
                (project, "trace", gone.replace("-", "")),
                (project, "trace", kept),
                (project, "span", "gone-1"),
                (project, "span", "in-both"),
                (project, "span", "kept-1"),
                (other, "trace", gone),
                (other, "span", "gone-1"),
            )
        ],
    )
    deletes.delete_traces(project, [gone], client=db)
    # A tag of a span is kept under its id alone, and that id is still in use.
    assert saved(db, project) == {
        ("trace", kept),
        ("span", "in-both"),
        ("span", "kept-1"),
    }
    assert saved(db, other) == {("trace", gone), ("span", "gone-1")}


def test_a_migrated_trace_row_is_hidden_in_its_own_form(db):
    project, trace = fresh(), fresh()
    db.insert_rows(
        "curated_traces",
        [{"project_id": project, "trace_id": trace.replace("-", ""), "version": 1}],
    )
    deletes.retire_trace_rows(project, [trace, "not-a-uuid"], client=db)
    left = db.query(
        "SELECT trace_id FROM curated_traces FINAL"
        " WHERE project_id = {p:String} AND is_deleted = 0",
        {"p": project},
    ).rows
    assert left == []


# -- 3. late spans -------------------------------------------------------------------


class _Queue:
    name = "queue"

    def __init__(self) -> None:
        self.calls: list[Any] = []

    def apply_async(self, *, args, dispatch_timeout_seconds) -> None:
        self.calls.append(args)


@pytest.fixture
def queue(monkeypatch):
    import sys

    task = _Queue()
    module = SimpleNamespace(store_spans_task=task)
    monkeypatch.setitem(sys.modules, "tracer.tasks.span_tombstones", module)
    return task


@pytest.mark.parametrize("sent", ["dashed", "hex"])
@pytest.mark.parametrize("reason", [deletes.REASON_DELETED, deletes.REASON_RETENTION])
def test_a_late_span_does_not_bring_a_deleted_trace_back(writers, sent, reason):
    project, gone, live = fresh(), fresh(), fresh()
    writers.insert_rows("spans", [raw_span(project, gone, "first")])
    deletes.delete_traces(project, [gone], reason=reason)
    late = [
        span(project, forms(gone)[sent], "late"),
        span(project, live, "on-time"),
    ]
    assert spans.store_spans(late) is True
    assert held(writers, project) == ["on-time"]
    # One that got through, as before this rule, does not open the trace again.
    writers.insert_rows("spans", [raw_span(project, gone, "leaked")])
    spans.store_spans([span(project, gone, "later")])
    assert held(writers, project) == ["leaked", "on-time"]


def test_a_trace_deleted_in_one_project_takes_spans_in_another(writers):
    mine, other, trace = fresh(), fresh(), fresh()
    deletes.delete_traces(mine, [trace])
    spans.store_spans([span(mine, trace, "late"), span(other, trace, "own")])
    assert held(writers, mine) == []
    assert held(writers, other) == ["own"]


def test_a_queued_write_of_a_trace_deleted_since_stores_nothing(writers, monkeypatch):
    project, gone = fresh(), fresh()
    deletes.delete_traces(project, [gone])
    monkeypatch.setattr(
        spans, "stored_spans", lambda _ids: [span(project, gone, "queued")]
    )
    assert spans.resend_spans(["queued"]) == 0
    assert held(writers, project) == []


def test_a_deleted_span_of_a_deleted_trace_is_still_erased(writers):
    project, gone = fresh(), fresh()
    deletes.delete_traces(project, [gone])
    writers.insert_rows("spans", [raw_span(project, gone, "left")])
    spans.store_spans([span(project, gone, "left", deleted=True)])
    assert held(writers, project) == []


def test_a_late_span_waits_while_it_is_not_known_what_was_deleted(
    writers, queue, monkeypatch
):
    project = fresh()

    def down(*_args, **_given):
        raise TrajectDbConnectionError("refused")

    monkeypatch.setattr(deletes, "tombstoned_traces", down)
    assert spans.store_spans([span(project, fresh(), "waits")]) is False
    assert queue.calls == [[["waits"], []]]
    assert held(writers, project) == []


def test_ingestion_makes_no_trace_for_a_late_span(writers, monkeypatch):
    from tracer.utils import trace_ingestion

    project, gone, live = fresh(), fresh(), fresh()
    deletes.delete_traces(project, [gone])
    batch = [
        {"project": SimpleNamespace(id=project), "trace": trace}
        for trace in (gone.replace("-", ""), live, gone)
    ]
    assert trace_ingestion._without_deleted_traces(batch) == [batch[1]]
    assert trace_ingestion.deleted_traces_among(
        [(uuid.UUID(project), uuid.UUID(gone)), (project, live), (project, None)]
    ) == {(project, gone)}

    # The endpoints go on when it cannot be read: the writer asks again.
    def down(*_args, **_given):
        raise TrajectDbConnectionError("refused")

    monkeypatch.setattr(trace_ingestion, "tombstoned_traces", down)
    assert trace_ingestion._without_deleted_traces(batch) == batch


# -- 4. filters on an attribute ----------------------------------------------------------

NUMBERS = {
    "n3": 3,
    "n63": 63.0,
    "n200": 200,
    "n300": 300,
    "n70000": 70_000,
    "n2e31": 2**31,
    "n2e40": 2**40,
    "minus3": -3,
    "minus300": -300,
    "minus70000": -70_000,
    "half": 1.5,
    "huge": 1e20,
    "huger": 3e20,
}
# Neither is a number, whatever it reads like.
OTHERS = {"text3": "3", "text": "junk", "yes": True}


@pytest.fixture(scope="module", params=["collector", "python"])
def scored(db, request):
    """One trace for each value, with the value on a child span."""
    project = uid(f"scores-{request.param}")
    if db.query(
        "SELECT count() FROM spans WHERE project_id = {p:String}", {"p": project}
    ).scalar(0):
        return project
    rows = []
    for n, (name, value) in enumerate({**NUMBERS, **OTHERS}.items()):
        trace, at = uid(f"scores-{name}"), D + n * M
        if request.param == "collector":
            rows += [
                raw_span(project, trace, name, at),
                raw_span(
                    project,
                    trace,
                    f"{name}-child",
                    at + S,
                    parent_span_id=name,
                    attributes={"qa.score": value},
                ),
            ]
        else:
            rows += [
                span(project, trace, name, at),
                span(
                    project,
                    trace,
                    f"{name}-child",
                    at + S,
                    parent_span_id=name,
                    span_attributes={"qa.score": value},
                ),
            ]
    if request.param == "collector":
        db.insert_rows("spans", rows)
    else:
        spans.write_spans(rows, client=db)
    return project


NUMBER_CASES = [
    ("equals", 3, lambda v: v == 3),
    ("equals", 63, lambda v: v == 63),
    ("equals", 300, lambda v: v == 300),
    ("equals", 2**31, lambda v: v == 2**31),
    ("equals", 1.5, lambda v: v == 1.5),
    ("greater_than", 60, lambda v: v > 60),
    ("less_than", 0, lambda v: v < 0),
    ("less_than_or_equal", -300, lambda v: v <= -300),
    ("between", [2, 250], lambda v: 2 <= v <= 250),
    ("not_equals", 3, lambda v: v != 3),
    ("in", [3, -70_000], lambda v: v in (3, -70_000)),
    ("not_in", [3, 200], lambda v: v not in (3, 200)),
    ("not_between", [-300, 70_000], lambda v: not -300 <= v <= 70_000),
    # The server refuses these as whole numbers.
    ("equals", 1e20, lambda v: v == 1e20),
    ("greater_than", 1e20, lambda v: v > 1e20),
    ("less_than", 1e20, lambda v: v < 1e20),
    ("greater_than", -1e20, lambda v: True),
    ("less_than", 1.7e308, lambda v: True),
    ("greater_than", 2.0**63, lambda v: v > 2**63),
    ("in", [3, 1e20], lambda v: v in (3, 1e20)),
    ("between", [2**40, 1e20], lambda v: 2**40 <= v <= 1e20),
]


@pytest.mark.parametrize(
    ("op", "value", "meets"), NUMBER_CASES, ids=[f"{o}-{v}" for o, v, _ in NUMBER_CASES]
)
def test_a_number_filter_finds_every_number(db, scored, op, value, meets):
    # A whole number above 2^53 leaves the Python writer as overflow JSON; none
    # of these does.
    wanted = [name for name, number in NUMBERS.items() if meets(number)]
    item = attribute("qa.score", op, value)
    assert listed(db, TRACES, scored, item) == wanted[::-1]
    assert listed(db, SPANS, scored, item) == [f"{name}-child" for name in wanted[::-1]]


@pytest.mark.parametrize("column", ["cost", "total_tokens", "latency_ms"])
def test_a_number_no_column_can_hold_is_no_error(db, scored, column):
    everything = [*NUMBERS, *OTHERS][::-1]
    above = leaf(column, "greater_than", 1e20, kind="number")
    below = leaf(column, "less_than", 1e20, kind="number")
    for cls in (TRACES, SPANS):
        assert listed(db, cls, scored, above) == []
    assert listed(db, TRACES, scored, below) == everything


TEXTS = {
    "plain": "Pune",
    "folded": "pUNE",
    "longer": "Pune West",
    "wild": "P%ne",
    "under": "P_ne",
    "slash": "a\\b",
    "lines": "first\nPUNE\nlast",
    "accent": "École",
    "three": "3",
    "true": "true",
    "number": 3,
    "yes": True,
}
TEXT_CASES = [
    ("equals", "pune", ["plain", "folded"]),
    ("equals", "P%ne", ["wild"]),
    ("equals", "p_ne", ["under"]),
    ("equals", "a\\b", ["slash"]),
    ("equals", "école", ["accent"]),
    ("equals", "3", ["three"]),
    ("equals", "TRUE", ["true"]),
    ("contains", "un", ["plain", "folded", "longer", "lines"]),
    ("contains", "%", ["wild"]),
    ("contains", "ru", ["true"]),
    ("starts_with", "pune", ["plain", "folded", "longer"]),
    ("ends_with", "west", ["longer"]),
    ("in", ["PUNE", "3"], ["plain", "folded", "three"]),
    ("in", ["pune", *(f"no-{n}" for n in range(40))], ["plain", "folded"]),
    (
        "not_equals",
        "pune",
        ["longer", "wild", "under", "slash", "lines", "accent", "three", "true"],
    ),
    (
        "not_in",
        ["pune", "true"],
        ["longer", "wild", "under", "slash", "lines", "accent", "three"],
    ),
    (
        "not_contains",
        "pune",
        ["wild", "under", "slash", "accent", "three", "true"],
    ),
]


@pytest.fixture(scope="module")
def texts(db):
    project = uid("texts")
    db.insert_rows(
        "spans",
        [
            raw_span(
                project,
                uid(f"texts-{name}"),
                name,
                D + n * M,
                attributes={"city": value},
                model=value if isinstance(value, str) else "",
            )
            for n, (name, value) in enumerate(TEXTS.items())
        ],
    )
    return project


@pytest.mark.parametrize(
    ("op", "value", "wanted"),
    TEXT_CASES,
    ids=[f"{op}-{n}" for n, (op, _, _) in enumerate(TEXT_CASES)],
)
def test_a_text_filter_ignores_case_and_nothing_else(db, texts, op, value, wanted):
    item = attribute("city", op, value, kind="text")
    assert sorted(listed(db, SPANS, texts, item)) == sorted(wanted)
    assert sorted(listed(db, TRACES, texts, item)) == sorted(wanted)
    if op in ("equals", "contains", "in"):
        assert sorted(listed(db, SPANS, texts, leaf("model", op, value))) == sorted(
            wanted
        )


# -- 5. provider, cost and tokens ------------------------------------------------------------


def llm(tokens: tuple[int, int] = (10, 5), cost: float = 1.0, **fields: Any):
    return {
        "observation_type": "llm",
        "model": "gpt-4o",
        "provider": "openai",
        "prompt_tokens": tokens[0],
        "completion_tokens": tokens[1],
        "total_tokens": sum(tokens),
        "cost": cost,
        **fields,
    }


def agent(tokens: tuple[int, int] = (10, 5), cost: float = 1.0, **fields: Any):
    attributes = {"gen_ai.operation.name": "invoke_agent", **fields.pop("more", {})}
    return {
        **llm(tokens, cost),
        "observation_type": "agent",
        "model": "",
        "provider": "",
        "span_attributes": attributes,
        **fields,
    }


UNKNOWN, ASIDE = {"fi.cost.kind": "unknown"}, {"fi.usage.contribution": "none"}
# Trace -> its spans, as ``(id, parent, fields)``, and the ``(cost, tokens, input,
# output)`` that a person reading them would count.
USAGE: dict[str, tuple[list[tuple[str, str | None, dict]], tuple]] = {
    "plain": ([("r", None, {}), ("a", "r", llm()), ("b", "r", llm())], (2, 30, 20, 10)),
    # The agent repeats its two calls, one of them below another span.
    "wrapped": (
        [
            ("r", None, agent((20, 10), 2)),
            ("a", "r", llm()),
            ("loop", "r", {}),
            ("b", "loop", llm()),
        ],
        (2, 30, 20, 10),
    ),
    # Two levels, each with the same usage.
    "nested": (
        [("r", None, agent()), ("in", "r", agent()), ("a", "in", llm())],
        (1, 15, 10, 5),
    ),
    # An agent that used more than its call reports usage of its own.
    "more": ([("r", None, agent((100, 5), 9)), ("a", "r", llm())], (10, 120, 110, 10)),
    # Of two agents one repeats its calls and one does not: needs the parents.
    "mixed": (
        [
            ("r", None, {}),
            ("one", "r", agent((20, 10), 2)),
            ("a", "one", llm()),
            ("b", "one", llm()),
            ("two", "r", agent((3, 4), 0.5)),
            ("c", "two", llm((1, 1), 0.25)),
        ],
        (2.75, 39, 24, 15),
    ),
    # An outer agent repeats the calls of the inner ones, and each inner its own.
    "crew": (
        [
            ("r", None, agent((30, 15), 3)),
            ("one", "r", agent((10, 5), 1)),
            ("a", "one", llm()),
            ("two", "r", agent((20, 10), 2)),
            ("b", "two", llm((20, 10), 2)),
        ],
        (3, 45, 30, 15),
    ),
    # A Pydantic run is compared with its direct children alone.
    "pydantic": (
        [
            ("r", None, {**llm(), "observation_type": "chain", "name": "pydantic_ai.agent.run"}),
            ("a", "r", llm()),
        ],
        (1, 15, 10, 5),
    ),
    "aside": (
        [("r", None, agent(more=ASIDE)), ("a", "r", llm())],
        (1, 15, 10, 5),
    ),
    "unpriced": (
        [
            ("r", None, {}),
            # The server prices a call without a cost, unless it does not know
            # the model.
            ("a", "r", llm(cost=0, model="in-house", span_attributes=UNKNOWN)),
            ("b", "r", llm()),
        ],
        (None, 30, 20, 10),
    ),
    "unpriced-aside": (
        [
            ("r", None, {"span_attributes": {**UNKNOWN, **ASIDE}}),
            ("a", "r", llm()),
        ],
        (1, 15, 10, 5),
    ),
    # A total sent without its input and output.
    "total-only": (
        [
            ("r", None, {}),
            ("a", "r", {**llm((0, 0), 1), "total_tokens": 7}),
            ("b", "r", llm()),
        ],
        (2, 22, 10, 5),
    ),
}
USAGE_COLUMNS = ("cost", "total_tokens", "prompt_tokens", "completion_tokens")


@pytest.fixture(scope="module")
def used(db):
    project = uid("usage")
    spans.write_spans(
        [
            span(
                project,
                uid(f"usage-{name}"),
                f"{name}-{span_id}",
                D + n * M + k * S,
                parent_span_id=f"{name}-{parent}" if parent else None,
                **fields,
            )
            for n, (name, (members, _)) in enumerate(USAGE.items())
            for k, (span_id, parent, fields) in enumerate(members)
        ],
        client=db,
    )
    return project


def usage_name(root_id: str) -> str:
    return root_id.removesuffix("-r")


@pytest.mark.parametrize("name", USAGE)
def test_a_trace_row_and_the_totals_count_usage_once(db, used, name):
    trace, expected = uid(f"usage-{name}"), USAGE[name][1]
    service = views.TraceViewQueryService(db)
    root = {
        "project_id": used,
        "trace_id": trace,
        "input": "x",
        "output": "",
        "id": f"{name}-r",
    }
    rolled = views.read_trace_rollups(service, [root])[(used, trace)]
    row = dict(root)
    views.apply_trace_rollup(row, rolled)
    assert [row[c] for c in USAGE_COLUMNS] == [
        None if value is None else pytest.approx(value) for value in expected
    ]
    columns = ["cost_usd", "total_tokens", "input_tokens", "output_tokens"]
    sql = trace_totals_sql(columns, "project_id = {p:String} AND trace_id = {t:String}")
    (totals,) = db.query(f"SELECT * FROM {sql} AS u", {"p": used, "t": trace}).as_dicts()
    assert bool(totals["unpriced"]) is (expected[0] is None)
    for column, value in zip(columns, expected, strict=True):
        if value is not None:
            assert totals[f"u_{column}"] == pytest.approx(value), column


@pytest.mark.parametrize("position", range(4), ids=USAGE_COLUMNS)
@pytest.mark.parametrize("direction", ["asc", "desc"])
def test_a_list_sorts_by_what_its_rows_show(db, used, position, direction):
    made = TRACES(project_id=used, filters=[window()], page_size=50)
    result, total = views.read_sorted_page(
        views.TraceViewQueryService(db),
        made,
        [{"column_id": USAGE_COLUMNS[position], "direction": direction}],
        timeout_ms=lambda: 15_000,
    )
    shown = [USAGE[usage_name(row["id"])][1][position] for row in result.data]
    known = [value for value in shown if value is not None]
    assert known == sorted(known, reverse=direction == "desc")
    # A trace without a price comes last.
    assert shown[: len(known)] == known
    assert total == len(shown) == len(USAGE)


@pytest.mark.parametrize(
    ("position", "op", "value", "meets"),
    [
        (0, "equals", 1, lambda v: v == 1),
        (0, "greater_than", 2, lambda v: v > 2),
        (1, "equals", 15, lambda v: v == 15),
        (1, "equals", 22, lambda v: v == 22),
        (1, "greater_than", 30, lambda v: v > 30),
        (2, "less_than_or_equal", 10, lambda v: v <= 10),
        (3, "between", [10, 15], lambda v: 10 <= v <= 15),
    ],
)
def test_a_list_filters_by_what_its_rows_show(db, used, position, op, value, meets):
    item = leaf(USAGE_COLUMNS[position], op, value, kind="number")
    wanted = [
        name
        for name, (_, expected) in USAGE.items()
        if expected[position] is not None and meets(expected[position])
    ]
    found = [usage_name(root) for root in listed(db, TRACES, used, item)]
    assert found == wanted[::-1]


def test_the_totals_of_a_prototype_list_are_those_of_its_rows(db, used):
    made = views.TraceViewListBuilder(project_id=used, filters=[window()])
    (totals,) = views.TraceViewQueryService(db).run(*made.totals_query()).data
    tokens = [expected[1] for _, expected in USAGE.values()]
    # The unpriced call adds the nothing it is stored with to its trace's 1.
    costs = [1 if expected[0] is None else expected[0] for _, expected in USAGE.values()]
    assert totals["total_traces"] == len(USAGE)
    assert totals["total_cost"] == pytest.approx(sum(costs))
    assert totals["avg_cost"] == pytest.approx(sum(costs) / len(costs))
    assert totals["avg_tokens"] == pytest.approx(sum(tokens) / len(tokens))


def test_the_provider_of_a_trace_is_that_of_its_first_model_call(db):
    project, trace = fresh(), fresh()
    spans.write_spans(
        [
            span(project, trace, "root", input="hello", output="there"),
            span(project, trace, "tool", D + S, provider="tooling"),
            span(project, trace, "call", D + 2 * S, **llm(provider="", model="")),
            span(project, trace, "named", D + 3 * S, **llm(provider="anthropic")),
            span(project, trace, "last", D + 4 * S, **llm(provider="openai")),
        ],
        client=db,
    )
    (row,) = page(db, TRACES, project).rows
    (content,) = views.read_trace_page_content(views.TraceViewQueryService(db), [row])
    views.apply_trace_rollup(row, content)
    assert (row["provider"], row["model"]) == ("anthropic", "gpt-4o")


def loaded(db, project: str, trace: str, *fields: str) -> dict[str, dict]:
    reader = TrajectDbSpanReader(db)
    scope = SpanReadScope.of(project_id=project)
    rows = reader.index(scope, "trace_id", [trace], fields=list(fields))
    return {row["id"]: row for row in rows}


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"total_tokens": 7}, 7),
        ({"total_tokens": 7, "span_attributes": {"gen_ai.usage.total_tokens": 7}}, 7),
        ({"span_attributes": {"gen_ai.usage.total_tokens": "9"}}, 9),
        ({"span_attributes": {"gen_ai.usage.total_tokens": "many"}}, 0),
        ({"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}, 7),
        ({"total_tokens": 7, "span_attributes": ASIDE}, 0),
        ({}, 0),
    ],
)
def test_a_total_without_its_parts_is_kept(db, fields, expected):
    project, trace = fresh(), fresh()
    spans.write_spans([span(project, trace, "only", **fields)], client=db)
    assert loaded(db, project, trace, "total_tokens")["only"]["total_tokens"] == expected
    totals = TrajectDbSpanReader(db).trace_aggregate(trace)
    assert totals["total_tokens"] == expected
    if fields.get("span_attributes") == {"gen_ai.usage.total_tokens": "many"}:
        # A total that is no number is met by no filter on it: telling it from a
        # number would read every span whole.
        return
    # The span list filters by the number it shows.
    for op, value, found in (
        ("equals", expected, True),
        ("greater_than", expected, False),
        ("less_than", expected + 1, True),
    ):
        item = leaf("total_tokens", op, value, kind="number")
        assert bool(listed(db, SPANS, project, item)) is found, op


@pytest.mark.parametrize(
    ("cost", "attributes", "expected"),
    [
        (0.0, UNKNOWN, None),
        (0.0, {**UNKNOWN, **ASIDE}, 0.0),
        (0.0, {"fi.cost.kind": "provider_reported"}, 0.0),
        (0.125, {}, 0.125),
    ],
)
def test_a_span_shows_the_cost_the_trace_page_shows(db, cost, attributes, expected):
    project, trace = fresh(), fresh()
    # A model the server has no price for: it replaces a cost of 0 by its own
    # estimate where it has one.
    call = llm(cost=cost, model="in-house", span_attributes=attributes)
    spans.write_spans([span(project, trace, "only", **call)], client=db)
    assert loaded(db, project, trace, "cost")["only"]["cost"] == expected
    entry = views._span_entry(
        {"id": "only", "cost": cost, "span_attributes": attributes}, project, set(), []
    )
    assert entry["observation_span"]["cost"] == expected
    unknown = leaf("cost", "is_null", kind="number")
    assert bool(listed(db, SPANS, project, unknown)) is (expected is None)


def test_an_eval_counts_an_agent_and_its_calls_once(db, used):
    reader = TrajectDbSpanReader(db)
    repeated = {
        "wrapped": {"r"},
        "nested": {"r", "in"},
        "mixed": {"one"},
        "crew": {"r", "one", "two"},
        "pydantic": {"r"},
    }
    for name in USAGE:
        read = reader.list_by_trace(uid(f"usage-{name}"), project_id=used)
        found = repeated_usage_summary_ids([vars(one) for one in read])
        assert found == {f"{name}-{i}" for i in repeated.get(name, ())}, name


def test_a_count_of_a_trace_is_of_the_callers_projects(db):
    mine, other, trace = fresh(), fresh(), fresh()
    db.insert_rows(
        "spans",
        [
            raw_span(mine, trace, "mine"),
            raw_span(other, trace, "theirs-1"),
            raw_span(other, trace, "theirs-2"),
        ],
    )
    reader = TrajectDbSpanReader(db)
    assert reader.count_by_trace(trace, project_id=mine) == 1
    assert reader.count_by_trace(trace, project_ids=[mine, other]) == 3
    assert reader.exists_for_trace(trace, project_id=other) is True
    assert reader.exists_for_trace(trace, project_id=fresh()) is False
    # No project is an empty answer, and a forgotten one no answer at all.
    assert reader.count_by_trace(trace, project_ids=[]) == 0
    assert reader.count_by_trace(trace, project_id=mine, project_ids=[other]) == 0
    for unscoped in ({}, {"project_id": None}, {"project_id": ""}):
        for read in (reader.count_by_trace, reader.exists_for_trace):
            with pytest.raises(UnscopedSpanReadError):
                read(trace, **unscoped)
    with pytest.raises(UnscopedSpanReadError):
        reader._count(["trace_id = {t:String}"], {"t": trace})
    assert reader.count_by_project(other) == 2


# -- 6. a voice call by its prompt version -------------------------------------------------


@pytest.mark.parametrize(
    ("op", "value", "wanted"),
    [
        ("equals", "v2", ["collector", "python"]),
        ("equals", "7", ["number"]),
        ("not_equals", "v2", ["number", "template"]),
        ("in", ["v1", "7"], ["template", "number"]),
        ("contains", "V", ["collector", "python", "template"]),
        ("is_null", None, ["none"]),
        ("is_not_null", None, ["collector", "python", "number", "template"]),
    ],
)
def test_a_call_is_found_by_the_prompt_version_its_sender_gave(db, op, value, wanted):
    project = uid("prompt-calls")
    call = {"observation_type": "conversation"}
    if not held(db, project):
        spans.write_spans(
            [
                span(project, uid(f"prompt-{name}"), name, D, **call, span_attributes=given)
                for name, given in (
                    ("python", {"prompt_version": "v2"}),
                    ("number", {"prompt_version": 7}),
                    ("template", {"llm.prompt_template.version": "v1"}),
                    ("none", {}),
                )
            ],
            client=db,
        )
        given = {**call, "prompt_version": "v2"}
        db.insert_rows(
            "spans",
            [raw_span(project, uid("prompt-collector"), "collector", D, **call, attributes=given)],
        )
    item = leaf("prompt_version", op, value, col="SYSTEM_METRIC")
    assert sorted(listed(db, CALLS, project, item)) == sorted(wanted)


# -- 7. a lookup of users that is refused ---------------------------------------------------


@pytest.mark.parametrize("code", [497, None])
def test_a_refused_lookup_of_users_leaves_the_list_up(code):
    from tracer.views.trace import _collect_trace_enrichment_futures

    def failed(error: Exception) -> Future:
        future: Future = Future()
        future.set_exception(error)
        return future

    refusal = TrajectDbPermissionError("private server detail", status=403, code=code)
    found, degraded = _collect_trace_enrichment_futures(
        {failed(refusal): "users"}, timeout_seconds=1
    )
    assert found == {"users": None}
    assert degraded == ("TrajectDbPermissionError", code)
    # Only the users may be missing, and only for a refusal.
    with pytest.raises(TrajectDbPermissionError):
        _collect_trace_enrichment_futures({failed(refusal): "content"}, timeout_seconds=1)
    with pytest.raises(ValueError, match="compiler"):
        _collect_trace_enrichment_futures(
            {failed(ValueError("compiler")): "users"}, timeout_seconds=1
        )


# -- 8. scores that name no project ------------------------------------------------------------

LABEL = uid("label")
PROJECT, SIBLING, FOREIGN = uid("scored"), uid("scored-sibling"), uid("scored-foreign")
# Span -> the projects that hold it (each in a trace of its own name), the project
# and organization its score names, and whether PROJECT may show it.
SCORED_SPANS = {
    "stamped": ((PROJECT,), PROJECT, ORG, True),
    "unstamped": ((PROJECT,), None, ORG, True),
    "blank-stamp": ((PROJECT,), "", ORG, True),
    "stamped-elsewhere": ((PROJECT, SIBLING), SIBLING, ORG, False),
    "of-another-organization": ((PROJECT,), None, OTHER_ORG, False),
    "of-no-organization": ((PROJECT,), None, None, False),
    "in-two-projects": ((PROJECT, SIBLING), None, ORG, False),
    "in-the-sibling": ((SIBLING,), None, ORG, False),
    # Another customer replayed the id. It says nothing about whose score it is.
    "also-foreign": ((PROJECT, FOREIGN), None, ORG, True),
}
UNSTAMPED = views.UnstampedScores(ORG, (PROJECT, SIBLING))


@pytest.fixture(scope="module", params=["span", "trace", "both"])
def annotated(db, request):
    """The label the scores have, each naming its span, its trace or both."""
    label = uid(f"label-{request.param}")
    if not held(db, PROJECT):
        db.insert_rows(
            "spans",
            [
                raw_span(project, uid(f"scored-{name}"), name, D + n * M)
                for n, (name, (holders, *_)) in enumerate(SCORED_SPANS.items())
                for project in holders
            ],
        )
    db.insert_rows(
        ANNOTATION_TABLE,
        [
            {
                "id": uid(f"score-{request.param}-{name}"),
                "_peerdb_version": 1,
                "created_at": "2026-12-01 12:00:00+00",
                "deleted": False,
                "label_id": label,
                "trace_id": uid(f"scored-{name}") if request.param != "span" else None,
                "observation_span_id": name if request.param != "trace" else None,
                "annotator_id": uid("mia"),
                "value": '{"rating": 4}',
                "tracer_project_id": stamp,
                "organization_id": organization,
                "score_source": "human",
                "source_type": "trace",
            }
            for name, (_, stamp, organization, _) in SCORED_SPANS.items()
        ],
    )
    return request.param, label


SHOWN = [name for name, (*_, shown) in SCORED_SPANS.items() if shown]


def test_an_annotation_filter_finds_scores_without_a_project(db, annotated):
    names, label = annotated
    rated = leaf(label, "equals", 4, kind="number", col="ANNOTATION")
    for cls in (TRACES, SPANS):
        if cls is SPANS and names == "trace":
            continue  # a score of a trace is of none of its spans
        found = listed(db, cls, PROJECT, rated, unstamped_scores=UNSTAMPED)
        assert found == SHOWN[::-1], cls
        # Whoever does not know the organization sees only stamped scores.
        assert listed(db, cls, PROJECT, rated) == ["stamped"], cls
        complete = leaf("has_annotation", "equals", True, kind="boolean")
        given = {"annotation_label_ids": [label], "unstamped_scores": UNSTAMPED}
        assert listed(db, cls, PROJECT, complete, **given) == SHOWN[::-1], cls
        absent = leaf(label, "is_null", col="ANNOTATION")
        without = [name for name, (held_by, *_) in SCORED_SPANS.items() if PROJECT in held_by]
        assert listed(db, cls, PROJECT, absent, unstamped_scores=UNSTAMPED) == [
            name for name in reversed(without) if name not in SHOWN
        ], cls


def test_the_cells_show_the_scores_the_filter_finds(db, annotated):
    names, label = annotated
    if names == "trace":
        pytest.skip("a score of a trace is no cell of a span")
    service = views.TraceViewQueryService(db)
    identities = [
        (PROJECT, uid(f"scored-{name}"), name)
        for name, (holders, *_) in SCORED_SPANS.items()
        if PROJECT in holders
    ]
    rows = views.read_span_annotations(service, identities, [label], unstamped=UNSTAMPED)
    assert sorted(row["observation_span_id"] for row in rows) == sorted(SHOWN)
    assert {row["tracer_project_id"] for row in rows} == {PROJECT}
    alone = views.read_span_annotations(service, identities, [label])
    assert [row["observation_span_id"] for row in alone] == ["stamped"]


def test_a_foreign_project_never_sees_an_unstamped_score(db, annotated):
    _, label = annotated
    rated = leaf(label, "equals", 4, kind="number", col="ANNOTATION")
    theirs = views.UnstampedScores(OTHER_ORG, (FOREIGN,))
    assert listed(db, TRACES, FOREIGN, rated, unstamped_scores=theirs) == []


# -- 9. a page that asks something of a trace's other spans ---------------------------------------

MODELS, CITY = ("red", "green"), "city"
OTHER = uid("paged-other")
PAGED = uid("paged")


def paged_rows(project: str) -> list[dict[str, Any]]:
    """120 traces in which the shapes that could end a page early repeat."""
    rows = []
    for n in range(120):
        trace, at = uid(f"paged-{n}"), D + (n // 3) * M  # three share an instant
        name = f"{project[:4]}-{n:03d}"
        found = {"model": MODELS[n % 2], "attributes": {"size": n % 10, CITY: "Goa"}}
        if n % 10 == 3:
            found["attributes"]["size"] = str(n % 10)  # a text that reads as a number
        child_at = at - 30 * M if n % 7 == 0 else at + S  # before its root
        if n % 5 != 4:  # every fifth trace has no root
            rows.append(raw_span(project, trace, f"{name}-root", at))
            if n % 6 == 0:  # and some have a second one
                rows.append(raw_span(project, trace, f"{name}-again", at + 5 * S))
        rows.append(
            raw_span(project, trace, f"{name}-kid", child_at, parent_span_id="up", **found)
        )
        if n % 11 == 0:
            rows[-1]["attributes"]["fi.simulation.origin"] = "simulation"
    return rows


@pytest.fixture(scope="module")
def paged(db):
    rows = [*paged_rows(PAGED), *paged_rows(OTHER)]
    db.insert_rows("spans", rows)
    return rows


def expected_page(rows, projects, meets) -> list[tuple[str, str]]:
    """``(project, root)`` of each trace whose spans meet, by reading them all."""
    traces: dict[tuple[str, str], list[dict]] = {}
    for row in rows:
        if row["project_id"] in projects:
            traces.setdefault((row["project_id"], row["trace_id"]), []).append(row)
    found = []
    for (project, trace), members in traces.items():
        roots = [m for m in members if "parent_span_id" not in m]
        if roots and meets(members):
            first = min(roots, key=lambda m: (m["start_time"], m["span_id"]))
            place = (first["start_time"], trace, project)
            found.append((place, (project, first["span_id"])))
    return [identity for _, identity in sorted(found, reverse=True)]


def size_of(row) -> Any:
    size = row["attributes"].get("size")
    return size if isinstance(size, int) else None


PAGE_CASES = {
    "text": (
        [leaf("model", "equals", "RED")],
        lambda spans: any(s.get("model") == "red" for s in spans),
    ),
    "number": (
        [attribute("size", "greater_than", 2)],
        lambda spans: any((size_of(s) or 0) > 2 for s in spans),
    ),
    "a number that is mostly text": (
        [attribute("size", "equals", 3)],
        lambda spans: any(size_of(s) == 3 for s in spans),
    ),
    "two of them": (
        [leaf("model", "equals", "green"), attribute("size", "less_than", 8)],
        lambda spans: any(s.get("model") == "green" for s in spans)
        and any(size_of(s) is not None and size_of(s) < 8 for s in spans),
    ),
    "every trace": (
        [attribute(CITY, "equals", "goa", kind="text")],
        lambda spans: True,
    ),
    "none": ([attribute(CITY, "equals", "nowhere", kind="text")], lambda spans: False),
    "not there": (
        [attribute("size", "is_null")],
        lambda spans: all("size" not in s["attributes"] for s in spans),
    ),
    "not simulated": (
        [],
        lambda spans: all("fi.simulation.origin" not in s["attributes"] for s in spans),
    ),
}


@pytest.mark.parametrize("size", [3, 7, 200])
@pytest.mark.parametrize("projects", [(PAGED,), (PAGED, OTHER)], ids=["one", "two"])
@pytest.mark.parametrize("case", PAGE_CASES)
def test_the_pages_of_a_filtered_list_are_the_whole_list(db, paged, case, projects, size):
    filters, meets = PAGE_CASES[case]
    wanted = expected_page(paged, projects, meets)
    given = {"simulation_filter": "exclude"} if case == "not simulated" else {}
    scope = projects[0] if len(projects) == 1 else projects
    # The page statement alone: fewer rows than its limit must mean that there
    # are no more, since the reader takes it so. A second root has a row too.
    made = TRACES(
        **({"project_id": scope} if len(projects) == 1 else {"project_ids": projects}),
        filters=[window(), *filters],
        **given,
    )
    low, high = views.to_ns(made.start_date), views.to_ns(made.end_date)
    sql, params = made.page_query(low_ns=low, high_ns=high, limit=size)
    roots = {(p, s) for p, _, s, _ in db.query(sql, params).rows}
    every = {
        (row["project_id"], row["span_id"])
        for row in paged
        if "parent_span_id" not in row
        and (row["project_id"], row["span_id"].rsplit("-", 1)[0])
        in {(p, root.rsplit("-", 1)[0]) for p, root in wanted}
    }
    assert roots <= every
    assert len(roots) == min(size, len(every))

    # And page after page, with the cursor of the row before.
    read: list[tuple[str, str]] = []
    cursor: dict[str, Any] = {}
    for _ in range(12 if size < 200 else 2):
        found = page(db, TRACES, scope, *filters, size=size, **given, **cursor)
        read += [(row["project_id"], row["id"]) for row in found.rows]
        if not found.has_more:
            break
        last = found.rows[-1]
        token = last["trace_id"]
        if len(projects) > 1:
            token = (last["trace_id"], last["project_id"])
        cursor = {"cursor_start_time": last["start_time"], "cursor_order_token": token}
    assert read == wanted[: len(read)]
    if size == 200:
        assert read == wanted


@pytest.mark.parametrize("case", PAGE_CASES)
def test_the_count_and_the_sorted_list_agree_with_the_pages(db, paged, case):
    filters, meets = PAGE_CASES[case]
    given = {"simulation_filter": "exclude"} if case == "not simulated" else {}
    made = TRACES(project_id=PAGED, filters=[window(), *filters], page_size=200, **given)
    wanted = [root for _, root in expected_page(paged, (PAGED,), meets)]
    order = [{"column_id": "created_at", "direction": "desc"}]
    result, total = views.read_sorted_page(
        views.TraceViewQueryService(db), made, order, timeout_ms=lambda: 15_000
    )
    assert total == len(wanted)
    assert sorted(row["id"] for row in result.data) == sorted(wanted)


# -- 10. the filter compiler the charts and the public API use ------------------------------------


@pytest.fixture(scope="module")
def named(db):
    project = uid("named")
    db.insert_rows(
        "spans",
        [
            raw_span(project, uid("named-c"), "collector", name="checkout", session_id="s-1"),
            raw_span(project, uid("named-o"), "other", name="refund"),
        ],
    )
    spans.write_spans(
        [
            span(
                project,
                uid("named-p"),
                "python",
                name="step",
                trace_name="Checkout",
                trace_session_id=uid("named-session"),
                span_attributes={"size": 5},
            )
        ],
        client=db,
    )
    return project


@pytest.mark.parametrize(
    ("item", "wanted"),
    [
        (leaf("trace_name", "equals", "checkout"), ["collector", "python"]),
        (leaf("trace_name", "contains", "FUN"), ["other"]),
        (leaf("trace_name", "not_equals", "checkout"), ["other"]),
        (leaf("trace_name", "in", ["refund", "nope"]), ["other"]),
        (leaf("trace_name", "equals", "step"), []),
        (leaf("trace_session_id", "equals", "s-1"), ["collector"]),
        (leaf("trace_session_id", "equals", uid("named-session")), ["python"]),
        (leaf("session_id", "equals", uid("named-session")), ["python"]),
        (attribute("size", "less_than", 1e20), ["python"]),
        (attribute("size", "greater_than", 1e20), []),
        (attribute("size", "in", [5, 1e20]), ["python"]),
    ],
)
def test_the_shared_filters_read_both_writers_rows(db, named, item, wanted):
    predicate, params = TrajectDbFilterCompiler(alias="").compile([item], strict=True)
    rows = db.query(
        f"SELECT span_id FROM spans WHERE project_id = {{p:String}} AND ({predicate})",
        {**params, "p": named},
    ).rows
    assert sorted(row[0] for row in rows) == wanted


def test_a_trace_without_a_name_shows_the_name_of_its_root(db, named):
    sql, params = TraceListQueryBuilder(project_id=named, filters=[window()]).build()
    rows = db.query(sql, params).as_dicts()
    assert {row["id"]: row["name"] for row in rows} == {
        "collector": "checkout",
        "other": "refund",
        "python": "Checkout",
    }


def test_the_filters_bind_what_they_are_given(db, texts):
    """No text of a request ends its own pattern."""
    for value in ("' OR 1=1 --", "\\' OR 1=1 --", "%' OR '1'='1", '"', "\\"):
        found = listed(db, SPANS, texts, attribute("city", "equals", value, kind="text"))
        assert found == [], json.dumps(value)
