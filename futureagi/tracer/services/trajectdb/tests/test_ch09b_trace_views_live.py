"""The reads of the trace, span and voice-call views on a real TrajectDB.

A 200 proves little here: TrajectDB answers an unknown column with NULL and an
insert drops an unknown field. So every read runs over rows with known contents,
stored through the application's own converters, and its result is compared with
one worked out by hand. A second project holds copies of the same trace and span
ids, and the last write of some spans is a deletion.

    pytest --noconftest tracer/services/trajectdb/tests/test_ch09b_trace_views_live.py

The server is started here on 127.0.0.1:14461 (``TRAJECTDB_CH09B_PORT``), or on a
free port when that one is taken, and is killed with its data at the end. A
server that does not start fails the run. No test reads PostgreSQL.
"""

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
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")

import django

django.setup()

from tracer.selectors.trace_filter_reads import (
    PAGE_DEPTH_EXCEEDED_CODE,
    read_bounded_filter_neighbors,
    read_bounded_filter_page,
)
from tracer.services.trajectdb.apply_schema import main as apply_schema
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.errors import (
    TrajectDbError,
    TrajectDbQueryError,
    TrajectDbTimeoutError,
)
from tracer.services.trajectdb.query_builders import trace_view_helpers as views
from tracer.services.trajectdb.query_builders.evals import ANNOTATION_TABLE, EVAL_TABLE
from tracer.services.trajectdb.writers.adapter import SPAN_FIELDS, epoch_ns, span_row

BINARY = (
    os.environ.get("TRAJECTDB_BINARY")
    or os.environ.get("TRAJECTDB_TEST_BINARY")
    or shutil.which("trajectdb")
    or ""
)
PORT = int(os.environ.get("TRAJECTDB_CH09B_PORT", "14461"))
DATA = Path("/tmp/fagi-tdb-ch09b-test")

D = datetime(2026, 12, 1, 10, tzinfo=UTC)
S, M, H = timedelta(seconds=1), timedelta(minutes=1), timedelta(hours=1)
START, END = D - H, D + 12 * H


