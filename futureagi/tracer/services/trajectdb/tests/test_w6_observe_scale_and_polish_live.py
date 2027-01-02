"""The Observe lists over many spans, and over spans of every writer, on a real
TrajectDB.

A span says among its attributes whether it is a root and which tags it has
(``writers.adapter.ROOT_MARK`` and ``TAGS_MARK``), so that the lists need not
read every span whole. Older spans do not say it and must be found all the same:
the lists are read here over a mix of both, with every expected row given by
hand. The last test loads ``W6_SCALE_SPANS`` spans (100,000), checks each list
against the slow statement it replaces, and prints both times (``pytest -s``).

    pytest --noconftest tracer/services/trajectdb/tests/test_w6_observe_scale_and_polish_live.py

The server is started here on 127.0.0.1:14496 (``TRAJECTDB_W6_OBSERVE_PORT``)
with its data in ``/tmp/fagi-w6-m2``, or on a free port and in a folder of its
own when either is taken, and is killed with its data at the end. A server that
does not start fails the run. No test reads PostgreSQL.
"""

# ruff: noqa: E402 - the app's modules need django.setup() first
from __future__ import annotations

import contextlib
import json
import os
import random
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pytest

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")

import django

django.setup()

from model_hub.utils.span_usage import usage_row
from tracer.selectors.eval_tasks.eligible_rows import EligibleRows
from tracer.selectors.trace_filter_reads import read_bounded_filter_page
from tracer.services.read_deadlines import ReadDeadline
from tracer.services.trajectdb.apply_schema import main as apply_schema
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.errors import TrajectDbError
from tracer.services.trajectdb.query_builders import trace_usage
from tracer.services.trajectdb.query_builders import trace_view_helpers as views
from tracer.services.trajectdb.query_builders.evals import ANNOTATION_TABLE
from tracer.services.trajectdb.query_builders.span_list import SpanListQueryBuilder
from tracer.services.trajectdb.query_builders.trace_list import TraceListQueryBuilder
from tracer.services.trajectdb.query_builders.voice_call_list import (
    VoiceCallListQueryBuilder,
)
from tracer.services.trajectdb.span_reader import (
    COLUMNS_AMONG_ATTRIBUTES,
    SpanReadScope,
    TrajectDbSpanReader,
)
from tracer.services.trajectdb.trace_detail_reads import read_trace_detail
from tracer.services.trajectdb.writers.adapter import (
    ROOT_MARK,
    SPAN_FIELDS,
    TAGS_MARK,
    epoch_ns,
    span_row,
    tags_mark,
)

BINARY = (
    os.environ.get("TRAJECTDB_BINARY")
    or os.environ.get("TRAJECTDB_TEST_BINARY")
    or shutil.which("trajectdb")
)
PORT = int(os.environ.get("TRAJECTDB_W6_OBSERVE_PORT", "14496"))
DATA = Path("/tmp/fagi-w6-m2")
SCALE_SPANS = int(os.environ.get("W6_SCALE_SPANS", "100000"))

D = datetime(2026, 12, 1, 10, tzinfo=UTC)
S, M, H = timedelta(seconds=1), timedelta(minutes=1), timedelta(hours=1)
START, END = D - H, D + 12 * H
ORG = "0a000000-0000-4000-8000-000000000001"


def uid(name: str) -> str:
    """A stable UUID for ``name``."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"w6-observe/{name}"))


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
    client = TrajectDbClient(f"http://127.0.0.1:{port}", timeout_seconds=30)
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
        "end_time": at + timedelta(milliseconds=fields.get("latency_ms", 1000)),
        "latency_ms": 1000,
        "status": "OK",
        "created_at": at,
        "updated_at": at,
        "deleted": False,
        "trace_name": "",
        **fields,
    }


def python_row(stored: dict[str, Any]) -> dict[str, Any]:
    return span_row(stored, ingested_at_ns=1)


def older_row(stored: dict[str, Any]) -> dict[str, Any]:
    """What either writer, or the migration, stored before there were marks."""
    row = python_row(stored)
    del row["attrs_string"][ROOT_MARK], row["attrs_string"][TAGS_MARK]
    return row


def collector_row(stored: dict[str, Any]) -> dict[str, Any]:
    """The collector's spelling: its own column names, no ``span_id``, and the
    marks as its converter writes them."""
    row = python_row(stored)
    strings = {
        ROOT_MARK: "0" if stored["parent_span_id"] else "1",
        TAGS_MARK: json.dumps(
            stored["tags"] or [], ensure_ascii=False, separators=(",", ":")
        ),
    }
    kept = {
        name: row[name]
        for name in (
            *("project_id", "trace_id", "id", "parent_span_id", "name", "start_time"),
            *("end_time", "observation_type", "status", "tags", "_version"),
            *("is_deleted", "input", "output", "model"),
        )
    }
    return {
        **kept,
        "latency_ms": row["duration_ms"],
        "prompt_tokens": row["input_tokens"],
        "completion_tokens": row["output_tokens"],
        "cost": row["cost_usd"],
        "attributes": {},
        "attrs_string": strings,
        "attrs_number": {},
        "attrs_bool": {},
    }


WRITERS = {"python": python_row, "older": older_row, "collector": collector_row}


def store_spans(db, rows: list[dict[str, Any]]) -> None:
    """Insert as the collector does: our client refuses the names it uses."""
    query = urlencode({"query": "INSERT INTO spans FORMAT JSONEachRow"})
    body = "\n".join(json.dumps(row) for row in rows).encode()
    with urlopen(Request(f"{db._base_url}/?{query}", data=body)) as answer:
        assert answer.read().split() == [b"OK", str(len(rows)).encode()]


def leaf(column: str, op: str, value: Any = None, *, kind="text", col="NORMAL", **more):
    config = {"col_type": col, "filter_type": kind, "filter_op": op, **more}
    if value is not None:
        config["filter_value"] = value
    return {"column_id": column, "filter_config": config}


def window(start: datetime = START, end: datetime = END):
    return leaf("start_time", "between", [start, end], kind="datetime")


def pages(db, cls: Any, project: str, *filters: Any, size: int = 50, **given: Any):
    """The ids of every page, in the order of the list."""
    made = cls(project, filters=[window(), *filters], page_size=size, **given)
    found: list[str] = []
    place: dict[str, Any] = {}
    while True:
        page = read_bounded_filter_page(
            builder=made,
            analytics=views.TraceViewQueryService(db),
            filters=made.filters,
            key_field="trace_id" if made.GRAIN == "trace" else "id",
            page_number=0,
            page_size=size,
            deadline_ms=15_000,
            **place,
        )
        assert page.complete, page.error_code
        found += [row["id"] for row in page.rows]
        if not page.has_more:
            return found
        last = page.rows[-1]
        token = (
            last["trace_id"]
            if made.GRAIN == "trace"
            else (last["id"], last["trace_id"], project)
        )
        place = {"cursor_start_time": last["start_time"], "cursor_order_token": token}


def one(db, statement: tuple[str, dict[str, Any]]) -> Any:
    ((value, *_),) = db.query(*statement).rows
    return value


def deadline() -> ReadDeadline:
    return ReadDeadline.start(60_000)


TRACES, OBSERVED, SPANS, CALLS = (
    views.TraceViewListBuilder,
    views.ObserveTraceViewListBuilder,
    views.SpanViewListBuilder,
    views.VoiceViewListBuilder,
)

# -- 1. the marks -----------------------------------------------------------------------

# The same texts as in ``marks_test.go`` of the collector.
AWKWARD_TAGS = ["prod", 'a,"b"', "50%_<x>&", "é\\"]
AWKWARD_MARK = '["prod","a,\\"b\\"","50%_<x>&","é\\\\"]'


def test_every_span_says_whether_it_is_a_root_and_which_tags_it_has(db):
    project, trace = uid("marks"), uid("marks-trace")
    parents = {
        "none": None,
        "blank": " ",
        "zeros": "0" * 16,
        "nil": "00000000-0000-0000-0000-000000000000",
        "child": "none",
        "zeros-and-more": "00000000000000a0",
    }
    rows = [
        python_row(span(project, trace, name, parent_span_id=parent))
        for name, parent in parents.items()
    ]
    db.insert_rows("spans", rows)
    # The mark is what the server makes of the parent, not what we think it does.
    found = db.query(
        f"SELECT span_id, attributes['{ROOT_MARK}'], parent_span_id IS NULL "
        "FROM spans WHERE project_id = {p:String}",
        {"p": project},
    ).rows
    assert {name: mark == "1" for name, mark, _ in found} == {
        name: bool(root) for name, _, root in found
    }
    assert {name for name, mark, _ in found if mark == "1"} == {
        *("none", "blank", "zeros", "nil")
    }
    assert tags_mark(AWKWARD_TAGS) == AWKWARD_MARK


def test_a_sender_cannot_set_a_mark_and_no_reader_shows_one(db):
    project, trace = uid("forged"), uid("forged-trace")
    forged = {ROOT_MARK: "1", TAGS_MARK: '["vip"]', "city": "pune"}
    db.insert_rows(
        "spans",
        [
            python_row(span(project, trace, "root", tags=["prod"])),
            python_row(
                span(
                    project,
                    trace,
                    "child",
                    D + S,
                    parent_span_id="root",
                    span_attributes={**forged, "n": 1},
                    metadata=forged,
                    resource_attributes=forged,
                )
            ),
        ],
    )
    assert pages(db, TRACES, project) == ["root"]
    tagged = SpanListQueryBuilder(
        project, filters=[window(), leaf("tags", "contains", ["vip"], kind="array")]
    )
    assert one(db, tagged.build_count_query()) == 0
    assert {ROOT_MARK, TAGS_MARK} <= COLUMNS_AMONG_ATTRIBUTES
    (root,) = TrajectDbSpanReader(db).load(
        SpanReadScope.of(project_id=project),
        [{"project_id": project, "trace_id": trace, "id": "root"}],
        ["attrs_string", "attributes_extra"],
    )
    assert not {ROOT_MARK, TAGS_MARK} & {*root["attrs_string"]}
    assert ROOT_MARK not in str(root["attributes_extra"])


# -- 2. the lists over spans of every writer ------------------------------------------------

# Per writer and trace: (spans as (id, parent, start, fields), what the list shows).
_LLM = {"observation_type": "llm", "prompt_tokens": 10, "completion_tokens": 5}
SHAPES: dict[str, list[tuple[str, str | None, timedelta, dict[str, Any]]]] = {
    "plain": [
        ("root", None, 0 * S, {"latency_ms": 300, "tags": ["prod"]}),
        (
            "child",
            "root",
            S,
            {**_LLM, "cost": 1.0, "total_tokens": 15, "status": "ERROR"},
        ),
    ],
    "failed": [
        ("root", None, M, {"latency_ms": 100, "status": "ERROR"}),
        ("child", "root", M + S, {**_LLM, "cost": 3.0, "total_tokens": 15}),
    ],
    # The later root is not the trace's row.
    "two-roots": [
        ("root", None, 2 * M, {"latency_ms": 200}),
        ("later", None, 3 * M, {"latency_ms": 900, "status": "ERROR"}),
    ],
    # Its first span is a child: the root comes after it.
    "late-root": [
        ("child", "root", 4 * M, {"tags": ["prod"]}),
        ("root", None, 5 * M, {"latency_ms": 500}),
    ],
    "no-root": [("orphan", "gone", 6 * M, {"status": "ERROR"})],
    "call": [
        (
            "root",
            None,
            7 * M,
            {"latency_ms": 700, "observation_type": "conversation"},
        ),
        ("child", "root", 7 * M + S, {"observation_type": "conversation"}),
    ],
    "before": [
        ("root", None, -5 * H, {}),
        ("child", "root", M, {"status": "ERROR"}),
    ],
}
SHOWN = ("call", "late-root", "two-roots", "failed", "plain")  # newest first


@pytest.fixture(scope="module", params=[*WRITERS, "mixed"])
def store(db, request) -> tuple[str, list[str]]:
    """A project with every shape of trace, by one writer or by all three, and
    the writers in the order of their traces, newest first."""
    names = [*WRITERS] if request.param == "mixed" else [request.param]
    project = uid(f"store-{request.param}")
    for number, name in enumerate(names):
        store_spans(
            db,
            [
                WRITERS[name](
                    span(
                        project,
                        uid(f"{request.param}-{name}-{shape}"),
                        f"{name}-{shape}-{own}",
                        D + number * H + start,
                        parent_span_id=parent and f"{name}-{shape}-{parent}",
                        **fields,
                    )
                )
                for shape, members in SHAPES.items()
                for own, parent, start, fields in members
            ],
        )
    return project, names[::-1]


def roots(names: list[str], *shapes: str) -> list[str]:
    return [f"{name}-{shape}-root" for name in names for shape in shapes]


@pytest.mark.parametrize("size", [2, 50])
def test_the_trace_list_shows_the_first_root_of_each_trace(db, store, size):
    project, names = store
    assert pages(db, TRACES, project, size=size) == roots(names, *SHOWN)
    assert pages(db, OBSERVED, project, size=size) == roots(names, *SHOWN)


def test_a_root_filter_does_not_find_a_child(db, store):
    project, names = store
    failed = leaf("status", "equals", "ERROR")
    assert pages(db, TRACES, project, failed) == roots(names, "failed")
    assert pages(db, TRACES, project, leaf("status", "equals", "UNSET")) == []
    # The count takes a trace by any of its roots in the window.
    count = TRACES(project, filters=[window(), failed]).count_query()
    assert one(db, count) == 2 * len(names)


def test_the_counts_the_totals_and_the_orders_are_of_roots(db, store):
    project, names = store
    made = TRACES(project, filters=[window()])
    assert one(db, made.count_query()) == len(SHOWN) * len(names)
    totals = db.query(*made.totals_query()).as_dicts()[0]
    assert totals["total_traces"] == len(SHOWN) * len(names)
    assert totals["total_cost"] == pytest.approx(4.0 * len(names))
    latency = [300, 100, 900, 500, 700]
    assert totals["avg_latency"] == pytest.approx(sum(latency) / 5)

    def order(cls: Any, column: str) -> list[str]:
        builder = cls(project, filters=[window()], page_size=50)
        rows = db.query(
            *builder.sorted_query([{"column_id": column, "direction": "desc"}])
        ).as_dicts()
        return [row["span_id"] for row in rows]

    by_latency = order(TRACES, "latency")
    assert [name.split("-", 1)[1] for name in by_latency[:: len(names)]] == [
        *("call-root", "late-root-root", "plain-root", "two-roots-root", "failed-root")
    ]
    by_cost = order(OBSERVED, "cost")
    assert set(by_cost[: len(names)]) == set(roots(names, "failed"))
    assert set(by_cost[len(names) : 2 * len(names)]) == set(roots(names, "plain"))
    assert len(by_cost) == len(SHOWN) * len(names)


def test_the_call_list_shows_roots(db, store):
    project, names = store
    assert pages(db, CALLS, project) == roots(names, "call")
    short = leaf("duration", "less_than", 1, kind="number", col="SYSTEM_METRIC")
    assert pages(db, CALLS, project, short) == roots(names, "call")
    service = views.TraceViewQueryService(db)
    assert service.has_root_span(project, conversation=True)
    assert service.has_root_span(project, conversation=False)
    assert not service.has_root_span(uid("nobody"), conversation=False)


@pytest.mark.parametrize("cut", [False, True])
def test_an_eval_task_takes_the_rows_of_its_list(db, store, cut):
    project, names = store
    service = views.TraceViewQueryService(db)

    def rows(kind: str, *filters: Any) -> EligibleRows:
        return EligibleRows(
            project_id=project,
            row_type=kind,
            filters=[window(), *filters],
            eval_filter_metadata={},
            service=service,
        )

    every = rows("traces")
    held = db.query(
        "SELECT trace_id FROM spans WHERE project_id = {p:String} "
        "AND span_id IN {ids:Array(String)}",
        {"p": project, "ids": roots(names, *SHOWN)},
    ).rows
    traces = {trace for (trace,) in held}
    assert every.count(deadline=deadline()) == len(SHOWN) * len(names)
    ids = [one for batch in every.id_batches(deadline=deadline()) for one in batch]
    assert set(ids) == traces
    newest = every.newest_first(deadline=deadline(), page_rows=2 if cut else 100)
    assert [row.span_id for batch in newest for row in batch] == roots(names, *SHOWN)
    # Of a trace with two roots only the first is its row.
    failed = rows("traces", leaf("status", "equals", "ERROR"))
    assert failed.count(deadline=deadline()) == len(names)
    assert rows("voiceCalls").count(deadline=deadline()) == len(names)


def test_the_shared_builders_read_every_writers_rows(db, store):
    project, names = store
    expected = [
        f"{name}-{one}"
        for name in names
        for one in ("call-root", "late-root-root", "two-roots-later", "two-roots-root")
        + ("failed-root", "plain-root")
    ]
    made = TraceListQueryBuilder(project, filters=[window()], page_size=4)
    assert one(db, made.build_count_query()) == len(expected)
    got = []
    for number in range(len(expected) // 4 + 1):
        made = TraceListQueryBuilder(
            project, filters=[window()], page_size=4, page_number=number
        )
        got += [row["id"] for row in db.query(*made.build()).as_dicts()]
    assert got == expected
    by_latency = TraceListQueryBuilder(
        project,
        filters=[window()],
        page_size=len(names),
        sort_params=[{"column_id": "latency", "direction": "desc"}],
    )
    slowest = [row["id"] for row in db.query(*by_latency.build()).as_dicts()]
    assert {*slowest} == {f"{name}-two-roots-later" for name in names}
    calls = VoiceCallListQueryBuilder(project, filters=[window()])
    assert one(db, calls.build_count_query()) == len(names)


def test_a_span_is_found_by_its_type_whoever_wrote_it(db, store):
    project, names = store
    calls = leaf("observation_type", "equals", "llm")
    made = SpanListQueryBuilder(project, filters=[window(), calls])
    assert one(db, made.build_count_query()) == 2 * len(names)
    assert len(pages(db, SPANS, project, calls)) == 2 * len(names)
    untyped = db.query(
        "SELECT count() FROM spans WHERE project_id = {p:String} "
        "AND attributes['observation_type'] IS NULL",
        {"p": project},
    ).rows
    assert untyped == [(0,)]


# -- 3. rows of one instant --------------------------------------------------------------


@pytest.mark.parametrize("cls", [TRACES, SPANS])
@pytest.mark.parametrize("size", [3, 7])
def test_pages_of_spans_that_start_together_leave_none_out(db, cls, size):
    project = uid(f"ties-{size}-{cls.GRAIN}")
    writers = [*WRITERS.values()]
    store_spans(
        db,
        [
            writers[n % 3](
                span(project, uid(f"tie-{n}"), f"tie-{n:02}", D + (n // 40) * S)
            )
            for n in range(60)
        ],
    )
    got = pages(db, cls, project, size=size)
    assert sorted(got) == [f"tie-{n:02}" for n in range(60)]
    assert {*got[:20]} == {f"tie-{n:02}" for n in range(40, 60)}


# -- 4. tags ---------------------------------------------------------------------------

TAG_LISTS: dict[str, list[str]] = {
    "none": [],
    "prod": ["prod"],
    "second": ["dev", "prod"],
    "upper": ["PROD"],
    "longer": ["production", "non-prod"],
    "quoted": ['x"prod'],
    "comma": ['x,"prod', "a,b"],
    "percent": ["50%"],
    "like": ["50x", "a_b", "acb"],
    "slash": ["a\\", 'a\\"b'],
    "accent": ["é", "日本"],
    "separator": ["a\u2028b"],
    "html": ["<b>&"],
}


def _escaped(tag: str) -> str:
    """As the collector's JSON encoder spells it."""
    text = json.dumps(tag, ensure_ascii=False)
    return text.replace("\u2028", "\\u2028")