def uid(name: str) -> str:
    """A stable UUID for ``name``."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"ws-ch09b/{name}"))


ORG = uid("org")
A, B, EMPTY = uid("project-a"), uid("project-b"), uid("project-empty")
# A prototype project with two runs, whose agent loads a skill.
RUNS, RUN, OTHER_RUN = uid("project-runs"), uid("run-one"), uid("run-two")
RUN_FAST, RUN_SLOW, RUN_OTHER = uid("run-fast"), uid("run-slow"), uid("run-other")
CHECKOUT, REFUND, BARE, TWO_ROOTS, GONE, MARKED = (
    uid(f"trace-{name}")
    for name in ("checkout", "refund", "bare", "two-roots", "gone", "marked")
)
VAPI, RETELL, PLAIN_CALL = uid("call-vapi"), uid("call-retell"), uid("call-plain")
SESSION = uid("session")
ANN, OLD_ANN, BOB = uid("user-ann"), uid("user-ann-old"), uid("user-bob")
PASS, SCORE, CHOICE, OTHER_CONFIG = (
    uid(f"config-{name}") for name in ("pass", "score", "choice", "other")
)
STARS, THUMBS, MOOD, NOTE = (
    uid(f"label-{name}") for name in ("stars", "thumbs", "mood", "note")
)
MIA, NOA = uid("annotator-mia"), uid("annotator-noa")
PHONE = "+15550001"
# Ends a quoted name on a server that reads ``\\'`` as a quote.
HOSTILE = "a\\'] OR 1=1 OR attributes['b"


# -- the server ------------------------------------------------------------------


def _taken(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(0.5)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@contextlib.contextmanager
def _server():
    """A TrajectDB of our own; only the process started here is killed."""
    if not BINARY:
        pytest.skip("no trajectdb binary: set TRAJECTDB_TEST_BINARY")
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
            + ["--allow-insecure-bind", "--max-query-memory-mb", "512"],
            stdout=output,
            stderr=subprocess.STDOUT,
            env=env,
        )
    client = TrajectDbClient(f"http://127.0.0.1:{port}", timeout_seconds=20)
    try:
        for _ in range(200):
            if process.poll() is not None:
                pytest.fail(f"TrajectDB stopped: {log.read_text()[-2000:]}")
            try:
                client.select_one()
                break
            except TrajectDbError:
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


# -- the rows ----------------------------------------------------------------------


def span(trace: str, span_id: str, at: datetime, **fields: Any) -> dict[str, Any]:
    latency = fields.pop("latency_ms", 1000)
    return {
        **dict.fromkeys(SPAN_FIELDS),
        "project_id": A,
        "org_id": ORG,
        "trace_id": trace,
        "id": span_id,
        "name": span_id,
        "observation_type": "chain",
        "start_time": at,
        "end_time": at + timedelta(milliseconds=latency),
        "latency_ms": latency,
        "status": "OK",
        "created_at": at,
        "updated_at": at,
        "deleted": False,
        "trace_name": "",
        **fields,
    }


VAPI_LOG = {
    "id": "vapi-1",
    "type": "inboundPhoneCall",
    "status": "ended",
    "endedReason": "customer-hung-up",
    "cost": 0.5,
    "customer": {"number": PHONE},
}
RETELL_LOG = {
    "call_id": "retell-1",
    "direction": "outbound",
    "call_status": "error",
    "call_cost": {"combined_cost": 12.5},
    "from_number": "+15559999",
}
def run_span(trace: str, span_id: str, at: datetime, **fields: Any) -> dict[str, Any]:
    return span(
        trace, span_id, at, **{"project_id": RUNS, "project_version_id": RUN, **fields}
    )


SPANS = (
    run_span(RUN_FAST, "f-root", D, name="zeta", latency_ms=100, cost=1.0),
    run_span(RUN_FAST, "f-llm", D + S, parent_span_id="f-root", cost=2.0, prompt_tokens=8),
    run_span(RUN_SLOW, "s-root", D + H, name="alpha", latency_ms=900, status="ERROR"),
    # The same trace has a second root, which takes no place of its own.
    run_span(RUN_SLOW, "s-again", D + H + M, name="again", latency_ms=5),
    run_span(
        RUN_SLOW,
        "s-load",
        D + H + S,
        name="skill.load",
        parent_span_id="s-root",
        span_attributes={"fi.skill.id": uid("skill"), "fi.skill.version_id": uid("v1")},
    ),
    run_span(RUN_OTHER, "o-root", D, project_version_id=OTHER_RUN, cost=50.0),
    # A chat: an agent, two model calls and a tool.
    span(
        CHECKOUT,
        "c-root",
        D,
        name="agent",
        trace_name="checkout",
        observation_type="agent",
        latency_ms=5000,
        trace_session_id=SESSION,
        end_user_id=ANN,
        input='"Where is my ORDER?"',
        output="On its way",
        metadata={"plan": "pro"},
        resource_attributes={"service.name": "shop"},
        span_attributes={
            "city": "Pune",
            "score": 4,
            "count_text": "4",
            "paid": True,
            "items": ["a", "B", 1, True],
            "address": {"zip": "411001", "floor": 3},
            HOSTILE: "found",
        },
    ),
    span(
        CHECKOUT,
        "c-llm",
        D + S,
        parent_span_id="c-root",
        name="answer",
        observation_type="llm",
        model="gpt-4o",
        provider="openai",
        prompt_tokens=10,
        completion_tokens=5,
        cost=0.25,
        input="hi",
        output="there",
        end_user_id=ANN,
        span_attributes={"city": "Goa", "score": 9.5, "prompt.name": "Greeting"},
    ),
    span(
        CHECKOUT,
        "c-tool",
        D + 2 * S,
        parent_span_id="c-root",
        name="lookup",
        observation_type="tool",
        status="ERROR",
        input="{}",
    ),
    span(CHECKOUT, "c-gone", D + 3 * S, parent_span_id="c-root", cost=99.0),
    # The price of its only call is unknown. A migrated user's old id.
    span(
        REFUND,
        "r-root",
        D + H,
        name="refund",
        observation_type="agent",
        latency_ms=3000,
        input="refund please",
        output="done",
        end_user_id=OLD_ANN,
        span_attributes={"city": "pune", "environment": "staging", "count_text": 4},
    ),
    span(
        REFUND,
        "r-llm",
        D + H + S,
        parent_span_id="r-root",
        observation_type="llm",
        model="mystery",
        prompt_tokens=100,
        completion_tokens=50,
        span_attributes={"fi.cost.kind": "unknown"},
    ),
    # A root without content; its calls have it. Its only tool failed.
    span(BARE, "b-root", D + 2 * H, name="broadcast", latency_ms=1000, end_user_id=BOB),
    span(
        BARE,
        "b-llm1",
        D + 2 * H + S,
        parent_span_id="b-root",
        observation_type="llm",
        model="small",
        provider="anthropic",
        prompt_tokens=1,
        cost=0.5,
        input="first question",
    ),
    span(
        BARE,
        "b-llm2",
        D + 2 * H + 2 * S,
        parent_span_id="b-root",
        observation_type="llm",
        model="large",
        completion_tokens=2,
        cost=1.0,
        output="last answer",
    ),
    span(
        BARE,
        "b-tool",
        D + 2 * H + 3 * S,
        parent_span_id="b-root",
        observation_type="tool",
        status="ERROR",
    ),
    # Its row is the earlier root.
    span(TWO_ROOTS, "t-first", D + 3 * H, name="first", latency_ms=2000),
    span(TWO_ROOTS, "t-second", D + 3 * H + M, name="second", latency_ms=2000),
    # Its last write deletes it.
    span(GONE, "g-root", D + 4 * H, name="gone"),
    # A simulated trace: only a child carries the mark.
    span(MARKED, "m-root", D + 5 * H, name="simulated"),
    span(
        MARKED,
        "m-child",
        D + 5 * H + S,
        parent_span_id="m-root",
        span_attributes={"fi.simulation.origin": "simulation"},
    ),
    # Calls: Vapi (from a simulator's number), Retell, and one without a payload.
    span(
        VAPI,
        "v-root",
        D + 6 * H,
        name="call",
        observation_type="conversation",
        provider="vapi",
        span_attributes={
            "raw_log": json.dumps(VAPI_LOG),
            "call.duration": 61.7,
            "call.talk_ratio": 3,
            "call.total_turns": 8,
        },
    ),
    span(
        RETELL,
        "x-root",
        D + 7 * H,
        name="call",
        observation_type="conversation",
        provider="retell",
        span_attributes={"raw_log": RETELL_LOG, "call.bot_wpm": 150.4},
    ),
    span(
        PLAIN_CALL,
        "p-root",
        D + 8 * H,
        name="call",
        observation_type="conversation",
        latency_ms=90_500,
        span_attributes={"call.status": "busy", "ended_reason": "silence"},
    ),
    # Project B holds the same ids, and is written later.
    span(
        CHECKOUT,
        "c-root",
        D,
        project_id=B,
        name="secret of b",
        observation_type="agent",
        cost=7.0,
        input="secret of b",
        updated_at=D + 24 * H,
        span_attributes={"city": "Pune", "score": 4},
    ),
)

TRACES = (
    (A, CHECKOUT, ["vip", {"name": "Blue", "color": "#00f"}], None),
    (A, REFUND, ["vip"], ["edited"]),
    (A, BARE, ["vip"], []),
    (B, CHECKOUT, ["b-only"], None),
)

EVALS = (
    # (config, trace, span, at, columns): a newer result replaces an older one.
    (PASS, CHECKOUT, "c-llm", 1, {"output_bool": False}),
    (PASS, CHECKOUT, "c-llm", 2, {"output_bool": True}),
    (PASS, CHECKOUT, "c-tool", 1, {"output_float": 0.2}),
    (PASS, REFUND, "r-llm", 1, {"error": True, "status": "errored"}),
    (PASS, BARE, "b-llm1", 1, {"status": "skipped", "skipped_reason": "no input"}),
    (SCORE, CHECKOUT, "c-llm", 1, {"output_float": 0.5}),
    (SCORE, CHECKOUT, "c-root", 1, {"output_float": 1.0}),
    (SCORE, REFUND, "r-llm", 1, {"output_float": 0.25}),
    (CHOICE, CHECKOUT, "c-llm", 1, {"output_str_list": '["Happy", "calm"]'}),
    (CHOICE, REFUND, "r-llm", 1, {"output_str": "Sad"}),
    (OTHER_CONFIG, BARE, "b-llm1", 1, {"output_float": 0.9}),
    (SCORE, BARE, "b-llm2", 1, {"output_float": 0.9, "deleted": True}),
)
SCORES = (
    # (label, trace, span, annotator, value, project)
    (STARS, CHECKOUT, None, MIA, {"rating": 4}, A),
    (STARS, None, "r-llm", NOA, {"value": "2"}, A),
    (THUMBS, None, "c-llm", MIA, {"value": "up"}, A),
    (MOOD, CHECKOUT, None, NOA, {"selected": ["Calm", "Kind"]}, A),
    (NOTE, BARE, None, MIA, {"text": "Very Good"}, A),
    (STARS, CHECKOUT, "c-root", NOA, {"rating": 1}, B),
)


def eval_row(number: int, config: str, trace: str, span_id: str, at: int, given: dict):
    return {
        "id": uid(f"eval-{number}"),
        "_peerdb_version": number + 1,
        "created_at": f"2026-12-01 11:00:0{at}.5+00",
        "updated_at": f"2026-12-01 11:00:0{at}.5+00",
        "deleted": False,
        "error": False,
        "status": "completed",
        "target_type": "span",
        "custom_eval_config_id": config,
        "trace_id": trace,
        "observation_span_id": span_id,
        "output_str_list": "[]",
        **given,
    }


@pytest.fixture(scope="module")
def service():
    with _server() as client:
        client.insert_rows(
            "spans",
            [span_row(s, ingested_at_ns=epoch_ns(s["created_at"] + M)) for s in SPANS],
        )
        for name in ("c-gone", "g-root"):
            gone = span_row(
                next(s for s in SPANS if s["id"] == name), ingested_at_ns=0
            )
            client.insert_rows(
                "spans", [{**gone, "is_deleted": 1, "_version": epoch_ns(D + 20 * H)}]
            )
        client.insert_rows(
            "curated_traces",
            [
                {
                    "project_id": project,
                    "trace_id": trace,
                    "tags": json.dumps(tags),
                    "version": 1,
                    "is_deleted": 0,
                }
                for project, trace, tags, _ in TRACES
            ],
        )
        client.insert_rows(
            "saved_tags",
            [
                {
                    "project_id": project,
                    "entity_type": "trace",
                    "entity_id": trace,
                    "tags": json.dumps(saved),
                    "version": 1,
                    "is_deleted": 0,
                }
                for project, trace, _, saved in TRACES
                if saved is not None
            ],
        )
        client.insert_rows(
            "curated_end_users",
            [
                {
                    "project_id": A,
                    "end_user_id": user,
                    "user_id": name,
                    "user_id_type": kind,
                    "version": 1,
                    "is_deleted": 0,
                }
                # A merged user's row is under an old id; its new spans are not.
                for user, name, kind in (
                    (OLD_ANN, "ann@x.io", "email"),
                    (BOB, "bob", "custom"),
                )
            ],
        )
        client.insert_rows(
            "end_user_id_remap",
            [{"old_id": OLD_ANN, "new_id": ANN, "project_id": A, "version": 1}],
        )
        # The schema does not declare it: the mirror adds it with the first row
        # that has it, and until then it reads as NULL.
        client.command(
            f"ALTER TABLE {EVAL_TABLE} ADD COLUMN IF NOT EXISTS "
            "skipped_reason Nullable(String)"
        )
        client.insert_rows(
            EVAL_TABLE, [eval_row(n, *given) for n, given in enumerate(EVALS)]
        )
        client.insert_rows(
            ANNOTATION_TABLE,
            [
                {
                    "id": uid(f"score-{n}"),
                    "_peerdb_version": n + 1,
                    "created_at": f"2026-12-01 12:00:0{n}+00",
                    "deleted": False,
                    "label_id": label,
                    "trace_id": trace,
                    "observation_span_id": span_id,
                    "annotator_id": annotator,
                    "value": json.dumps(value),
                    "tracer_project_id": project,
                    "score_source": "human",
                    "source_type": "trace",
                }
                for n, (label, trace, span_id, annotator, value, project) in enumerate(
                    SCORES
                )
            ],
        )
        yield views.TraceViewQueryService(client)


@pytest.fixture(autouse=True)
def _simulator_phone(monkeypatch):
    from tracer.services import simulator_phones

    monkeypatch.setattr(simulator_phones, "SIMULATOR_PHONE_NUMBERS", (PHONE,))


# -- helpers ------------------------------------------------------------------------


def window(start: datetime = START, end: datetime = END) -> dict[str, Any]:
    return leaf("start_time", "between", [start, end], kind="datetime")


def leaf(
    column: str, op: str, value: Any = None, *, kind: str = "text", col: str = "NORMAL", **more
) -> dict[str, Any]:
    config = {"col_type": col, "filter_type": kind, "filter_op": op, **more}
    if value is not None:
        config["filter_value"] = value
    return {"column_id": column, "filter_config": config}


def attribute(column: str, op: str, value: Any = None, *, kind: str = "text", **more):
    return leaf(column, op, value, kind=kind, col="SPAN_ATTRIBUTE", **more)


def metric(column: str, op: str, value: Any = None, *, kind: str = "text"):
    return leaf(column, op, value, kind=kind, col="SYSTEM_METRIC")


def builder(cls: Any, *filters: dict[str, Any], project: str = A, **given: Any) -> Any:
    given.setdefault("eval_config_ids", [PASS, SCORE, CHOICE])
    given.setdefault("annotation_label_ids", [STARS, THUMBS])
    return cls(project_id=project, filters=[window(), *filters], page_size=50, **given)


def page(service: Any, made: Any, **given: Any) -> Any:
    given.setdefault("page_number", 0)
    given.setdefault("page_size", 50)
    given.setdefault("deadline_ms", 15_000)
    return read_bounded_filter_page(
        builder=made,
        analytics=service,
        filters=made.filters,
        key_field="trace_id" if made.GRAIN == "trace" else "id",
        **given,
    )


NAMES = {
    CHECKOUT: "checkout",
    REFUND: "refund",
    BARE: "bare",
    TWO_ROOTS: "two-roots",
    MARKED: "marked",
    VAPI: "vapi",
    RETELL: "retell",
    PLAIN_CALL: "plain-call",
    GONE: "gone",
}


def traces(service: Any, *filters: dict[str, Any], cls: Any = None, **given: Any) -> list:
    """The names of the listed traces, newest first; the page must be whole."""
    made = builder(cls or views.ObserveTraceViewListBuilder, *filters, **given)
    found = page(service, made)
    assert found.complete and not found.has_more, found.error_code
    return [NAMES[row["trace_id"]] for row in found.rows]


def spans(service: Any, *filters: dict[str, Any], **given: Any) -> list[str]:
    found = page(service, builder(views.SpanViewListBuilder, *filters, **given))
    assert found.complete and not found.has_more, found.error_code
    return [row["id"] for row in found.rows]


CHATS = ["marked", "two-roots", "bare", "refund", "checkout"]
CALLS = ["plain-call", "retell", "vapi"]


# -- pages ---------------------------------------------------------------------------


def test_a_trace_page_lists_each_live_trace_once_newest_first(service):
    assert traces(service) == [*CALLS, *CHATS]


def test_every_field_of_a_trace_row(service):
    made = builder(views.ObserveTraceViewListBuilder, leaf("trace_id", "equals", CHECKOUT))
    (row,) = page(service, made).rows
    expected = {
        "project_id": A,
        "trace_id": CHECKOUT,
        "root_span_id": "c-root",
        "id": "c-root",
        "span_name": "agent",
        "trace_name": "checkout",
        "observation_type": "agent",
        "start_time": D,
        "end_time": D + 5 * S,
        "created_at": D + M,
        "latency_ms": 5000,
        "status": "OK",
        "model": "",
        "provider": "",
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "cost": 0.0,
        "trace_session_id": SESSION,
        "end_user_id": ANN,
        "service_name": "shop",
        "_root_version": epoch_ns(D),
        "version_ns": epoch_ns(D),
    }
    assert row == expected


def test_every_field_of_a_span_row(service):
    made = builder(views.SpanViewListBuilder, leaf("span_id", "equals", "c-llm"))
    (row,) = page(service, made).rows
    expected = {
        "project_id": A,
        "trace_id": CHECKOUT,
        "id": "c-llm",
        "parent_span_id": "c-root",
        "name": "answer",
        "observation_type": "llm",
        "service_name": "",
        "start_time": D + S,
        "end_time": D + 2 * S,
        "created_at": D + S + M,
        "latency_ms": 1000,
        "model": "gpt-4o",
        "provider": "openai",
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "cost": 0.25,
        "status": "OK",
        "trace_name": "",
        "trace_session_id": None,
        "end_user_id": ANN,
        "_version": epoch_ns(D + S),
        "version_ns": epoch_ns(D + S),
    }
    assert row == expected


def test_numbered_pages_and_a_cursor_cut_the_same_list(service):
    everything = [*CALLS, *CHATS]
    made = builder(views.ObserveTraceViewListBuilder)
    numbered, cursored, cursor = [], [], {}
    for number in range(3):
        found = page(service, made, page_number=number, page_size=3)
        assert found.complete and found.has_more is (number < 2)
        numbered += [NAMES[row["trace_id"]] for row in found.rows]
        found = page(service, made, page_size=3, bounded_continuation=True,
                     include_incomplete_rows=True, **cursor)
        cursored += [NAMES[row["trace_id"]] for row in found.rows]
        last = found.rows[-1]
        cursor = {
            "cursor_start_time": last["start_time"],
            "cursor_order_token": last["trace_id"],
        }
    assert numbered == cursored == everything


def test_an_empty_project_and_an_empty_window(service):
    assert traces(service, project=EMPTY) == []
    made = views.ObserveTraceViewListBuilder(
        project_id=A, filters=[window(END + H, END + 2 * H)]
    )
    found = page(service, made)
    assert (found.rows, found.complete, found.has_more) == ([], True, False)


def test_a_page_too_deep_is_refused_without_a_read(service):
    found = page(service, builder(views.SpanViewListBuilder), page_number=10_000)
    assert (found.error_code, found.query_count) == (PAGE_DEPTH_EXCEEDED_CODE, 0)


def test_rows_of_one_microsecond_are_not_lost_between_pages(service):
    """The cursor holds microseconds and the stored start nanoseconds."""
    project, trace = uid("project-ties"), uid("trace-ties")
    rows = [
        {
            **span_row(span(trace, f"tie-{n:02}", D, project_id=project), ingested_at_ns=1),
            "start_ns": epoch_ns(D) + (n * 37) % 900,
        }
        for n in range(40)
    ]
    service.client.insert_rows("spans", rows)
    made = builder(views.SpanViewListBuilder, project=project)
    seen, cursor = [], {}
    for _ in range(12):
        found = page(service, made, page_size=7, **cursor)
        assert found.complete
        seen += [row["id"] for row in found.rows]
        if not found.has_more:
            break
        last = found.rows[-1]
        cursor = {
            "cursor_start_time": last["start_time"],
            "cursor_order_token": made.bounded_filter_row_order_token(last),
        }
    assert seen == sorted((f"tie-{n:02}" for n in range(40)), reverse=True)


def test_an_organization_page_keeps_the_projects_apart(service):
    made = views.ObserveTraceViewListBuilder(
        project_ids=[A, B], filters=[window(), attribute("city", "equals", "Pune")]
    )
    found = page(service, made)
    assert [(row["project_id"], row["trace_id"]) for row in found.rows] == [
        (A, REFUND),
        *sorted([(A, CHECKOUT), (B, CHECKOUT)], reverse=True),
    ]
    assert traces(service, project=B) == ["checkout"]


def test_a_read_that_runs_out_of_time_resumes_where_it_stopped(service, monkeypatch):
    """The first statement over the window fails. A cursor page publishes what
    the shorter ones found and says where to go on; a numbered one is refused."""
    real, calls = service.execute, []

    def slow(sql, params=None, **given):
        if "ORDER BY start_ns DESC" in sql:
            calls.append(params["high_ns"] - params["low_ns"])
            if len(calls) == 1 or len(calls) > 3:
                raise TrajectDbTimeoutError("too slow")
        return real(sql, params, **given)

    monkeypatch.setattr(service, "execute", slow, raising=False)
    made = builder(views.ObserveTraceViewListBuilder)
    first = page(service, made, bounded_continuation=True, include_incomplete_rows=True)
    assert not first.complete and first.error_code == "read_budget_exceeded"
    assert calls[1] < calls[0]
    floor = first.continuation_published_order_floor
    assert floor == (first.continuation_slice_end, None)
    assert all(row["start_time"] >= floor[0] for row in first.rows)

    calls.clear()
    numbered = page(service, made)
    assert (numbered.rows, numbered.complete) == ([], False)
    assert numbered.continuation_slice_end is None

    monkeypatch.setattr(service, "execute", real, raising=False)
    rest = page(
        service,
        made,
        bounded_continuation=True,
        include_incomplete_rows=True,
        cursor_start_time=floor[0],
        cursor_order_token="",
        continuation_slice_end=first.continuation_slice_end,
    )
    names = [NAMES[row["trace_id"]] for row in [*first.rows, *rest.rows]]
    assert rest.complete and names == [*CALLS, *CHATS]


def test_a_refused_statement_is_an_error_and_not_an_empty_page(service, monkeypatch):
    def refuse(*_args, **_given):
        raise TrajectDbQueryError("bad statement")

    monkeypatch.setattr(service, "execute", refuse, raising=False)
    with pytest.raises(TrajectDbQueryError):
        page(service, builder(views.SpanViewListBuilder))


# -- filters of the trace list -----------------------------------------------------------


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        # An attribute is of any span of the trace, and ignores case.
        ([attribute("city", "equals", "PUNE")], ["refund", "checkout"]),
        ([attribute("city", "equals", "goa")], ["checkout"]),
        # Each filter may be met by another span.
        (
            [attribute("city", "equals", "goa"), attribute("paid", "equals", True, kind="boolean")],
            ["checkout"],
        ),
        ([attribute("city", "in", ["goa", "x"])], ["checkout"]),
        ([attribute("city", "contains", "un")], ["refund", "checkout"]),
        ([attribute("city", "starts_with", "PU")], ["refund", "checkout"]),
        ([attribute("city", "ends_with", "oa")], ["checkout"]),
        ([attribute("city", "not_equals", "pune")], ["checkout"]),
        ([attribute("city", "is_not_null")], ["refund", "checkout"]),
        ([attribute("city", "is_null")], [*CALLS, "marked", "two-roots", "bare"]),
        ([attribute("score", "greater_than", 9, kind="number")], ["checkout"]),
        ([attribute("score", "between", [3, 5], kind="number")], ["checkout"]),
        ([attribute("score", "less_than", 4, kind="number")], []),
        # The same text and number are not the same value.
        ([attribute("count_text", "equals", "4")], ["checkout"]),
        ([attribute("count_text", "equals", 4, kind="number")], ["refund"]),
        (
            [
                attribute(
                    "count_text", "in", ["4", 4], attribute_value_types=["string", "number"]
                )
            ],
            ["refund", "checkout"],
        ),
        ([attribute("paid", "equals", True, kind="boolean")], ["checkout"]),
        ([attribute("paid", "equals", False, kind="boolean")], []),
        # A list is matched by its items, with their case and type.
        ([attribute("items", "contains", ["B"], kind="array")], ["checkout"]),
        ([attribute("items", "contains", ["b"], kind="array")], []),
        ([attribute("items", "contains", [1], kind="array")], ["checkout"]),
        ([attribute("items", "contains", ["1"], kind="array")], []),
        ([attribute("items", "contains", [True], kind="array")], ["checkout"]),
        ([attribute("items", "not_contains", ["z"], kind="array")], ["checkout"]),
        ([attribute("address", "contains", {"zip": "411001"}, kind="map")], ["checkout"]),
        ([attribute("address", "contains", {"zip": "0"}, kind="map")], []),
        ([attribute("address", "equals", {"zip": "411001"}, kind="map")], []),
        (
            [attribute("address", "equals", {"zip": "411001", "floor": 3}, kind="map")],
            ["checkout"],
        ),
        # Of the root.
        ([leaf("name", "equals", "Agent")], ["checkout"]),
        ([leaf("name", "equals", "answer")], []),
        ([leaf("trace_name", "contains", "check")], ["checkout"]),
        ([leaf("trace_name", "equals", "refund")], ["refund"]),
        ([leaf("status", "equals", "error")], []),
        ([leaf("latency_ms", "greater_than", 2500, kind="number")], ["plain-call", "refund", "checkout"]),
        ([leaf("session_id", "equals", SESSION)], ["checkout"]),
        ([leaf("trace_id", "in", [REFUND, BARE])], ["bare", "refund"]),
        ([leaf("trace_id", "not_in", [REFUND, BARE])], [*CALLS, "marked", "two-roots", "checkout"]),
        # Of any span.
        ([leaf("model", "equals", "GPT-4o")], ["checkout"]),
        ([leaf("span_name", "equals", "lookup")], ["checkout"]),
        ([leaf("observation_type", "equals", "tool")], ["bare", "checkout"]),
        ([leaf("service_name", "equals", "shop")], ["checkout"]),
        ([metric("environment", "equals", "staging")], ["refund"]),
        ([metric("prompt_name", "equals", "greeting")], ["checkout"]),
        # A content filter knows the text, not the quotes it may be stored in.
        ([metric("input", "equals", "Where is my ORDER?")], ["checkout"]),
        ([metric("input", "equals", "where is my order?")], []),
        ([metric("output", "contains", "last")], ["bare"]),
        ([metric("input_output", "contains", "order")], ["checkout"]),
        # Cost and tokens are the trace's; an unknown price is no number.
        ([leaf("cost", "greater_than", 0.2, kind="number")], ["bare", "checkout"]),
        ([leaf("total_tokens", "greater_than_or_equal", 15, kind="number")], ["refund", "checkout"]),
        ([leaf("total_tokens", "equals", 3, kind="number")], ["bare"]),
        ([leaf("cost", "is_null", kind="number")], ["refund"]),
        # Users. A merged user's spans hold the old id.
        ([leaf("user_id", "equals", "ann@x.io")], ["refund", "checkout"]),
        ([leaf("user_id", "contains", "bo")], ["bare"]),
        ([leaf("user_id", "not_equals", "bob")], ["refund", "checkout"]),
        ([leaf("user_id_type", "equals", "email")], ["refund", "checkout"]),
        ([leaf("user_id", "is_null")], [*CALLS, "marked", "two-roots"]),
        # Tags: an edited list replaces the ingested one, an empty one included.
        ([leaf("tags", "contains", ["vip"], kind="array")], ["checkout"]),
        ([leaf("tags", "contains", ["Blue"], kind="array")], ["checkout"]),
        ([leaf("tags", "contains", ["blue"], kind="array")], []),
        ([leaf("tag", "equals", "edited")], ["refund"]),
        ([leaf("tags", "is_not_null", kind="array")], ["refund", "checkout"]),
        ([leaf("tags", "not_contains", ["vip"], kind="array")], [*CALLS, *CHATS[:-1]]),
        # A time filter that leaves something out.
        (
            [leaf("start_time", "not_between", [D + H, D + 20 * H], kind="datetime")],
            ["checkout"],
        ),
    ],
)
def test_trace_filters(service, filters, expected):
    assert traces(service, *filters) == expected


def test_a_prototype_list_filters_cost_and_tokens_by_the_root(service):
    heavy = leaf("total_tokens", "greater_than", 1, kind="number")
    assert traces(service, heavy, cls=views.TraceViewListBuilder) == []


def test_simulated_traces_are_left_out_or_alone(service):
    assert traces(service, simulation_filter="exclude") == [*CALLS, *CHATS[1:]]
    assert traces(service, simulation_filter="only") == ["marked"]


def test_search_reads_the_names_and_the_id_of_a_trace(service):
    assert traces(service, search="CHECK") == ["checkout"]
    assert traces(service, search=REFUND[:13]) == ["refund"]


# -- filters of the span list --------------------------------------------------------------


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ([attribute("city", "equals", "goa")], ["c-llm"]),
        ([attribute("score", "greater_than", 3, kind="number")], ["c-llm", "c-root"]),
        ([attribute("count_text", "equals", 4, kind="number")], ["r-root"]),
        ([leaf("observation_type", "equals", "tool")], ["b-tool", "c-tool"]),
        ([leaf("status", "equals", "ERROR")], ["b-tool", "c-tool"]),
        ([leaf("cost", "greater_than", 0.3, kind="number")], ["b-llm2", "b-llm1"]),
        ([leaf("user_id", "equals", "ann@x.io")], ["r-root", "c-llm", "c-root"]),
        ([leaf("has_eval", "equals", True, kind="boolean", )],
         ["b-llm1", "r-llm", "c-tool", "c-llm", "c-root"]),
        ([leaf("my_annotations", "equals", True, kind="boolean", user_id=MIA)], ["c-llm"]),
    ],
)
def test_span_filters(service, filters, expected):
    assert spans(service, *filters) == expected


def test_a_span_is_absent_when_the_attribute_is(service):
    without = spans(service, attribute("city", "is_null"))
    assert "c-tool" in without and not {"c-root", "c-llm", "r-root"} & set(without)
    assert "c-gone" not in without and "g-root" not in without


# -- eval and annotation filters --------------------------------------------------------------


def evaluated(config: str, op: str, value: Any = None) -> dict[str, Any]:
    return leaf(config, op, value, col="EVAL_METRIC")


KNOWN = {
    PASS: views.EvalFilterMetadata((PASS,), "PASS_FAIL"),
    SCORE: views.EvalFilterMetadata((SCORE,), "SCORE"),
    CHOICE: views.EvalFilterMetadata((CHOICE,), "CHOICES"),
}


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        # c-llm first failed, then passed: only its newest result counts.
        (evaluated(PASS, "equals", "Passed"), ["checkout"]),
        (evaluated(PASS, "equals", "Failed"), ["checkout"]),
        (evaluated(PASS, "is_not_null"), ["checkout"]),
        (evaluated(SCORE, "greater_than", 60), ["checkout"]),
        (evaluated(SCORE, "between", [20, 30]), ["refund"]),
        (evaluated(SCORE, "equals", 50), ["checkout"]),
        (evaluated(CHOICE, "equals", "Happy"), ["checkout"]),
        (evaluated(CHOICE, "contains", "SA"), ["refund"]),
        (evaluated(CHOICE, "not_equals", "Happy"), ["refund"]),
        (evaluated(uid("unknown"), "equals", 1), []),
        (leaf("has_eval", "equals", True, kind="boolean"), ["bare", "refund", "checkout"]),
        (leaf("has_eval", "not_equals", True, kind="boolean"), [*CALLS, "marked", "two-roots"]),
    ],
)
def test_eval_filters(service, item, expected):
    assert traces(service, item, eval_filter_metadata=KNOWN) == expected


def test_an_eval_filter_of_spans_reads_the_newest_result(service):
    failed = evaluated(PASS, "equals", "failed")
    assert spans(service, failed, eval_filter_metadata=KNOWN) == ["c-tool"]


def annotated(label: str, op: str, value: Any = None, *, kind: str = "number"):
    return leaf(label, op, value, kind=kind, col="ANNOTATION")


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        (annotated(STARS, "greater_than", 3), ["checkout"]),
        # Written as text, and given to a span.
        (annotated(STARS, "equals", 2), ["refund"]),
        # The other project's score of the same trace is not read.
        (annotated(STARS, "equals", 1), []),
        (annotated(THUMBS, "equals", "Thumbs Up", kind="thumbs"), ["checkout"]),
        (annotated(THUMBS, "equals", "down", kind="thumbs"), []),
        (annotated(MOOD, "contains", ["Kind"], kind="categorical"), ["checkout"]),
        (annotated(MOOD, "contains", ["kind"], kind="categorical"), []),
        (annotated(NOTE, "contains", "good", kind="text"), ["bare"]),
        (annotated(STARS, "is_not_null"), ["refund", "checkout"]),
        (annotated(STARS, "is_null"), [*CALLS, "marked", "two-roots", "bare"]),
        (annotated(STARS, "equals", [NOA], kind="annotator"), ["refund"]),
        (leaf("annotator", "equals", MIA), ["bare", "checkout"]),
        # A score for every label of the project.
        (leaf("has_annotation", "equals", True, kind="boolean"), ["checkout"]),
        (leaf("has_annotation", "equals", False, kind="boolean"), [*CALLS, *CHATS[:-1]]),
        (leaf("my_annotations", "equals", True, kind="boolean", user_id=NOA), ["refund", "checkout"]),
        # Without a caller there is nobody whose annotations these are.
        (leaf("my_annotations", "equals", True, kind="boolean"), []),
    ],
)
def test_annotation_filters(service, item, expected):
    assert traces(service, item) == expected


# -- voice calls -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ([], CALLS),
        ([leaf("call_status", "equals", "completed")], ["vapi"]),
        ([leaf("call_status", "equals", "failed")], ["retell"]),
        ([leaf("call_status", "equals", "not-connected")], ["plain-call"]),
        ([leaf("call_id", "equals", "retell-1")], ["retell"]),
        ([leaf("call_type", "equals", "inbound")], ["vapi"]),
        ([leaf("ended_reason", "equals", "silence")], ["plain-call"]),
        ([leaf("ended_reason", "contains", "hung")], ["vapi"]),
        ([leaf("cost_cents", "equals", 50, kind="number")], ["vapi"]),
        ([leaf("cost_cents", "equals", 12.5, kind="number")], ["retell"]),
        ([leaf("duration", "equals", 61, kind="number")], ["vapi"]),
        # A call without a payload lasts as long as its root.
        ([leaf("duration", "equals", 90, kind="number")], ["plain-call"]),
        ([leaf("turn_count", "equals", 8, kind="number")], ["vapi"]),
        ([leaf("talk_ratio", "equals", 75, kind="number")], ["vapi"]),
        ([leaf("bot_wpm", "equals", 150, kind="number")], ["retell"]),
    ],
)
def test_voice_filters(service, filters, expected):
    assert traces(service, *filters, cls=views.VoiceViewListBuilder) == expected


def test_calls_of_a_simulator_are_left_out_or_alone(service):
    voice = views.VoiceViewListBuilder
    assert traces(service, cls=voice, simulation_filter="exclude") == CALLS[:2]
    assert traces(service, cls=voice, simulation_filter="only") == ["vapi"]
    assert voice.is_simulator_call(VAPI_LOG, "vapi")
    assert not voice.is_simulator_call(RETELL_LOG, "retell")
    assert voice.is_simulator_call({}, "", span_attributes={"fi.simulation.origin": "x"})


# -- names and values are data ---------------------------------------------------------------------


def test_a_hostile_attribute_name_is_a_name(service):
    """Quote-doubling lets this key end its own literal and read every row."""
    assert traces(service, attribute(HOSTILE, "equals", "found")) == ["checkout"]
    assert traces(service, attribute(HOSTILE, "equals", "x")) == []
    assert spans(service, attribute(HOSTILE, "equals", "found")) == ["c-root"]
    assert spans(service, attribute(HOSTILE, "equals", "found"), project=B) == []
    values = views.read_attribute_values(service, [(B, CHECKOUT)], [HOSTILE])
    assert values == []


@pytest.mark.parametrize(
    "item",
    [
        leaf("tags", "contains", [HOSTILE], kind="array"),
        leaf("name", "equals", HOSTILE),
        leaf("user_id", "contains", HOSTILE),
        annotated(HOSTILE, "equals", 1),
        attribute("address", "contains", {HOSTILE: "x"}, kind="map"),
        attribute("items", "contains", [HOSTILE], kind="array"),
    ],
)
def test_a_hostile_value_matches_nothing(service, item):
    assert traces(service, item) == []


@pytest.mark.parametrize(
    "item",
    [
        leaf("no_such_column", "equals", "x"),
        leaf("latency_ms", "equals", "x", kind="number"),
        leaf("latency_ms", "equals", 1),
        attribute("city", "between", ["a"]),
        attribute("city", "equals", None),
        attribute("score", "equals", True, kind="number"),
        attribute("items", "equals", ["a"], kind="array"),
        leaf("has_eval", "equals", "maybe", kind="boolean"),
        leaf("x", "equals", 1, col="WEIRD"),
    ],
)
def test_a_filter_that_cannot_be_stated_is_refused(item):
    with pytest.raises(views.UnsupportedFilterShapeError):
        builder(views.ObserveTraceViewListBuilder, item).compiled()


# -- a page's content --------------------------------------------------------------------------------


def rows_of(service: Any, *wanted: str) -> list[dict[str, Any]]:
    made = builder(views.ObserveTraceViewListBuilder, leaf("trace_id", "in", list(wanted)))
    return page(service, made).rows


def test_the_content_of_a_trace_page(service):
    rows = rows_of(service, CHECKOUT, REFUND, BARE)
    content = {
        row["trace_id"]: row for row in views.read_trace_page_content(service, rows)
    }
    root = content[CHECKOUT]
    assert (root["id"], root["input"], root["output"]) == (
        "c-root",
        '"Where is my ORDER?"',
        "On its way",
    )
    assert root["attrs_string"]["city"] == "Pune"
    assert root["attrs_number"]["score"] == 4
    assert root["attrs_bool"]["paid"] == 1
    assert json.loads(root["attributes_extra"])["items"] == ["a", "B", 1, True]
    assert json.loads(root["metadata"])["plan"] == "pro"
    assert root["has_resource_mark"] == 0
    assert "resource_attrs" not in root
    assert json.loads(root["trace_tags"]) == ["vip", {"name": "Blue", "color": "#00f"}]
    assert json.loads(content[REFUND]["trace_tags"]) == ["edited"]
    assert json.loads(content[BARE]["trace_tags"]) == []


def test_a_row_shows_what_its_trace_used(service):
    rows = rows_of(service, CHECKOUT, REFUND, BARE)
    content = views.read_trace_page_content(service, rows)
    by_trace = {row["trace_id"]: row for row in content}
    shown = {}
    for row in rows:
        entry = {**row, **{k: by_trace[row["trace_id"]][k] for k in ("input", "output")}}
        views.apply_trace_rollup(entry, by_trace[row["trace_id"]])
        shown[NAMES[row["trace_id"]]] = entry
    checkout, refund, bare = shown["checkout"], shown["refund"], shown["bare"]
    assert (checkout["cost"], checkout["total_tokens"]) == (0.25, 15)
    assert (checkout["cost_status"], checkout["model"]) == ("known", "gpt-4o")
    assert checkout["status"] == "ERROR"  # its only tool failed
    assert (refund["cost"], refund["cost_status"], refund["price_known"]) == (
        None,
        "unknown",
        False,
    )
    assert (refund["prompt_tokens"], refund["completion_tokens"]) == (100, 50)
    assert (bare["input"], bare["output"]) == ("first question", "last answer")
    assert (bare["cost"], bare["provider"]) == (1.5, "anthropic")
    assert "capture_coverage" not in checkout


def test_a_page_whose_span_is_gone_is_not_served(service):
    rows = [{"project_id": A, "trace_id": GONE, "id": "g-root"}]
    with pytest.raises(views.PageContentIncomplete):
        views.read_page_content(service, rows)


def test_custom_columns_take_the_latest_span_of_a_trace(service):
    found = views.read_attribute_values(
        service,
        [(A, CHECKOUT), (A, REFUND), (B, CHECKOUT)],
        ["city", "score", "paid", "items", "count_text", "is_deleted"],
    )
    values = {
        (row["project_id"], row["trace_id"], row["attribute_key"]): json.loads(
            row["attribute_value_json"]
        )
        for row in found
    }
    assert values == {
        (A, CHECKOUT, "city"): "Goa",
        (A, CHECKOUT, "score"): 9.5,
        (A, CHECKOUT, "paid"): True,
        (A, CHECKOUT, "items"): ["a", "B", 1, True],
        (A, CHECKOUT, "count_text"): "4",
        (A, REFUND, "city"): "pune",
        (A, REFUND, "count_text"): 4,
        (B, CHECKOUT, "city"): "Pune",
        (B, CHECKOUT, "score"): 4,
    }


def test_the_users_of_a_page(service, monkeypatch):
    from tracer.services.trajectdb import end_user_dict_reader

    monkeypatch.setattr(
        end_user_dict_reader, "get_reader", lambda *_a, **_k: service.reader()
    )
    found = views.read_trace_users(
        service, [(A, CHECKOUT), (A, REFUND), (A, BARE), (A, MARKED), (B, CHECKOUT)]
    )
    assert {(r["project_id"], r["trace_id"]): r["user_id"] for r in found.data} == {
        (A, CHECKOUT): "ann@x.io",
        (A, REFUND): "ann@x.io",
        (A, BARE): "bob",
    }


# -- eval and annotation cells ---------------------------------------------------------------------------


TYPES = {PASS: "Pass/Fail", SCORE: "score", CHOICE: "choices"}


def test_the_eval_cells_of_an_observe_trace_page(service):
    rows = views.read_page_evals(
        service, trace_ids=[CHECKOUT, REFUND, BARE], config_ids=[PASS, SCORE, CHOICE]
    )
    cells = views.pivot_eval_counts(
        rows, output_types=TYPES, declared_choices={CHOICE: ["Happy", "Sad", "Angry"]}
    )
    assert cells == {
        CHECKOUT: {
            PASS: {"pass": 1, "fail": 1},
            SCORE: 75.0,
            CHOICE: {"Happy": 1, "Sad": 0, "Angry": 0, "calm": 1},
        },
        REFUND: {
            PASS: {"error": True},
            SCORE: 25.0,
            CHOICE: {"Happy": 0, "Sad": 1, "Angry": 0},
        },
        BARE: {PASS: {"status": "skipped", "skipped_reason": "no input"}},
    }


def test_the_eval_cells_of_a_span_page(service):
    rows = views.read_page_evals(
        service,
        trace_ids=[CHECKOUT],
        config_ids=[PASS, SCORE],
        span_entities=[(CHECKOUT, "c-llm"), (CHECKOUT, "c-tool")],
    )
    cells = views.pivot_eval_counts(rows, output_types=TYPES, declared_choices={})
    assert cells == {
        (CHECKOUT, "c-llm"): {PASS: {"pass": 1, "fail": 0}, SCORE: 50.0},
        (CHECKOUT, "c-tool"): {PASS: {"pass": 0, "fail": 1}},
    }


def test_the_eval_cells_of_a_prototype_page(service):
    rows = views.read_page_evals(
        service,
        trace_ids=[CHECKOUT],
        config_ids=[PASS, SCORE, CHOICE],
        newest_per_span=False,
    )
    cells = views.pivot_eval_scores(rows, output_types=TYPES)[CHECKOUT]
    assert cells[SCORE] == {"avg_score": 75.0, "pass_rate": 0.0, "count": 2}
    assert cells[CHOICE] == {"per_choice": {"Happy": 100.0, "calm": 100.0}}
    assert cells[PASS]["count"] == 3


def test_the_annotations_of_a_span_page(service):
    rows = views.read_span_annotations(
        service,
        [(A, CHECKOUT, "c-llm"), (A, REFUND, "r-llm"), (A, CHECKOUT, "c-root")],
        [STARS, THUMBS],
    )
    cells = views.pivot_span_annotations(rows, {STARS: "star", THUMBS: "thumbs_up_down"})
    assert set(cells) == {(A, CHECKOUT, "c-llm"), (A, REFUND, "r-llm")}
    assert cells[(A, REFUND, "r-llm")] == {STARS: 2}


def test_too_many_rows_are_a_refusal(service, monkeypatch):
    monkeypatch.setattr(views, "MAX_PAGE_EVAL_ROWS", 2)
    with pytest.raises(views.ResultLimitExceeded):
        views.read_page_evals(
            service, trace_ids=[CHECKOUT], config_ids=[PASS, SCORE, CHOICE]
        )


def test_configs_with_data_and_one_eval(service):
    found = service.get_eval_config_ids_with_data([PASS, SCORE, uid("none")])
    assert found == sorted([PASS, SCORE])
    assert service.get_eval_config_ids_with_data([]) == []
    detail = service.get_eval_detail("c-llm", PASS, project_id=A)
    assert (detail["output_bool"], detail["trace_id"]) == (True, CHECKOUT)
    # The span is live in A only; B has no such span.
    assert service.get_eval_detail("c-llm", PASS, project_id=B) is None
    assert service.get_eval_detail("c-gone", PASS, project_id=A) is None


def test_the_traces_of_scored_spans(service):
    assert service.get_span_trace_map(
        [CHECKOUT, REFUND], project_id=A, scored_span_ids=["c-llm", "r-llm", "b-llm1"]
    ) == {"c-llm": CHECKOUT, "r-llm": REFUND}
    assert service.get_span_trace_map(
        [],
        trace_identities=[(A, CHECKOUT), (B, CHECKOUT)],
        scored_span_identities=[(B, "c-root"), (B, "c-llm")],
    ) == {(B, "c-root"): (B, CHECKOUT)}
    with pytest.raises(ValueError, match="project"):
        service.get_span_trace_map([CHECKOUT], scored_span_ids=["c-llm"])


# -- sorted lists, counts, neighbours -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("column", "direction", "expected"),
    [
        ("cost", "desc", ["bare", "checkout"]),
        ("total_tokens", "desc", ["refund", "checkout", "bare"]),
        ("prompt_tokens", "desc", ["refund", "checkout", "bare"]),
        ("latency", "desc", ["plain-call", "checkout", "refund"]),
    ],
)
def test_a_sorted_page(service, column, direction, expected):
    made = builder(views.ObserveTraceViewListBuilder)
    sql, params = made.sorted_query([{"column_id": column, "direction": direction}])
    rows = service.run(sql, params).data
    assert [NAMES[row["trace_id"]] for row in rows][: len(expected)] == expected
    if column == "cost":
        assert NAMES[rows[-1]["trace_id"]] == "refund"  # no price sorts last


def test_the_exact_count_of_a_list(service):
    for filters, total in (((), 8), ((attribute("score", "greater_than", 9, kind="number"),), 1)):
        sql, params = builder(views.ObserveTraceViewListBuilder, *filters).count_query()
        assert service.run(sql, params).data == [{"total": total}]


def run_page(service: Any, *order: tuple[str, str], **given: Any) -> tuple[list[str], int]:
    """The root ids of a page of one run's traces, and how many there are."""
    given = {"page_size": 50, "page_number": 0, "project_version_id": RUN, **given}
    made = views.TraceViewListBuilder(project_id=RUNS, filters=[window()], **given)
    sort = [{"column_id": column, "direction": word} for column, word in order]
    read, total = views.read_sorted_page(service, made, sort, timeout_ms=lambda: 15_000)
    return [row["root_span_id"] for row in read.data], total