@pytest.fixture(scope="module", params=[*WRITERS])
def tagged(db, request) -> str:
    """Spans with these tags; ``shared`` is one id in two traces."""
    project, write = uid(f"tags-{request.param}"), WRITERS[request.param]
    rows = [
        write(span(project, uid(f"t-{name}"), name, tags=tags))
        for name, tags in TAG_LISTS.items()
    ]
    if request.param == "collector":
        for row, tags in zip(rows, TAG_LISTS.values(), strict=True):
            row["attrs_string"][TAGS_MARK] = f"[{','.join(map(_escaped, tags))}]"
    rows += [
        write(span(project, uid("t-one"), "shared", D + M, tags=["only-one"])),
        write(span(project, uid("t-two"), "shared", D + M, tags=["other"])),
    ]
    store_spans(db, rows)
    return project


@pytest.mark.parametrize(
    ("asked", "wanted"),
    [
        (["prod"], ["prod", "second"]),
        (["PROD"], ["upper"]),
        (["dev", "50%"], ["percent", "second"]),
        (["50x"], ["like"]),
        (["a_b"], ["like"]),
        (["acb"], ["like"]),
        (['x"prod'], ["quoted"]),
        (['x,"prod'], ["comma"]),
        (["a"], []),
        (["b"], []),
        (["a\\"], ["slash"]),
        (['a\\"b'], ["slash"]),
        (["é"], ["accent"]),
        (["日本"], ["accent"]),
        (["a\u2028b"], ["separator"]),
        (["<b>&"], ["html"]),
        (["only-one"], ["shared"]),
        (["nowhere"], []),
    ],
)
def test_a_span_tag_filter_matches_the_whole_tag(db, tagged, asked, wanted):
    def found(op: str) -> list[str]:
        made = SpanListQueryBuilder(
            tagged,
            filters=[window(), leaf("tags", op, asked, kind="array")],
            page_size=100,
        )
        ids = sorted(row["id"] for row in db.query(*made.build()).as_dicts())
        assert one(db, made.build_count_query()) == len(ids)
        return ids

    assert found("contains") == wanted
    every = [*TAG_LISTS, "shared", "shared"]
    for name in wanted:
        every.remove(name)
    assert found("not_contains") == sorted(every)


def test_a_trace_tag_filter_matches_ingested_and_saved_tags(db):
    project = uid("trace-tags")
    shown = {**TAG_LISTS, "edited": ["was-prod"], "cleared": ["prod"]}
    db.insert_rows(
        "spans", [python_row(span(project, uid(f"tt-{n}"), n)) for n in shown]
    )
    db.insert_rows(
        "curated_traces",
        [
            # As Go and as Python spell the list.
            {
                "project_id": project,
                "trace_id": uid(f"tt-{name}"),
                "tags": json.dumps(tags, ensure_ascii=n % 2 == 0),
                "version": 1,
            }
            for n, (name, tags) in enumerate(shown.items())
        ],
    )
    db.insert_rows(
        "saved_tags",
        [
            {
                "project_id": project,
                "entity_type": "trace",
                "entity_id": uid(f"tt-{name}"),
                "tags": json.dumps(tags),
                "version": 2,
                "is_deleted": 0,
            }
            for name, tags in {
                "edited": [{"name": "prod", "color": "dev"}],
                "cleared": [],
            }.items()
        ],
    )

    def found(op: str, *tags: str) -> list[str]:
        return sorted(
            pages(db, TRACES, project, leaf("tags", op, [*tags], kind="array"))
        )

    assert found("contains", "prod") == ["edited", "prod", "second"]
    assert found("contains", "dev") == ["second"]
    assert found("contains", "was-prod") == []
    for asked, wanted in {
        **{'x"prod': "quoted", "50%": "percent", "a_b": "like", "é": "accent"},
        **{"a\\": "slash", "<b>&": "html", "a\u2028b": "separator"},
    }.items():
        assert found("contains", asked) == [wanted]
    assert found("not_contains", "prod") == sorted(
        {*shown} - {"edited", "prod", "second"}
    )