@pytest.mark.parametrize(
    ("order", "expected"),
    [
        ((), ["s-root", "f-root"]),
        ((("start_time", "asc"),), ["f-root", "s-root"]),
        ((("latency", "asc"),), ["f-root", "s-root"]),
        ((("trace_name", "asc"),), ["s-root", "f-root"]),
        ((("status", "asc"),), ["s-root", "f-root"]),
        # The cost of the root alone, as the row shows it.
        ((("cost", "desc"),), ["f-root", "s-root"]),
    ],
)
def test_the_traces_of_a_run_in_order(service, order, expected):
    assert run_page(service, *order) == (expected, 2)


def test_a_trace_with_two_roots_takes_one_place(service):
    first, _ = run_page(service, page_size=1)
    second, _ = run_page(service, page_size=1, page_number=1)
    assert (first, second) == (["s-root"], ["f-root"])
    with pytest.raises(views.UnsupportedFilterShapeError):
        run_page(service, ("no_such_column", "asc"))


def test_the_totals_of_a_run(service):
    made = views.TraceViewListBuilder(
        project_id=RUNS, filters=[window()], project_version_id=RUN
    )
    sql, params = made.totals_query()
    assert service.run(sql, params).data == [
        {
            "total_traces": 2,
            "total_cost": 3.0,
            "avg_cost": 1.5,
            "avg_tokens": 4.0,
            "avg_latency": 500.0,
        }
    ]