# -- 5. polish -----------------------------------------------------------------------------

LINKED = {
    "column": {"metadata": {"call_execution_id": "call-1"}},
    "object": {"span_attributes": {"metadata": {"call_execution_id": "call-1"}}},
    "text": {"span_attributes": {"metadata": '{"call_execution_id": "call-1"}'}},
    "flat": {"span_attributes": {"fi.simulator.call_execution_id": "call-1"}},
    "nested": {
        "span_attributes": {"fi": {"simulator": {"call_execution_id": "call-1"}}}
    },
    "other": {"metadata": {"call_execution_id": "call-2"}},
    "unlinked": {},
    "provider": {
        "provider": "retell",
        "metadata": {"call_execution_id": "call-1"},
        "span_attributes": {"raw_log": {"call_id": "retell-1"}},
    },
}


def test_a_call_is_found_by_its_simulation_with_or_without_a_provider_payload(db):
    project = uid("linked")
    rows = [
        python_row(
            span(
                project,
                uid(f"l-{name}"),
                name,
                observation_type="conversation",
                **given,
            )
        )
        for name, given in LINKED.items()
    ]
    # The collector leaves the sender's metadata where it was sent.
    for name, column, value in (
        ("sent-text", "attrs_string", '{"call_execution_id":"call-1"}'),
        ("sent-object", "attributes_extra", {"call_execution_id": "call-1"}),
    ):
        row = collector_row(
            span(project, uid(f"l-{name}"), name, observation_type="conversation")
        )
        row[column] = {**row.get(column, {}), "metadata": value}
        rows.append(row)
    store_spans(db, rows)

    def found(column: str, op: str, value: Any = None) -> set[str]:
        return {
            *pages(db, CALLS, project, leaf(column, op, value, col="SYSTEM_METRIC"))
        }

    alone = {*LINKED, "sent-text", "sent-object"} - {"other", "unlinked", "provider"}
    assert found("call_execution_id", "equals", "call-1") == alone | {"provider"}
    assert found("call_execution_id", "is_null") == {"unlinked"}
    # A provider's call goes by the provider's own id.
    assert found("call_id", "equals", "call-1") == alone
    assert found("call_id", "equals", "retell-1") == {"provider"}
    assert found("call_id", "in", ["call-2", "retell-1"]) == {"other", "provider"}


HOME, SIBLING, FOREIGN = uid("home"), uid("sibling"), uid("foreign")
OTHER_ORG = uid("other-org")
# score -> (its project, its organization, projects that hold the span, shown).
SCORES = {
    "stamped": (HOME, ORG, (HOME,), True),
    "older": (None, ORG, (HOME,), True),
    "ambiguous": (None, ORG, (HOME, SIBLING), False),
    "foreign": (None, OTHER_ORG, (HOME, FOREIGN), False),
    "elsewhere": (SIBLING, ORG, (HOME, SIBLING), False),
}


@pytest.mark.parametrize("names_trace", [True, False])
def test_the_trace_page_and_an_eval_task_find_the_scores_of_the_list(db, names_trace):
    label = uid(f"label-{names_trace}")
    rows, scores = [], []
    for name, (stamp, organization, holders, _) in SCORES.items():
        trace, span_id = uid(f"s-{name}-{names_trace}"), f"{name}-{names_trace}"
        rows += [python_row(span(project, trace, span_id)) for project in holders]
        if stamp and not names_trace:
            continue  # A score with a project always names its trace here.
        scores.append(
            {
                "id": uid(f"score-{name}-{names_trace}"),
                "_peerdb_version": 1,
                "created_at": "2026-12-01 12:00:00+00",
                "deleted": False,
                "label_id": label,
                "trace_id": trace if names_trace else None,
                "observation_span_id": span_id,
                "annotator_id": uid("mia"),
                "value": '{"rating": 4}',
                "tracer_project_id": stamp,
                "organization_id": organization,
                "score_source": "human",
                "source_type": "observation_span",
            }
        )
    db.insert_rows("spans", rows)
    db.insert_rows(ANNOTATION_TABLE, scores)
    scope = views.UnstampedScores(ORG, (HOME, SIBLING))
    service = views.TraceViewQueryService(db)
    wanted = {
        name
        for name, (stamp, *_, shown) in SCORES.items()
        if shown and (names_trace or not stamp)
    }

    def on_the_page(resolver: Any) -> set[str]:
        return {
            name
            for name in SCORES
            if read_trace_detail(
                analytics=service,
                project_ids=[HOME],
                trace_id=uid(f"s-{name}-{names_trace}"),
                unstamped_scores_resolver=resolver,
            ).annotations
        }

    assert on_the_page(lambda project: scope if project == HOME else None) == wanted
    # Without a proven organization a score that names no project stays hidden.
    assert on_the_page(None) == on_the_page(lambda _: None) == wanted - {"older"}

    rated = leaf(label, "equals", 4, kind="number", col="ANNOTATION")
    for kind in ("traces", "spans"):
        eligible = EligibleRows(
            project_id=HOME,
            row_type=kind,
            filters=[window(), rated],
            eval_filter_metadata={},
            service=service,
            unstamped_scores=scope,
        )
        found = {
            row.span_id
            for batch in eligible.newest_first(deadline=deadline())
            for row in batch
        }
        assert found == {f"{name}-{names_trace}" for name in wanted}
    cls = TRACES
    assert {*pages(db, cls, HOME, rated, unstamped_scores=scope)} == {
        f"{name}-{names_trace}" for name in wanted
    }


def test_an_eval_task_looks_the_organization_up_only_for_scores(db, monkeypatch):
    from tracer.selectors.eval_tasks import eligible_rows

    asked: list[Any] = []
    monkeypatch.setattr(eligible_rows, "unstamped_score_scope", asked.append)
    service = views.TraceViewQueryService(db)

    def ask(*filters: Any) -> None:
        EligibleRows(
            project_id=HOME,
            row_type="traces",
            filters=[window(), *filters],
            service=service,
        )

    ask(leaf("status", "equals", "OK"))
    ask(leaf("annotator", "equals", "x", col="SPAN_ATTRIBUTE"))
    assert asked == []
    ask(leaf(uid("label"), "is_not_null", col="ANNOTATION"))
    ask(leaf("annotator", "equals", [uid("mia")]))
    assert asked == [[HOME], [HOME]]


@pytest.mark.parametrize(
    "shape",
    [
        lambda named: {"attrs_string": named},
        lambda named: {"span_attributes": named},
        lambda named: {"attrs_string": {}, "span_attributes": named},
        lambda named: {"attrs_string": named, "span_attributes": '{"x": [1]}'},
        lambda named: {"attrs_string": None, "span_attributes": json.dumps(named)},
        lambda named: {"attrs_string": named, "span_attributes": "not json"},
    ],
)
def test_the_usage_of_a_span_is_read_in_every_shape(shape):
    named = {
        "gen_ai.operation.name": "invoke_agent",
        "fi.usage.contribution": "none",
        "fi.usage.scope": "turn",
    }
    row = usage_row({"id": "a", "observation_type": "agent", **shape(named)})
    assert (row["operation"], row["contribution"], row["usage_scope"]) == (
        *("invoke_agent", "none", "turn"),
    )
    assert usage_row({"id": "a"})["operation"] == ""


# -- 6. many spans -------------------------------------------------------------------------

_BIG = uid("big")
_WORDS = "alpha beta gamma delta refund order agent weather policy search value".split()


def _big_trace(number: int, rnd: random.Random) -> list[dict[str, Any]]:
    """Ten spans of about 3 KB. No root is ``UNSET``, a third of the others is."""
    at = START + (END - START) * rnd.random()
    trace = str(uuid.UUID(int=rnd.getrandbits(128), version=4))
    ids = [f"{rnd.getrandbits(64):016x}" for _ in range(10)]
    kinds = ["agent", "llm", "tool", "llm", "chain"] * 2
    return [
        span(
            _BIG,
            trace,
            ids[n],
            at + n * timedelta(milliseconds=20),
            parent_span_id=ids[0] if n else None,
            observation_type=kind,
            latency_ms=rnd.randrange(5, 5000),
            status=rnd.choice(["UNSET", "OK", "ERROR"] if n else ["OK", "ERROR"]),
            tags=["prod"] if number % 100 == 0 and not n else [],
            input=" ".join(rnd.choices(_WORDS, k=170)),
            output=" ".join(rnd.choices(_WORDS, k=170)),
            **(
                {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                    "total_tokens": 120,
                    "cost": rnd.random(),
                }
                if kind == "llm"
                else {}
            ),
        )
        for n, kind in enumerate(kinds)
    ]