def test_the_exact_count_of_a_span_list(service):
    made = builder(views.SpanViewListBuilder, project=RUNS)
    assert made.filters_only_time()
    sql, params = made.count_query()
    assert service.run(sql, params).data == [{"total": 6}]
    filtered = builder(views.SpanViewListBuilder, leaf("status", "equals", "ERROR"))
    assert not filtered.filters_only_time()


@pytest.fixture
def _no_skill_settings(monkeypatch):
    """No published skill version and no denied load, which Postgres holds."""
    from tracer.services.trajectdb.query_builders import skill_runtime

    nothing = skill_runtime.SkillLoadViaExclusions((), ())
    monkeypatch.setattr(
        skill_runtime, "resolve_skill_load_via_exclusions", lambda _projects: nothing
    )
    monkeypatch.setattr(views, "verified_skill_identities", lambda _project: [])


@pytest.mark.usefixtures("_no_skill_settings")
def test_whether_a_skill_was_loaded(service):
    assert service.has_skill_load(RUNS, [window()])
    assert not service.has_skill_load(RUNS, [window(D + 2 * H, D + 3 * H)])
    assert not service.has_skill_load(A, [window()])


@pytest.mark.usefixtures("_no_skill_settings")
def test_the_slowest_traces_of_a_runtime_card(service, monkeypatch):
    """A trace of the card may have started before the card's window."""
    from tracer.services.read_deadlines import runtime_cohorts

    held: dict[str, Any] = {}
    monkeypatch.setattr(
        runtime_cohorts.cache, "set", lambda key, value, **_: held.update({key: value})
    )
    monkeypatch.setattr(runtime_cohorts.cache, "get", held.get)
    low, high = D + H + timedelta(milliseconds=500), D + 2 * H
    bounds = tuple(epoch_ns(at) // 1000 for at in (low, high))
    cohort = runtime_cohorts.cohort_filter(RUNS, [RUN_SLOW], latency_window=bounds)

    def read(*edges: datetime) -> tuple[list[str], int]:
        day = leaf("created_at", "between", list(edges), kind="datetime")
        made = views.ObserveTraceViewListBuilder(
            project_id=RUNS, filters=[day, cohort], page_size=50
        )
        page, total = views.read_sorted_page(
            service, made, runtime_cohorts.LATENCY_DESC, timeout_ms=lambda: 15_000
        )
        return [row["root_span_id"] for row in page.data], total

    assert read(low, high) == (["s-root"], 1)
    with pytest.raises(views.UnsupportedFilterShapeError, match="window changed"):
        read(low, high + M)


def neighbours(service: Any, made: Any, target: str) -> Any:
    return read_bounded_filter_neighbors(
        builder=made,
        analytics=service,
        filters=made.filters,
        key_field="trace_id" if made.GRAIN == "trace" else "id",
        target_id=target,
        deadline_ms=15_000,
    )


def test_the_neighbours_of_a_trace(service):
    made = builder(views.ObserveTraceViewListBuilder)
    found = neighbours(service, made, BARE)
    assert found.complete
    assert (found.newer["trace_id"], found.older["trace_id"]) == (TWO_ROOTS, REFUND)
    newest = neighbours(service, made, PLAIN_CALL)
    assert newest.newer is None and newest.older["trace_id"] == RETELL
    oldest = neighbours(service, made, CHECKOUT)
    assert oldest.older is None and oldest.newer["trace_id"] == REFUND
    assert neighbours(service, made, GONE).error_code == "target_not_found"


def test_the_neighbours_of_a_filtered_span(service):
    made = builder(views.SpanViewListBuilder, leaf("status", "equals", "ERROR"))
    found = neighbours(service, made, "c-tool")
    assert (found.newer["id"], found.older) == ("b-tool", None)
    assert neighbours(service, made, "c-llm").error_code == "target_not_found"


# -- what a project holds ----------------------------------------------------------------------------------


def test_roots_and_holders(service):
    assert service.has_root_span(A, conversation=True)
    assert service.has_root_span(A, conversation=False)
    assert not service.has_root_span(B, conversation=True)
    assert not service.has_root_span(A, conversation=False, since=D + 6 * H)
    assert service.projects_holding_traces([A, B], [CHECKOUT, GONE]) == {
        (A, CHECKOUT),
        (B, CHECKOUT),
    }
    assert service.projects_holding_traces(
        [A, B], [CHECKOUT], window=(D + H, D + 2 * H)
    ) == set()


def test_a_cursor_carries_every_filter_the_list_can_state():
    def supported(*filters: dict[str, Any], grain: str = "trace") -> bool:
        return views.view_cursor_supported(
            [window(), *filters], grain=grain, project_ids=[A]
        )

    assert supported() and supported(grain="span")
    assert supported(attribute("city", "equals", "x"), leaf("cost", "gte", 1, kind="number"))
    assert supported(evaluated(PASS, "equals", "passed"))
    assert supported(leaf("tags", "contains", ["x"], kind="array"))
    assert not supported(leaf("no_such_column", "equals", "x"))