@pytest.fixture(scope="module")
def big(db) -> int:
    rnd, traces = random.Random(6), SCALE_SPANS // 10
    with ThreadPoolExecutor(4) as pool:
        jobs = []
        for start in range(0, traces, 100):
            made = [_big_trace(n, rnd) for n in range(start, min(start + 100, traces))]
            rows = [python_row(one) for members in made for one in members]
            jobs.append(pool.submit(db.insert_rows, "spans", rows))
            while len(jobs) > 8:
                jobs.pop(0).result()
        for job in jobs:
            job.result()
    return traces


def _timed(read: Any, *, runs: int = 3) -> tuple[float, Any]:
    """The best time of some runs in ms, and the answer."""
    best, answer = float("inf"), None
    for _ in range(runs):
        started = time.perf_counter()
        answer = read()
        best = min(best, (time.perf_counter() - started) * 1000)
    return best, answer


def test_the_lists_do_not_read_every_span_whole(db, big):
    """Each list gives the answer of the statement it replaces, much faster. The
    bound is far from what is measured (over 50 times): it fails when a list
    falls back to whole spans, not when the machine is busy."""
    where = (
        "project_id = {p:String} AND is_deleted = 0 "
        "AND start_ns >= {low:Int64} AND start_ns < {high:Int64}"
    )
    bound = {"p": _BIG, "low": epoch_ns(START), "high": epoch_ns(END)}
    root = f"FROM spans WHERE {where} AND parent_span_id IS NULL"
    service = views.TraceViewQueryService(db)
    unset = leaf("status", "equals", "UNSET")
    prod = leaf("tags", "contains", ["prod"], kind="array")

    def made(cls: Any, *filters: Any, size: int = 50) -> Any:
        return cls(_BIG, filters=[window(), *filters], page_size=size)

    def ids(builder: Any, column: str) -> list[str]:
        order = [{"column_id": column, "direction": "desc"}]
        return [r["span_id"] for r in db.query(*builder.sorted_query(order)).as_dicts()]

    def old(sql: str) -> Any:
        return lambda: [row[0] for row in db.query(sql, bound).rows]

    cases: dict[str, tuple[Any, Any]] = {
        "trace count": (
            old(f"SELECT count() {root}"),
            lambda: [one(db, made(TRACES).count_query())],
        ),
        "status no root has": (
            old(
                f"SELECT span_id {root} AND status = 'UNSET' ORDER BY start_ns DESC LIMIT 51"
            ),
            lambda: pages(db, TRACES, _BIG, unset),
        ),
        "totals": (
            old(f"SELECT count() {root}"),
            lambda: [one(db, made(TRACES).totals_query())],
        ),
        "eval task rows": (
            old(f"SELECT count() {root}"),
            lambda: [
                EligibleRows(
                    project_id=_BIG,
                    row_type="traces",
                    filters=[window()],
                    service=service,
                ).count(deadline=deadline())
            ],
        ),
        "span tag": (
            old(
                f"SELECT count() FROM spans WHERE {where} "
                "AND arrayExists(tag -> tag = 'prod', ifNull(tags, []))"
            ),
            lambda: [one(db, made(SpanListQueryBuilder, prod).build_count_query())],
        ),
        "span type": (
            old(
                f"SELECT count() FROM spans WHERE {where} AND observation_type = 'agent'"
            ),
            lambda: [
                one(
                    db,
                    made(
                        SpanListQueryBuilder,
                        leaf("observation_type", "equals", "agent"),
                    ).build_count_query(),
                )
            ],
        ),
    }
    slow = []
    print(f"\n{big * 10:,} spans{'before':>20}{'after':>12}")
    for name, (before, after) in cases.items():
        old_ms, expected = _timed(before, runs=1)
        new_ms, found = _timed(after)
        print(f"{name:20}{old_ms:>9.0f} ms{new_ms:>9.1f} ms{old_ms / new_ms:>7.0f}x")
        assert found == expected, name
        if new_ms * 4 > old_ms:
            slow.append(f"{name}: {old_ms:.0f} ms before, {new_ms:.0f} ms after")
    # The server stops early in this one, so its time says nothing.
    latency = f"SELECT span_id {root} ORDER BY duration_ms DESC, start_ns DESC LIMIT 50"
    for column, cls in (("latency", TRACES), ("cost", OBSERVED)):
        took, found = _timed(lambda c=column, k=cls: ids(made(k), c))
        print(f"{'order by ' + column:20}{'':>12}{took:>9.1f} ms")
        assert len(found) == 50
        if column == "latency":
            assert found == old(latency)()
    assert not slow, slow
    # The first page of the plain list, which was always fast, still is.
    first = [
        row[0]
        for row in db.query(
            f"SELECT span_id {root} ORDER BY start_ns DESC LIMIT 50", bound
        ).rows
    ]
    assert pages_first(db, _BIG) == first


def pages_first(db, project: str) -> list[str]:
    made = TRACES(project, filters=[window()], page_size=50)
    page = read_bounded_filter_page(
        builder=made,
        analytics=views.TraceViewQueryService(db),
        filters=made.filters,
        key_field="trace_id",
        page_number=0,
        page_size=50,
        deadline_ms=15_000,
    )
    assert page.complete and page.has_more
    return [row["id"] for row in page.rows]


# -- 7. an agent inside an agent -------------------------------------------------------------

_USED = ("prompt_tokens", "completion_tokens", "total_tokens", "cost")


def _agents_trace(project: str, number: int, rnd: random.Random, every: int):
    """A trace of ``_big_trace`` whose root agent says again what its four calls
    used, and what a person would count of it. In one trace of ``every`` two of the
    calls are made by an agent inside the root, so the sums settle nothing."""
    spans = [{**one, "project_id": project} for one in _big_trace(number, rnd)]
    calls = [one for one in spans if one["observation_type"] == "llm"]
    counted, unpriced = [*calls], False
    nested = number % every == 0
    if nested and number // every % 5 == 1:
        # A call that nobody knows the price of.
        calls[3].update(
            cost=0, model="in-house", span_attributes={"fi.cost.kind": "unknown"}
        )
        unpriced = True

    def wrap(agent: dict[str, Any], below: list[dict[str, Any]]) -> None:
        agent["span_attributes"] = {"gen_ai.operation.name": "invoke_agent"}
        agent.update({name: sum(one[name] for one in below) for name in _USED})

    wrap(spans[0], calls)
    if nested:
        inner = spans[5]
        # One of its calls is below a tool of its own.
        spans[7]["parent_span_id"] = inner["id"]
        calls[2]["parent_span_id"] = inner["id"]
        calls[3]["parent_span_id"] = spans[7]["id"]
        wrap(inner, calls[2:])
        if number // every % 5 == 2:
            # It used something itself, so it repeats nothing.
            inner["prompt_tokens"] += 7
            inner["total_tokens"] += 7
            counted.append(inner)
    used = {name: sum(one[name] for one in counted) for name in _USED}
    return spans, {**used, "unpriced": unpriced, "root": spans[0]["id"]}


def _store_agents(db, project: str, traces: int, every: int) -> dict[str, dict]:
    """The usage of each stored trace, as it was counted here."""
    rnd, expected, jobs = random.Random(project), {}, []
    with ThreadPoolExecutor(4) as pool:
        for start in range(0, traces, 100):
            rows = []
            for number in range(start, min(start + 100, traces)):
                spans, used = _agents_trace(project, number, rnd, every)
                expected[spans[0]["trace_id"]] = used
                rows += map(python_row, spans)
            jobs.append(pool.submit(db.insert_rows, "spans", rows))
            while len(jobs) > 8:
                jobs.pop(0).result()
        for job in jobs:
            job.result()
    return expected


@pytest.mark.parametrize(
    ("traces", "every"),
    [
        # 60,000 spans. Took over 30 s: every span between the first and the last
        # of the 150 traces to prove was read whole.
        pytest.param(6000, 40, id="one trace in 40"),
        # So many that their time is read, and not each span by its id.
        pytest.param(700, 1, id="every trace"),
    ],
)
def test_the_cost_order_is_quick_and_exact_with_an_agent_in_an_agent(db, traces, every):
    project = uid(f"agents-{traces}-{every}")
    expected = _store_agents(db, project, traces, every)
    assert (every < trace_usage._BY_ID_SHARE) is (every == 1)

    # Every trace, not only a page of them.
    scope = "project_id = {p:String} AND is_deleted = 0"
    columns = ["cost_usd", "total_tokens", "input_tokens", "output_tokens"]
    sql = f"SELECT * FROM {trace_usage.trace_totals_sql(columns, scope)} AS u"
    totals_ms, rows = _timed(lambda: db.query(sql, {"p": project}).as_dicts())
    assert {row["u_trace_id"] for row in rows} == {*expected}
    assert len(rows) == traces
    for row in rows:
        used = expected[row["u_trace_id"]]
        assert bool(row["unpriced"]) is used["unpriced"]
        assert (row["u_input_tokens"], row["u_output_tokens"], row["u_total_tokens"]) == (
            *(used["prompt_tokens"], used["completion_tokens"], used["total_tokens"]),
        )
        assert row["u_cost_usd"] == pytest.approx(used["cost"], rel=1e-9)

    # The page as the view reads it: the order, its rows and the count.
    priced = [one for one in expected.values() if not one["unpriced"]]
    for direction in ("desc", "asc"):
        ranked = sorted(
            priced, key=lambda one: one["cost"], reverse=direction == "desc"
        )
        made = OBSERVED(project, filters=[window()], page_size=50)
        order = [{"column_id": "cost", "direction": direction}]
        took, (page, total) = _timed(
            lambda made=made, order=order: views.read_sorted_page(
                views.TraceViewQueryService(db), made, order, timeout_ms=lambda: 30_000
            )
        )
        print(
            f"\n{traces * 10:,} spans, 1 trace in {every} nested, by cost {direction}: "
            f"{took:.0f} ms, all totals {totals_ms:.0f} ms",
            end="",
        )
        assert total == traces
        assert [row["id"] for row in page.data] == [one["root"] for one in ranked[:50]]
        assert took < 3000 and totals_ms < 3000
