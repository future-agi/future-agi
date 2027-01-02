"""The span readers, the property catalog, the public query API and the error
feed on a real TrajectDB.

A 200 proves little here: TrajectDB answers an unknown column or a missing
attribute with NULLs. So every read runs over rows with known contents, and its
result is compared with one worked out by hand. The rows are stored through the
application's own converter (``writers.adapter.span_row``), the last write of
some spans is a deletion, and a second project holds copies of the first one's
trace and span ids.

    pytest --noconftest tracer/services/trajectdb/tests/test_readers_public_feed_live.py

The server is started here, on 127.0.0.1:14442 (``TRAJECTDB_CH07_PORT``), or on
a free port when that one is taken, and is killed with its data at the end. A
server that does not start fails the run; it never skips it. No test reads
PostgreSQL: what comes from there is replaced in the test that needs it.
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

from tracer.services.read_deadlines.read_deadline import (
    ReadDeadline,
    ReadDeadlineExceeded,
)
from tracer.services.trajectdb.apply_schema import main as apply_schema
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.errors import TrajectDbError
from tracer.services.trajectdb.span_reader import (
    ConflictingSpanOwnerError,
    TrajectDbSpan,
    TrajectDbSpanReader,
    UnscopedSpanReadError,
    merge_span_attributes,
    reader_with_server_cap,
    span_attributes,
    span_to_annotation_source_dict,
)
from tracer.services.trajectdb.writers.adapter import SPAN_FIELDS, epoch_ns, span_row

BINARY = (
    os.environ.get("TRAJECTDB_BINARY")
    or os.environ.get("TRAJECTDB_TEST_BINARY")
    or shutil.which("trajectdb")
    or ""
)
PORT = int(os.environ.get("TRAJECTDB_CH07_PORT", "14442"))
DATA = Path("/tmp/fagi-tdb-ch07-test")

D1 = datetime(2026, 12, 1, 10, tzinfo=UTC)
S = timedelta(seconds=1)
M = timedelta(minutes=1)
H = timedelta(hours=1)
DAY = timedelta(days=1)


def uid(name: str) -> str:
    """A stable UUID for ``name``."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"ws-ch07/{name}"))


ORG, OTHER_ORG = uid("org"), uid("other-org")
A, B = uid("project-a"), uid("project-b")
T1, T2, T3, T4, T5 = (uid(f"trace-{n}") for n in range(1, 6))
SESSION, OLD_SESSION, LONE_SESSION = uid("s"), uid("s-old"), uid("s-lone")
USER, OTHER_USER = uid("u"), uid("u-other")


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
            + ["--allow-insecure-bind", "--max-query-memory-mb", "512"]
            + ["--wal-fsync-every", "0"],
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
    """A stored span as the writers get it."""
    latency = fields.pop("latency_ms", 1000)
    tokens = (fields.get(f"{side}_tokens") or 0 for side in ("prompt", "completion"))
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
        "total_tokens": sum(tokens),
        "status": "OK",
        "created_at": at,
        "updated_at": at,
        "deleted": False,
        "trace_session_id": None,
        "trace_name": "",
        **fields,
    }


def store(
    client: TrajectDbClient, *spans: dict[str, Any], arrived: datetime | None = None
) -> None:
    client.insert_rows(
        "spans",
        [
            span_row(s, ingested_at_ns=epoch_ns(arrived or s["created_at"] + M))
            for s in spans
        ],
    )


CHECKOUT = {
    "trace_session_id": SESSION,
    "end_user_id": USER,
    "trace_name": "checkout",
}
SPANS = (
    # T1: an agent, a model call, a failed tool below it.
    span(
        T1,
        "r1",
        D1,
        name="checkout",
        observation_type="agent",
        latency_ms=5000,
        input=json.dumps({"q": "Where is my ORDER?"}),
        output="On its way",
        tags=["vip"],
        metadata={"plan": "pro"},
        resource_attributes={"service.name": "shop"},
        span_attributes={"user.id": "ann", "score": 4, "ok": True, "items": [1, 2]},
        span_events=[{"name": "first_token", "timestamp": "2026-12-01T10:00:00Z"}],
        **CHECKOUT,
    ),
    span(
        T1,
        "llm1",
        D1 + S,
        parent_span_id="r1",
        name="answer",
        observation_type="llm",
        model="gpt-4o",
        provider="openai",
        prompt_tokens=10,
        completion_tokens=5,
        cost=0.25,
        input="look at data:image/png;base64,AAAA\nand data:image/png;base64,BBBB",
        output="fine",
        span_attributes={
            "gen_ai.request.model": "gpt-4o",
            "gen_ai.request.temperature": 0.5,
            "gen_ai.request.max_tokens": 64,
            "deployment.environment": "staging",
        },
        **CHECKOUT,
    ),
    span(
        T1,
        "tool1",
        D1 + 2 * S,
        parent_span_id="llm1",
        name="lookup_order",
        observation_type="tool",
        status="ERROR",
        status_message="timeout talking to the warehouse",
        input="{}",
        **CHECKOUT,
    ),
    # Its last write deletes it (see ``db``).
    span(T1, "gone1", D1 + 3 * S, parent_span_id="r1", cost=100.0, **CHECKOUT),
    # T2: the same session stored under an id a migration merged; the price of
    # its model call is unknown, and a summary repeats that call's tokens.
    span(
        T2,
        "r2",
        D1 + H,
        name="checkout",
        observation_type="agent",
        prompt_tokens=7,
        completion_tokens=3,
        span_attributes={
            "fi.usage.contribution": "none",
            "fi.cost.kind": "unknown",
        },
        input="second",
        trace_session_id=OLD_SESSION,
        end_user_id=USER,
    ),
    span(
        T2,
        "llm2",
        D1 + H + S,
        parent_span_id="r2",
        observation_type="llm",
        model="mystery",
        prompt_tokens=7,
        completion_tokens=3,
        span_attributes={"fi.cost.kind": "unknown"},
        trace_session_id=OLD_SESSION,
        end_user_id=USER,
    ),
    # T3: a Pydantic run whose numbers are the sum of its two calls, no session.
    span(
        T3,
        "r3",
        D1 + DAY,
        name="pydantic_ai.agent.run",
        observation_type="agent",
        prompt_tokens=30,
        completion_tokens=6,
        cost=0.75,
        input="third",
    ),
    *(
        span(
            T3,
            f"llm3{part}",
            D1 + DAY + (n + 1) * S,
            parent_span_id="r3",
            observation_type="llm",
            model=model,
            prompt_tokens=prompt,
            completion_tokens=3,
            cost=cost,
        )
        for n, (part, model, prompt, cost) in enumerate(
            (("a", "small", 10, 0.25), ("b", "large", 20, 0.5))
        )
    ),
    # T4: no root; its parent never arrived.
    span(T4, "orphan", D1 + DAY + H, parent_span_id="never", observation_type="llm"),
    # T5: a simulated conversation.
    span(
        T5,
        "r5",
        D1 + DAY + 2 * H,
        observation_type="conversation",
        resource_attributes={"fi.simulation.origin": "simulation"},
        span_attributes={
            "conversation.transcript.0.message.content": "I want a REFUND now"
        },
        trace_session_id=LONE_SESSION,
        end_user_id=OTHER_USER,
    ),
    # Project B holds copies of T1 and of the span id "r1", written later.
    span(
        T1,
        "r1",
        D1,
        project_id=B,
        org_id=OTHER_ORG,
        name="replayed",
        observation_type="agent",
        input="secret of b",
        cost=9.0,
        updated_at=D1 + DAY,
        trace_session_id=SESSION,
    ),
)


@pytest.fixture(scope="module")
def db():
    with _server() as client:
        store(client, *SPANS)
        gone = span_row(
            next(s for s in SPANS if s["id"] == "gone1"), ingested_at_ns=0
        )
        client.insert_rows(
            "spans", [{**gone, "is_deleted": 1, "_version": epoch_ns(D1 + H)}]
        )
        client.insert_rows(
            "trace_session_id_remap",
            [{"old_id": OLD_SESSION, "new_id": SESSION, "version": 1}],
        )
        client.insert_rows(
            "curated_traces",
            [
                {
                    "project_id": A,
                    "trace_id": T1,
                    "name": "checkout",
                    "input": "Where?",
                    "tags": '["vip"]',
                    "trace_session_id": SESSION,
                    "created_at": "2026-12-01 10:00:00.000000",
                    "version": 1,
                    "is_deleted": 0,
                }
            ],
        )
        client.insert_rows(
            "saved_tags",
            [
                {
                    "project_id": A,
                    "entity_type": "span",
                    "entity_id": "llm1",
                    "tags": '["reviewed", {"name": "good", "color": "#22C55E"}]',
                    "version": 1,
                    "is_deleted": 0,
                }
            ],
        )
        yield client


@pytest.fixture
def reader(db):
    return TrajectDbSpanReader(db)


def ids(rows) -> list[str]:
    return [row["id"] if isinstance(row, dict) else row.id for row in rows]


# A survivor is the smallest old id, so SESSION's spans resolve to OLD_SESSION.
KEPT_SESSION = OLD_SESSION


# -- one span ------------------------------------------------------------------------


def test_a_span_comes_back_with_every_field_it_was_stored_with(reader):
    root = reader.get("r1", project_id=A)
    assert isinstance(root, TrajectDbSpan)
    assert (root.id, root.pk, root.project_id, root.trace_id) == ("r1", "r1", A, T1)
    assert (root.parent_span_id, root.name, root.trace_name) == (
        "",
        "checkout",
        "checkout",
    )
    assert (root.observation_type, root.status, root.org_id) == ("agent", "OK", ORG)
    assert (root.start_time, root.end_time) == (D1, D1 + 5 * S)
    assert (root.latency_ms, root.created_at) == (5000, D1 + M)
    assert (root.trace_session_id, root.end_user_id) == (SESSION, USER)
    assert root.project_version_id is root.prompt_version_id is None
    assert json.loads(root.input) == {"q": "Where is my ORDER?"}
    assert (root.output, json.loads(root.tags)) == ("On its way", ["vip"])
    assert json.loads(root.metadata) == {"plan": "pro"}
    assert json.loads(root.resource_attrs) == {"service.name": "shop"}
    assert json.loads(root.attributes_extra) == {"items": [1, 2]}
    assert json.loads(root.span_events)[0]["name"] == "first_token"
    assert root.attrs_string["user.id"] == "ann"
    assert root.attrs_number == {"score": 4.0}
    assert root.attrs_bool == {"ok": 1}


def test_the_columns_kept_among_the_attributes_are_not_attributes(reader):
    root = reader.get("r1", project_id=A)
    # The server's own copies of the metadata and resource keys are.
    assert root.attrs_string == {
        "user.id": "ann",
        "plan": "pro",
        "service.name": "shop",
    }
    call = reader.get("llm1", project_id=A)
    # "environment" is the column made of the attribute it stands next to.
    assert call.attrs_string == {
        "gen_ai.request.model": "gpt-4o",
        "deployment.environment": "staging",
    }
    assert call.llm_request_model == "gpt-4o"
    assert (call.temperature, call.max_tokens, call.top_p) == (0.5, 64, None)
    assert span_attributes(root)["items"] == [1, 2]
    assert span_attributes(root)["ok"] is True


def test_a_senders_own_environment_and_release_stay_attributes(db, reader):
    trace = uid("own-environment")
    store(
        db,
        span(trace, "own", D1, span_attributes={"environment": "eu", "release": "7"}),
        span(
            trace,
            "derived",
            D1 + S,
            resource_attributes={"service.version": "8", "environment": "us"},
        ),
    )
    own = reader.get("own", project_id=A)
    assert own.attrs_string == {"environment": "eu", "release": "7"}
    derived = reader.get("derived", project_id=A)
    assert "release" not in derived.attrs_string


def test_get_returns_the_copy_written_last_inside_the_scope(reader):
    assert reader.get("r1", project_ids=[A, B]).project_id == B
    assert reader.get("r1", project_id=A).name == "checkout"
    assert reader.get("r1", project_ids=[]) is None
    assert reader.get("gone1", project_id=A) is None
    assert reader.get("nope", project_id=A) is None
    with pytest.raises(UnscopedSpanReadError):
        reader.get("r1")


def test_edited_tags_replace_the_ingested_ones(reader):
    edited = ["reviewed", {"name": "good", "color": "#22C55E"}]
    assert json.loads(reader.get("llm1", project_id=A).tags) == edited
    exported = reader.export_fields_by_ids(["llm1", "r1"], {"tags"}, project_id=A)
    assert {k: json.loads(v["tags"]) for k, v in exported.items()} == {
        "llm1": ["reviewed", "good"],
        "r1": ["vip"],
    }


def test_the_newest_project_of_a_trace_and_of_a_span(reader):
    assert reader.newest_trace_project(T1, [A, B]) == B
    assert reader.newest_trace_project(T1, [A]) == A
    assert reader.newest_trace_projects([T1, T2, uid("none")], [A, B]) == {
        T1: B,
        T2: A,
    }
    assert reader.newest_span_projects(["r1", "llm1", "gone1"], [A, B]) == {
        "r1": B,
        "llm1": A,
    }


def test_a_traces_own_row(reader):
    row = reader.get_trace_row(T1, project_id=A)
    assert (row["id"], row["name"], row["input"]) == (T1, "checkout", "Where?")
    assert (row["session_id"], row["project_version_id"]) == (SESSION, None)
    assert row["created_at"] == D1
    # Without a row of its own, a trace has the fields of its root.
    copy = reader.get_trace_row(T1, project_id=B)
    assert (copy["name"], copy["input"]) == ("replayed", "secret of b")
    assert reader.get_trace_row(uid("none"), project_id=A) is None
    assert reader.get_trace_row(T1, project_id="") is None


# -- the spans of a trace ----------------------------------------------------------------


def test_the_spans_of_a_trace_in_order_and_without_other_tenants(reader):
    spans = reader.list_by_trace(T1, project_id=A)
    assert ids(spans) == ["r1", "llm1", "tool1"]
    lean = reader.list_by_trace(T1, project_id=A, include_heavy=False)
    assert ids(lean) == ids(spans)
    assert (lean[0].resource_attrs, lean[0].attributes_extra) == ("", "")
    assert lean[0].input == spans[0].input
    assert len(reader.list_by_trace(T1, project_ids=[A, B])) == 4
    assert reader.list_by_trace(T1, project_ids=[]) == []
    with pytest.raises(UnscopedSpanReadError):
        reader.list_by_trace(T1)


def test_the_spans_of_several_traces(reader):
    order = sorted((T1, T2, T3))
    own = {
        T1: ["r1", "llm1", "tool1"],
        T2: ["r2", "llm2"],
        T3: ["r3", "llm3a", "llm3b"],
    }
    spans = reader.list_by_trace_ids([T1, T2, T3], project_id=A)
    assert ids(spans) == [i for t in order for i in own[t]]
    calls = reader.list_by_trace_ids(
        [T1, T2, T3], project_id=A, child_types=["llm"], limit_per_trace=1
    )
    first = {T1: "llm1", T2: "llm2", T3: "llm3a"}
    assert ids(calls) == [first[t] for t in order]
    assert ids(reader.list_by_trace_ids(order, project_id=A, limit=2)) == own[order[0]][:2]
    marked = reader.list_by_trace_ids(
        [T1, T5], project_id=A, include_heavy=False, include_simulation_mark=True
    )
    assert {s.id: s.resource_attrs for s in marked if s.id in ("r1", "r5")} == {
        "r1": "",
        "r5": '{"fi.simulation.origin": "simulation"}',
    }


def test_the_numbers_of_spans_without_their_content(reader):
    rows = reader.scalar_metrics_by_trace_ids([T1, T2], project_id=A)
    by_id = {row.id: row for row in rows}
    assert by_id["llm1"].cost == 0.25
    assert by_id["llm2"].cost is None, "an unknown price is not a zero"
    assert by_id["llm1"].total_tokens == 15
    assert by_id["tool1"].parent_span_id == "llm1"
    assert by_id["tool1"].status_message.startswith("timeout")


def test_a_capped_read_keeps_tools_and_failures_first(reader):
    capped = reader.list_by_trace_bounded(T1, limit=2, io_max_chars=4, project_id=A)
    assert (ids(capped.spans), capped.total, capped.truncated) == (
        ["r1", "tool1"],
        3,
        True,
    )
    assert capped.spans[0].input == '{"q"'
    whole = reader.list_by_session_bounded(SESSION, limit=9, project_id=A)
    assert ids(whole.spans) == ["r1", "llm1", "tool1", "r2", "llm2"]
    assert not whole.truncated


def test_roots(reader):
    roots = reader.roots_by_trace_ids([T1, T2, T3, T4], project_id=A)
    assert sorted(ids(roots)) == ["r1", "r2", "r3"]
    before = reader.roots_by_trace_ids([T1, T2], project_id=A, cutoff=D1 + 2 * M)
    assert ids(before) == ["r1"]
    assert reader.root_ids_by_trace_ids([T1, T2, T4], [A]) == {
        T1: ("r1", A),
        T2: ("r2", A),
    }
    assert reader.root_ids_by_trace_ids([T1], []) == {}
    assert sorted(reader.all_root_ids_by_trace_ids([T1, T3], project_id=A)) == [
        ("r1", A),
        ("r3", A),
    ]
    by_trace = reader.list_root_spans_by_trace_ids(
        [T1, T2, T4], project_id=A, columns=["trace_id", "id", "input"]
    )
    assert by_trace[T2] == {"trace_id": T2, "id": "r2", "input": "second"}
    assert set(by_trace) == {T1, T2}
    assert set(
        reader.list_root_spans_by_trace_ids(
            [T1, T5], project_id=A, observation_type="conversation"
        )
    ) == {T5}


def test_a_root_that_starts_after_its_child_is_still_found(db, reader):
    trace = uid("late-root")
    store(
        db,
        span(trace, "early-child", D1, parent_span_id="late-root"),
        span(trace, "late-root", D1 + S),
        span(trace, "later-root", D1 + 2 * S),
    )
    assert reader.root_ids_by_trace_ids([trace], [A]) == {trace: ("late-root", A)}
    assert reader.per_trace_root_span_start_times([trace, T4], [A]) == {
        trace: D1 + S,
        T4: None,
    }


def test_roots_whose_input_holds_a_word(reader):
    found = reader.root_trace_ids_matching([T1, T2, T5], "order", project_id=A)
    assert found == [T1]
    assert reader.root_trace_ids_matching([T1, T5], "refund", project_id=A) == [T5]
    assert reader.root_trace_ids_matching([T1], "secret", project_id=A) == []


def test_children_tools_and_first_of_a_type(reader):
    assert ids(reader.list_by_parent("r1", project_id=A)) == ["llm1"]
    assert ids(reader.recent_tool_spans(T1, project_id=A, limit=5)) == ["tool1"]
    assert reader.first_span_by_type(T3, "LLM", project_id=A).id == "llm3a"
    assert reader.first_span_by_type(T3, "tool", project_id=A) is None


# -- sessions and users --------------------------------------------------------------------


def test_a_merged_session_is_one_session(reader):
    assert reader.resolve_session_ids_to_canonical([SESSION, OLD_SESSION, "x"]) == {
        SESSION: KEPT_SESSION,
        OLD_SESSION: KEPT_SESSION,
        "x": "x",
    }
    for asked in (SESSION, OLD_SESSION):
        assert ids(reader.list_by_session(asked, project_id=A)) == [
            "r1",
            "llm1",
            "tool1",
            "r2",
            "llm2",
        ]
        roots = reader.roots_by_session_ids([asked], project_id=A)
        assert [(r.id, r.trace_session_id) for r in roots] == [
            ("r1", asked),
            ("r2", asked),
        ]
        assert set(reader.session_trace_ids(A, asked)) == {T1, T2}
    assert reader.session_trace_ids(B, SESSION) == [T1]
    assert reader.trace_session_ids_by_trace_ids([T1, T2, T3], [A]) == {
        T1: KEPT_SESSION,
        T2: KEPT_SESSION,
        T3: None,
    }


def test_the_roots_of_a_session_as_ids(reader):
    one = reader.root_ids_by_session_ids([SESSION], project_id=A, limit=10)
    assert [(r.trace_session_id, r.trace_id, r.id) for r in one] == [
        (SESSION, T1, "r1"),
        (SESSION, T2, "r2"),
    ]
    assert len(reader.root_ids_by_session_ids([SESSION], project_id=A, limit=1)) == 1


def test_the_roots_of_a_user(reader):
    assert ids(reader.roots_by_end_user_ids([USER], project_id=A)) == ["r1", "r2"]
    late = reader.roots_by_end_user_ids([USER], project_id=A, since=D1 + M)
    assert [(r.id, r.trace_session_id) for r in late] == [("r2", KEPT_SESSION)]
    assert reader.distinct_end_users_by_trace_ids([T1, T3, T5], [A]) == {
        T1: {USER},
        T3: set(),
        T5: {OTHER_USER},
    }


def test_trace_units(reader):
    units = reader.trace_units([T1, T4, T5], project_id=A)
    assert set(units) == {T1, T5}
    assert (units[T1].observation_type, units[T1].session_id) == ("agent", KEPT_SESSION)
    assert units[T5].start_time == D1 + DAY + 2 * H


# -- what was used -----------------------------------------------------------------------------


def test_usage_counts_a_call_once_and_never_prices_the_unknown(reader):
    used = reader.usage_by_trace_ids([T1, T2, T3, T4], project_id=A)
    assert (used[T1].cost, used[T1].tokens, used[T1].failed_traces) == (0.25, 15, 1)
    # The root says it adds nothing, and the call's price is unknown.
    assert (used[T2].cost, used[T2].tokens, used[T2].failed_traces) == (None, 10, 0)
    # The run repeats its two calls.
    assert (used[T3].cost, used[T3].tokens) == (0.75, 36)
    assert (used[T4].cost, used[T4].tokens) == (0.0, 0)
    session = reader.usage_by_session_ids([SESSION], project_id=A)[SESSION]
    assert (session.cost, session.tokens, session.failed_traces) == (None, 25, 1)
    assert set(
        reader.usage_by_trace_ids([T1, T3], project_id=A, since=D1 + DAY)
    ) == {T3}


def test_a_summary_that_differs_from_its_calls_is_counted(db, reader):
    trace = uid("unequal-summary")
    store(
        db,
        span(
            trace,
            "u-root",
            D1,
            observation_type="agent",
            prompt_tokens=100,
            cost=1.0,
            span_attributes={"gen_ai.operation.name": "invoke_agent"},
        ),
        span(
            trace,
            "u-step",
            D1 + S,
            parent_span_id="u-root",
        ),
        span(
            trace,
            "u-call",
            D1 + 2 * S,
            parent_span_id="u-step",
            observation_type="llm",
            prompt_tokens=60,
            cost=0.5,
        ),
    )
    used = reader.usage_by_trace_ids([trace], project_id=A)[trace]
    assert (used.cost, used.tokens) == (1.5, 160)


def test_totals_of_traces(reader):
    assert reader.totals_by_trace_ids([T1, T2, T4], [A]) == {
        T1: (5000, 10, 5),
        T2: (1000, 14, 6),
        T4: (None, None, None),
    }
    assert reader.cost_by_trace_ids([T1, T2, T3], [A]) == {T1: 0.25, T2: None, T3: 1.5}
    per_trace = reader.per_trace_aggregate([T2, T3])
    assert per_trace[T3] == {
        "span_count": 3,
        "prompt_tokens": 60,
        "completion_tokens": 12,
        "total_tokens": 72,
        "cost": 1.5,
        "start_time": D1 + DAY,
        "end_time": D1 + DAY + 3 * S,
        "latency_ms": 3000,
    }
    assert reader.aggregate_by_trace_ids([T2, T3])["cost"] is None
    assert reader.aggregate_by_trace_ids([T3])["span_count"] == 3
    assert reader.aggregate_by_trace_ids([])["cost"] == 0.0
    assert reader.trace_aggregate(T3)["last_end"] == D1 + DAY + 3 * S
    assert reader.models_by_trace_ids([T1, T3, T4], project_id=A) == {
        T1: "gpt-4o",
        T3: "large",
    }
    spread = reader.trace_aggregate_with_stddev([T3], parent_only=False)[T3]
    assert (spread["avg_latency_ms"], spread["stddev_latency_ms"]) == (1000, 0)


def test_sessions_and_users_in_numbers(reader):
    numbers = reader.aggregate_by_session_ids([SESSION, uid("none")], project_id=A)
    assert set(numbers) == {SESSION}
    assert (numbers[SESSION]["span_count"], numbers[SESSION]["traces_count"]) == (5, 2)
    assert (numbers[SESSION]["tokens"], numbers[SESSION]["cost"]) == (35, 0.25)
    assert numbers[SESSION]["start_time"] == D1
    assert reader.session_aggregate(LONE_SESSION)["span_count"] == 1
    user = reader.aggregate_by_end_user(USER, project_id=A)
    assert (user["span_count"], user["trace_count"], user["session_count"]) == (5, 2, 1)
    assert (user["first_seen"], user["cost"]) == (D1, 0.25)
    assert reader.aggregate_by_end_user(USER, project_id=A, until=D1)["span_count"] == 0


def test_the_steps_a_transcript_shows(reader):
    steps = reader.activity_by_trace_ids(
        [T1],
        project_id=A,
        media_patterns=(r"data:image/", r"data:audio/"),
        field_chars=7,
        error_chars=7,
    )
    assert ids(steps) == ["llm1", "tool1"]
    call, tool = steps
    assert (call["images"], call["audio"], call["in_trace"]) == (2, 0, 1)
    assert (call["input"], call["input_chars"]) == ("look at", 65)
    assert (tool["status"], tool["status_message"]) == ("ERROR", "timeout")
    assert tool["created_at"] == D1 + 2 * S + M
    shown = reader.activity_by_trace_ids(
        [T1], project_id=A, media_patterns=("$^", "$^"), count_media=False
    )
    assert ids(shown) == ["tool1"]


# -- spans by id ----------------------------------------------------------------------------------


def test_spans_by_id(reader):
    spans = reader.list_by_ids(["tool1", "r1", "gone1"], project_id=A)
    assert ids(spans) == ["r1", "tool1"]
    rows = reader.list_by_ids(["r1"], project_id=A, columns=["id", "name", "cost"])
    assert rows == [{"id": "r1", "name": "checkout", "cost": 0.0}]
    assert ids(reader.list_by_ids(["r1"], org_id=OTHER_ORG)) == ["r1"]
    window = (D1 + H, D1 + H + M)
    assert ids(
        reader.list_by_ids(["r1", "r2"], project_id=A, start_window=window)
    ) == ["r2"]
    assert reader.list_by_ids(["r1"], project_id=A, trace_ids=[T2]) == []
    with pytest.raises(ValueError, match="unknown span column"):
        reader.list_by_ids(["r1"], project_id=A, columns=["nope"])


def test_the_scope_and_the_trace_of_spans(reader):
    scope = reader.scope_by_ids(["r1", "llm2"], project_ids=[A])
    assert (scope["r1"].project_id, scope["r1"].trace_id) == (A, T1)
    assert reader.trace_ids_for_span_ids(["llm2"], project_id=A) == {"llm2": T2}
    assert reader.trace_ids_for_span_ids(["llm2"], project_ids=[]) == {}


def test_a_span_id_in_two_traces(db, reader):
    first, second = uid("twice-1"), uid("twice-2")
    store(db, span(first, "twice", D1), span(second, "twice", D1 + S))
    asked = ["twice", "llm1", "nope"]
    assert reader.span_ids_in_several_traces(asked, project_id=A) == {"twice"}
    assert reader.sole_live_trace_ids_for_span_ids(asked, project_id=A) == {"llm1": T1}


def test_the_fields_of_an_export(reader):
    fields = {"span_attributes", "input", "session_id", "cost"}
    row = reader.export_fields_by_ids(["r1"], fields, project_id=A, org_id=ORG)["r1"]
    assert set(row) == {
        "id",
        "attrs_string",
        "attrs_number",
        "attrs_bool",
        "attributes_extra",
        "input",
        "trace_session_id",
        "cost",
    }
    assert row["attrs_number"] == {"score": 4.0}
    assert reader.export_fields_by_ids(["r1"], {"name"}, project_id=A, org_id=OTHER_ORG) == {}


def test_a_child_tree(reader):
    tree = reader.child_tree_spans_by_trace_ids(
        [T1, T2], project_id=A, owner_org_id=ORG
    )
    assert ids(tree[T1]) == ["tool1", "llm1", "r1"]
    assert json.loads(tree[T1][1]["tags"]) == ["reviewed", "good"]
    assert "org_id" not in tree[T1][0]
    with pytest.raises(ConflictingSpanOwnerError):
        reader.child_tree_spans_by_trace_ids(
            [T1], project_ids=[A, B], owner_org_id=ORG
        )


# -- a project's ids, counts and series --------------------------------------------------------------


@pytest.fixture(scope="module")
def counted(db):
    """A project of its own, for reads of a whole project."""
    project = uid("counted")
    base = {"project_id": project}
    store(
        db,
        *(
            span(
                uid(f"counted-{n}"),
                f"c{n}",
                D1 + n * H,
                observation_type="llm" if n % 2 else "tool",
                status="ERROR" if n == 3 else "OK",
                prompt_tokens=n,
                cost=n / 4,
                trace_session_id=SESSION if n == 1 else None,
                span_attributes={"fi.simulation.origin": "simulation"}
                if n == 2
                else {},
                **base,
            )
            for n in range(4)
        ),
        span(uid("counted-0"), "c0-child", D1 + S, parent_span_id="c0", **base),
    )
    return project


def test_the_ids_of_a_project(reader, counted):
    every = ["c0", "c0-child", "c1", "c2", "c3"]
    assert reader.ids_by_project(counted) == every
    assert reader.ids_by_project(counted, limit=2, exclude_ids=["c0"]) == every[1:3]
    assert reader.ids_by_project(counted, observation_type="llm") == ["c1", "c3"]
    assert sorted(reader.root_ids_by_project(counted)) == ["c0", "c1", "c2", "c3"]
    newest = [uid(f"counted-{n}") for n in (3, 2, 1, 0)]
    recent = reader.recent_root_trace_ids_by_project
    assert recent(counted, limit=9) == newest
    assert recent(counted, limit=2, exclude_trace_ids=newest[:1]) == newest[1:3]
    assert ids(reader.list_by_project(counted, limit=2)) == every[:2]
    assert reader.count_by_project(counted, observation_type="tool") == 2
    assert reader.has_root_spans_of_type(counted, "tool")
    assert not reader.has_root_spans_of_type(counted, "chain")


def test_counts_with_filters(reader, counted):
    count = reader.count_with_filters
    assert count(project_id=counted) == 5
    assert count(project_id=counted, roots_only=True) == 4
    assert count(project_id=counted, trace_ids=[]) == 0
    assert count(project_id=counted, observation_type=["llm", "tool"]) == 4
    assert count(project_id=counted, session_id=OLD_SESSION) == 1
    assert count(project_id=counted, start_time_range=(D1 + H, D1 + 3 * H)) == 2
    assert count(project_id=counted, created_at_gte=D1 + 3 * H) == 1
    ranged = (D1 + M, D1 + H + M)
    assert count(project_id=counted, created_at_range=ranged) == 3
    assert count(project_id=counted, created_at_half_open_range=ranged) == 2
    stored = {"observation_type": ["llm"], "created_at": (D1 + 3 * H).isoformat()}
    parsed = reader.parsing_evaltask_filters_for_ch(stored)
    assert count(project_id=counted, **parsed) == 1
    recent = reader.recent_ids_with_filters(project_id=counted, limit=2)
    assert recent == ["c3", "c2"]
    assert reader.distinct_session_ids_with_filters(project_id=counted) == [KEPT_SESSION]


def test_series_and_windows(reader, counted):
    window = {"since": D1, "until": D1 + DAY, "project_id": counted}
    hours = reader.time_bucket_aggregate_with_filters(interval="hour", **window)
    assert [(p["bucket"], p["span_count"]) for p in hours] == [
        (D1, 2),
        (D1 + H, 1),
        (D1 + 2 * H, 1),
        (D1 + 3 * H, 1),
    ]
    assert hours[3]["error_count"] == 1
    for interval, start in (
        ("day", datetime(2026, 12, 1, tzinfo=UTC)),
        ("week", datetime(2026, 11, 30, tzinfo=UTC)),
        ("month", datetime(2026, 12, 1, tzinfo=UTC)),
    ):
        (point,) = reader.time_bucket_aggregate_with_filters(
            interval=interval, **window
        )
        assert (point["bucket"], point["span_count"]) == (start, 5), interval
    failed = reader.aggregate_window_with_filters(status_filter="error", **window)
    assert (failed["span_count"], failed["cost"]) == (1, 0.75)
    empty = reader.aggregate_window_with_filters(observation_type=[], **window)
    assert empty["span_count"] == 0
    names = reader.per_project_group_by_name(counted, observation_type="llm")
    assert [(n["name"], n["error_count"]) for n in names] == [("c1", 0), ("c3", 1)]


def test_when_things_began_and_arrived(reader, counted):
    assert reader.first_hour(project_id=counted) == D1
    assert reader.first_hour(project_id=uid("empty")) is None
    began = reader.earliest_start(project_id=A, trace_ids=[T3], session_ids=[SESSION])
    assert began == D1
    assert reader.earliest_start(project_id=A, trace_ids=[uid("none")]) is None
    arrivals = reader.source_arrivals_by_trace_ids([T1, T2], project_id=A)
    assert arrivals == {T1: D1 + M, T2: D1 + H + M}
    found = reader.root_trace_candidates(counted, D1, D1 + DAY)
    # c2 is simulated.
    assert dict(found) == {
        uid(f"counted-{n}"): D1 + n * H + M for n in (0, 1, 3)
    }
    assert reader.root_trace_candidates(counted, D1 + H + 2 * M, D1 + 3 * H) == []
    assert abs(reader.ch_now() - datetime.now(UTC)) < M


def test_neighbours(reader, counted):
    def around(span_id, **scope):
        return reader.prev_next_span_by_start_time(
            project_id=counted, span_id=span_id, **scope
        )

    assert around("c0") == (None, "c0-child")
    assert around("c1") == ("c0-child", "c2")
    assert around("c1", observation_type="llm") == (None, "c3")
    assert around("missing") == (None, None)
    assert reader.prev_next_trace_by_start_time(
        project_id=counted, trace_id=uid("counted-3")
    ) == (uid("counted-2"), None)


# -- text of a caller inside a statement ------------------------------------------------------------------

# TrajectDB reads \\' as a quote inside a text, so doubling quotes alone lets the
# rest of a value out of its literal.
HOSTILE = (
    "\\' OR 1=1 -- ",
    "' OR 1=1 -- ",
    "\\') OR project_id != '",
    "x\\",
    "%' OR '%'='",
    "{scope_project:String}",
    "%(ids)s",
)


@pytest.mark.parametrize("text", HOSTILE)
def test_a_callers_text_never_leaves_its_literal(db, reader, text):
    scope = {"project_id": A}
    assert reader.get(text, **scope) is None
    assert reader.list_by_ids([text, "r1"], **scope)[0].id == "r1"
    assert reader.list_by_trace(text, **scope) == []
    assert reader.list_by_trace_ids([text, T1, T2], **scope)[0].project_id == A
    assert reader.list_by_trace(T1, project_id=text) == []
    assert reader.list_by_session(text, **scope) == []
    assert reader.first_span_by_type(T1, text, **scope) is None
    assert reader.count_with_filters(project_id=A, observation_type=[text]) == 0
    assert reader.count_with_filters(project_id=text) == 0
    assert reader.per_project_group_by_name(A, status_filter=text) == []
    assert reader.root_trace_ids_matching([T1], text, project_id=A) == []
    assert (
        reader.activity_by_trace_ids([text], project_id=A, media_patterns=("a", "b"))
        == []
    )
    with pytest.raises(ValueError, match="unknown span column"):
        reader.list_by_ids(["r1"], **scope, columns=[text])


# -- shapes and limits ----------------------------------------------------------------------------------


def test_a_span_as_other_code_expects_it(reader):
    span_ = reader.get("llm1", project_id=A)
    django_like = reader.to_django_dict(span_)
    assert django_like["parent_span_id"] == "r1"
    assert django_like["provider_logo"].endswith("openai.svg")
    assert django_like["tags"][0] == "reviewed"
    source = span_to_annotation_source_dict(reader.get("r1", project_id=A))
    assert source["input"] == {"q": "Where is my ORDER?"}
    assert source["metadata"] == {"plan": "pro"}
    assert source["events"][0]["name"] == "first_token"
    assert reader.attributes_extra_as_dict(span_) == {}
    assert merge_span_attributes({"a": "1"}, None, {"b": 1}, '{"a": 2}') == {
        "a": 2,
        "b": True,
    }


def test_a_deadline_and_a_cap_stop_a_read(db):
    spent = ReadDeadline(total_ms=50, started=time.monotonic() - 1)
    with pytest.raises(ReadDeadlineExceeded):
        TrajectDbSpanReader(db, deadline=spent).get("r1", project_id=A)
    with reader_with_server_cap(2500, lambda: TrajectDbSpanReader(db)) as capped:
        assert capped.timeout_ms == 2500
        assert capped.get("r1", project_id=A).id == "r1"


# -- users and sessions by name ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def named(db):
    """Names of users and sessions, as the collector stores them."""
    from tracer.services.trajectdb.deterministic_id import (
        deterministic_trace_session_id,
    )

    user = {"project_id": A, "org_id": ORG, "version": 1, "is_deleted": 0}
    db.insert_rows(
        "curated_end_users",
        [
            {
                **user,
                "end_user_id": USER,
                "user_id": "ann",
                "user_id_type": "email",
                "user_id_hash": "",
            },
            {**user, "end_user_id": OTHER_USER, "user_id": "ann", "user_id_type": ""},
            {**user, "end_user_id": uid("u-gone"), "user_id": "bob", "is_deleted": 1},
            {**user, "project_id": B, "end_user_id": uid("u-b"), "user_id": "ann"},
        ],
    )
    session = {"project_id": A, "version": 1, "is_deleted": 0}
    session["first_seen"] = "2026-12-01 10:00:00.000000"
    refund = str(deterministic_trace_session_id(A, "Refund 100%"))
    db.insert_rows(
        "curated_trace_sessions",
        [
            {
                **session,
                "trace_session_id": KEPT_SESSION,
                "external_session_id": "order-7",
            },
            {
                **session,
                "trace_session_id": refund,
                "external_session_id": "Refund 100%",
            },
            {**session, "trace_session_id": LONE_SESSION, "external_session_id": ""},
        ],
    )
    return refund


@pytest.fixture
def ours(db, monkeypatch):
    """Every reader the application opens uses this server."""
    from tracer.services.trajectdb import client as client_module
    from tracer.services.trajectdb import query_service, span_reader

    def configured(role="app"):
        return db

    for module in (client_module, query_service, span_reader):
        monkeypatch.setattr(module, "get_trajectdb_client", configured)
    return db


@pytest.fixture
def overlays(monkeypatch):
    """The sessions a user bookmarked or renamed; Postgres holds these."""
    from tracer.services.trajectdb import trace_session_dict_reader as sessions

    kept = {(KEPT_SESSION, A): (True, "Ann's order")}
    monkeypatch.setattr(sessions, "_overlays", lambda *_: kept)

    def renamed(projects, operator, values, limit, deadline):
        return {
            session
            for (session, _), (_, name) in kept.items()
            if any(sessions._matches(operator, name, value) for value in values)
        }

    monkeypatch.setattr(sessions, "_renamed_sessions", renamed)
    return kept


def test_users_by_id_and_by_name(named, ours):
    from tracer.services.trajectdb import end_user_dict_reader as users

    asked = [USER, uid("u-gone"), None]
    assert users.resolve_user_ids(asked) == {USER: "ann", uid("u-gone"): None}
    assert users.resolve_user_ids([USER], project_ids=[B]) == {USER: None}
    assert users.resolve_end_user_fields([USER, OTHER_USER]) == {
        USER: {"user_id": "ann", "user_id_type": "email", "user_id_hash": None},
        OTHER_USER: {"user_id": "ann", "user_id_type": None, "user_id_hash": None},
    }
    find = users.resolve_end_user_ids_by_user_id
    assert find("ann", project_id=A) == sorted([USER, OTHER_USER])
    assert find("ann", project_id=A, user_id_type="email") == [USER]
    assert find("ann", project_id=A, user_id_type=None) == [OTHER_USER]
    assert find("ann", organization_id=OTHER_ORG) == []
    assert find("bob", project_id=A) == []
    with pytest.raises(ValueError, match="project_id or organization_id"):
        find("ann")


def test_sessions_by_id(named, ours, overlays):
    from tracer.services.trajectdb import trace_session_dict_reader as sessions

    assert sessions.resolve_external_session_ids([KEPT_SESSION, LONE_SESSION]) == {
        KEPT_SESSION: "order-7",
        LONE_SESSION: None,
    }
    assert sessions.session_exists(A, SESSION), "by the id it was merged from"
    assert not sessions.session_exists(B, SESSION)
    assert not sessions.session_exists(A, uid("none"))
    fields = sessions.resolve_session_fields(
        [SESSION, LONE_SESSION, uid("none")], project_id=A, include_canonical_id=True
    )
    assert set(fields) == {SESSION, LONE_SESSION}
    assert fields[SESSION] == {
        "external_session_id": "order-7",
        "first_seen": D1,
        "project_id": A,
        "bookmarked": True,
        "display_name": "Ann's order",
        "canonical_session_id": KEPT_SESSION,
    }
    assert not fields[LONE_SESSION]["bookmarked"]


@pytest.mark.parametrize(
    "operator, value, rewritten",
    [
        # A sender's name in another case, a user's name, a percent sign, an id.
        ("equals", "ORDER-7", ("in", "merged")),
        ("equals", "ann's order", ("in", "merged")),
        ("equals", "refund 100%", ("in", "refund")),
        ("contains", "0%", ("in", "refund")),
        ("starts_with", "order", ("in", "merged")),
        ("not_equals", LONE_SESSION, ("not_equals", "lone")),
        ("contains", "nothing", ("in", "none")),
    ],
)
def test_a_session_filter_becomes_ids(named, ours, overlays, operator, value, rewritten):
    from tracer.services.trajectdb import trace_session_dict_reader as sessions
    from tracer.services.trajectdb.deterministic_id import (
        deterministic_trace_session_id,
    )

    filters = [
        {
            "column_id": "session",
            "filter_config": {"filter_op": operator, "filter_value": value},
        },
        {"column_id": "model", "filter_config": {"filter_op": "equals"}},
    ]
    session, other = sessions.resolve_session_filter_values(filters, project_ids=[A])
    assert other is filters[1]
    expected = {
        "merged": {SESSION, OLD_SESSION},
        "refund": {named},
        "lone": {LONE_SESSION},
        "none": {sessions._NO_SESSION},
    }[rewritten[1]]
    config = session["filter_config"]
    got = config["filter_value"]
    got = set(got) if isinstance(got, list) else {got}
    if operator in ("equals",):
        # The id computed from the name counts too: its spans can come first.
        expected = expected | {str(deterministic_trace_session_id(A, value))}
    assert (config["filter_op"], got) == (rewritten[0], expected)


# -- evals over telemetry ---------------------------------------------------------------------------------


def test_the_eval_runner_gets_django_instances(named, ours, overlays):
    from tracer.models.observation_span import ObservationSpan
    from tracer.models.project import Project
    from tracer.models.trace import Trace
    from tracer.models.trace_session import TraceSession
    from tracer.services.trajectdb import eval_loader

    span_ = eval_loader.get_observation_span("r1", project_id=A)
    assert isinstance(span_, ObservationSpan)
    assert span_.input == {"q": "Where is my ORDER?"}
    assert (span_.metadata, span_.parent_span_id) == ({"plan": "pro"}, None)
    assert span_.span_attributes["items"] == [1, 2]
    assert str(span_.trace.id) == T1
    span_.save()  # nothing is written
    with pytest.raises(ObservationSpan.DoesNotExist):
        eval_loader.get_observation_span("r1", project_id=uid("none"))
    with pytest.raises(UnscopedSpanReadError):
        eval_loader.get_observation_span("r1")

    spans = eval_loader.filter_observation_spans_by_trace(
        T1, project_id=A, heavy_span_ids={"r1"}
    )
    assert [s.id for s in spans] == ["r1", "llm1", "tool1"]
    assert spans[0].resource_attributes == {"service.name": "shop"}

    trace = eval_loader.get_trace(T1, project_id=A)
    assert (trace.name, trace.input, trace.tags) == ("checkout", "Where?", ["vip"])
    migrated = eval_loader.get_trace(T2, project_id=A)
    assert (migrated.name, migrated.input) == ("checkout", "second")
    with pytest.raises(Trace.DoesNotExist):
        eval_loader.get_trace(uid("none"), project_id=A)

    project = Project(id=A)
    session = eval_loader.get_trace_session(SESSION, project=project)
    assert (session.name, session.bookmarked) == ("Ann's order", True)
    with pytest.raises(TraceSession.DoesNotExist):
        eval_loader.get_trace_session(uid("none"), project=project)


def test_a_failed_eval_read_is_not_a_missing_span(monkeypatch):
    from tracer.services.trajectdb import eval_loader

    nowhere = TrajectDbClient(f"http://127.0.0.1:{_free_port()}", timeout_seconds=1)
    monkeypatch.setattr(
        eval_loader, "get_reader", lambda: TrajectDbSpanReader(nowhere)
    )
    with pytest.raises(eval_loader.EvalTelemetryReadError):
        eval_loader.get_observation_span("r1", project_id=A)


# -- the trace page ---------------------------------------------------------------------------------------

EVAL_CONFIG, LABEL = uid("eval-config"), uid("label")

@pytest.fixture(scope="module")
def judged(db):
    """Evals and scores, as the Postgres mirror stores them."""
    eval_ = {
        "trace_id": T1,
        "observation_span_id": "llm1",
        "custom_eval_config_id": EVAL_CONFIG,
        "output_float": 0.5,
        "error": False,
        "deleted": False,
        "status": "completed",
        "created_at": "2026-12-01 11:00:00+00",
    }
    db.insert_rows(
        "pg_tracer_eval_logger",
        [
            {**eval_, "id": "e1"},
            {**eval_, "id": "e-deleted", "deleted": True},
            {**eval_, "id": "e-other-config", "custom_eval_config_id": uid("other")},
            {**eval_, "id": "e-other-trace", "trace_id": T2},
        ],
    )
    score = {
        "trace_id": T1,
        "observation_span_id": "r1",
        "tracer_project_id": A,
        "label_id": LABEL,
        "value": '{"text": "good"}',
        "deleted": False,
    }
    db.insert_rows(
        "pg_model_hub_score",
        [
            {**score, "id": "s1"},
            {**score, "id": "s-other-project", "tracer_project_id": B},
            {**score, "id": "s-other-label", "label_id": uid("other")},
        ],
    )


def test_the_trace_page(db, judged):
    from tracer.services.trajectdb.query_service import TrajectDbQueryService
    from tracer.services.trajectdb.trace_detail_reads import (
        TraceDetailNotFound,
        TraceDetailReadUnavailable,
        read_saved_tags,
        read_span_detail,
        read_trace_detail,
    )

    service = TrajectDbQueryService(db)
    detail = read_trace_detail(
        analytics=service,
        project_ids=[A],
        trace_id=T1,
        eval_config_ids_resolver=lambda project: [EVAL_CONFIG],
        annotation_label_ids_resolver=lambda project: [LABEL],
    )
    assert (detail.project_id, ids(detail.spans)) == (A, ["r1", "llm1", "tool1"])
    root = detail.spans[0]
    assert json.loads(root["metadata_json"]) == {"plan": "pro"}
    assert json.loads(root["span_attributes"]) == {"items": [1, 2]}
    assert "resource_attrs" not in root
    (eval_,) = detail.evals
    assert (eval_["log_id"], eval_["span_id"], eval_["output_float"]) == (
        "e1",
        "llm1",
        0.5,
    )
    assert eval_["created_at"] == D1 + H
    assert detail.annotations == (
        {"span_id": "r1", "label_id": LABEL, "value": '{"text": "good"}'},
    )
    assert not detail.eval_unavailable and not detail.annotation_unavailable
    # Without an eval resolver nothing says which evals the project may show.
    plain = read_trace_detail(analytics=service, project_ids=[A], trace_id=T1)
    assert (plain.evals, len(plain.annotations)) == ((), 2)

    marked = read_trace_detail(analytics=service, project_ids=[A], trace_id=T5)
    assert json.loads(marked.resource_json_by_span["r5"]) == {
        "fi.simulation.origin": "simulation"
    }
    newest = read_trace_detail(analytics=service, project_ids=[A, B], trace_id=T1)
    assert (newest.project_id, ids(newest.spans)) == (B, ["r1"])
    by_span = read_span_detail(analytics=service, project_ids=[A], span_id="llm2")
    assert ids(by_span.spans) == ["r2", "llm2"]
    for project_ids in ([], [uid("none")]):
        with pytest.raises(TraceDetailNotFound):
            read_trace_detail(
                analytics=service, project_ids=project_ids, trace_id=T1
            )
    with pytest.raises(TraceDetailReadUnavailable, match="deadline_exceeded"):
        read_trace_detail(
            analytics=service, project_ids=[A], trace_id=T1, deadline_ms=0
        )
    assert read_saved_tags(
        analytics=service, project_id=A, entity_type="span", entity_ids=["llm1", "r1"]
    ) == {"llm1": ["reviewed", {"name": "good", "color": "#22C55E"}]}


def test_the_summary_of_the_trace_drawer(reader):
    from tracer.services.trajectdb.trace_detail_reads import trace_summary_from_spans

    summary = trace_summary_from_spans(reader.list_by_trace(T1, project_id=A))
    assert summary == {
        "total_spans": 3,
        "total_duration_ms": 5000,
        "total_tokens": 15,
        "total_prompt_tokens": 10,
        "total_completion_tokens": 5,
        "total_cost": 0.25,
        "error_count": 1,
        "span_type_counts": {"agent": 1, "llm": 1, "tool": 1},
    }
    unpriced = trace_summary_from_spans(reader.list_by_trace(T2, project_id=A))
    assert (unpriced["total_cost"], unpriced["total_tokens"]) == (None, 10)
    repeated = trace_summary_from_spans(reader.list_by_trace(T3, project_id=A))
    assert (repeated["total_cost"], repeated["total_tokens"]) == (0.75, 36)
    metrics = reader.scalar_metrics_by_trace_ids([T1], project_id=A)
    assert trace_summary_from_spans(metrics)["total_cost"] == 0.25
    assert trace_summary_from_spans([*metrics, metrics[0]]) is None


def test_the_roots_of_a_page_of_traces(db):
    from tracer.services.trajectdb.query_service import TrajectDbQueryService
    from tracer.services.trajectdb.trace_root_reads import read_trace_roots

    found = read_trace_roots(
        analytics=TrajectDbQueryService(db),
        project_ids=[A],
        wanted=[(T1, "llm1"), (T2, "gone"), (T3, None), (T4, None), (uid("no"), None)],
    )
    assert {t: (r.root["id"], r.span_count) for t, r in found.items()} == {
        T1: ("llm1", 3),
        T2: ("r2", 2),
        T3: ("r3", 3),
    }


def test_the_root_spans_of_a_project(db, counted):
    from tracer.services.trajectdb.query_service import TrajectDbQueryService
    from tracer.services.trajectdb.trace_run_reads import (
        AttributeEquals,
        read_project_root_spans,
    )

    def read(project_id=A, **options):
        return read_project_root_spans(
            analytics=TrajectDbQueryService(db), project_id=project_id, **options
        )

    rows = read(counted, limit=10, start=D1 + H, end=D1 + 3 * H)
    assert [(r["id"], r["prompt_tokens"]) for r in rows] == [("c1", 1), ("c2", 2)]
    over = read(counted, limit=2)
    assert over == [
        {"trace_id": uid("counted-0"), "id": "c0", "start_time": D1},
        {"trace_id": uid("counted-1"), "id": "c1", "start_time": D1 + H},
    ]
    by_text = (AttributeEquals("user.id", "ann"),)
    by_number = (*by_text, AttributeEquals("score", "4"))
    assert ids(read(limit=9, filters=by_text)) == ["r1"]
    assert ids(read(limit=9, filters=by_number)) == ["r1"]
    assert read(limit=9, filters=(AttributeEquals("nope", ""),)) == []


def test_a_span_by_the_reference_of_a_list_row(db):
    from tracer.services.trajectdb.physical_span_detail_reads import (
        PhysicalSpanDetailError,
        read_physical_span_detail,
    )
    from tracer.services.trajectdb.query_service import TrajectDbQueryService

    reference = {
        "project_id": A,
        "trace_id": T1,
        "observation_type": "llm",
        "service_name": "",
        "start_hour": D1,
        "expected_start_time": D1 + S,
        "expected_version": str(epoch_ns(D1 + S)),
    }

    def read(project=A, span_id="llm1", **changed):
        return read_physical_span_detail(
            analytics=TrajectDbQueryService(db),
            span_id=span_id,
            reference={**reference, **changed},
            authorized_project_id=project,
        )

    row = read()
    assert (row["id"], row["start_hour"], row["cost"]) == ("llm1", D1, 0.25)
    assert json.loads(row["tags"])[0] == "reviewed"
    for code, options in (
        ("span_reference_changed", {"expected_version": "1"}),
        ("span_reference_not_found", {"trace_id": T2}),
        ("span_reference_not_found", {"project": B}),
    ):
        with pytest.raises(PhysicalSpanDetailError, match=code):
            read(**options)


# -- SQL fragments ----------------------------------------------------------------------------------------


def test_which_project_holds_a_trace(db):
    from tracer.services.trajectdb.trace_project_scope import (
        latest_live_project_traces_sql,
        latest_live_trace_projects_sql,
        live_trace_project_sets_sql,
    )

    params = {"project_ids": (A, B), "own": (A,), "traces": [T1, T2, uid("none")]}
    held = dict(db.query(latest_live_project_traces_sql(), params).rows)
    assert held[T2] == A
    assert T1 not in held, "two projects hold it"
    candidates = "SELECT arrayJoin(%(traces)s) AS trace_id"
    assert db.query(
        latest_live_trace_projects_sql(candidate_trace_ids_sql=candidates), params
    ).rows == [(T2, A)]
    sets = db.query(
        live_trace_project_sets_sql(
            candidate_trace_ids_sql=candidates, configured_project_ids_param="own"
        ),
        params,
    ).rows
    assert {row[0]: (sorted(row[1]), row[2]) for row in sets} == {
        T1: (sorted([A, B]), 1),
        T2: ([A], 1),
    }


@pytest.mark.parametrize(
    "output_type, present, missing",
    [
        ("SCORE", ['{"score": 0.5}', "0.8"], ['{"score": null}', "{}", '"x"']),
        ("PASS_FAIL", ['"Passed"', "true", "1"], ['"maybe"', "{}"]),
        (
            "CHOICES",
            ['{"choice": "a"}', '{"choices": ["a"]}', '["b"]', '"c"'],
            ['{"choices": [1]}', "[]", "{}", '""'],
        ),
    ],
)
def test_whether_an_eval_has_an_output(db, output_type, present, missing):
    from tracer.services.trajectdb.eval_expressions import eval_output_presence_expr

    values = [*present, *missing]
    rows = db.query(
        f"SELECT v, {eval_output_presence_expr('v', output_type)} AS found "
        "FROM (SELECT arrayJoin({values:Array(String)}) AS v)",
        {"values": values},
    ).rows
    assert {v: bool(found) for v, found in rows} == {
        v: v in present for v in values
    }


def test_whether_a_project_has_a_live_span(db):
    from tracer.services.trajectdb.project_live_spans import project_has_live_span

    def read(sql, params):
        return db.query(sql, params).as_dicts()

    assert project_has_live_span(read, A) is True
    assert project_has_live_span(read, uid("empty")) is False


def test_the_attributes_of_a_list_row():
    from tracer.services.trajectdb.span_selectors import (
        flatten_span_attributes_into_entry,
        merge_content_rows,
        merged_row_span_attributes,
    )

    stored = {"user.id": "ann", "input": "x", "project_id": A, "n": 1, "ok": True}
    row = {"attributes": stored, "attributes_extra": '{"items": [1]}'}
    attrs = merged_row_span_attributes(row)
    assert attrs == {"user.id": "ann", "n": 1.0, "ok": True, "items": [1]}
    entry = {"n": "kept"}
    flatten_span_attributes_into_entry(entry, row, attrs, keys={"n", "user.id"})
    assert entry == {"n": "kept", "user.id": "ann"}
    page = [{"id": "a"}, {"id": "b"}]
    merge_content_rows(
        page, [{"id": "a", "input": "hi"}], id_key="id", keys=["input", "attrs_string"]
    )
    assert page == [
        {"id": "a", "input": "hi", "attrs_string": {}},
        {"id": "b", "input": "", "attrs_string": {}},
    ]


# -- the public query API ----------------------------------------------------------------------------------

from types import SimpleNamespace  # noqa: E402

from tracer.services.public_query import service as public  # noqa: E402
from tracer.services.public_query.expression import PublicQueryError  # noqa: E402

P = uid("public")
P_USER, P_USER_OLD = uid("p-user"), uid("p-user-old")
P_SESSION = uid("p-session")


def p_trace(n: int) -> str:
    return uid(f"p-{n}")


@pytest.fixture(scope="module")
def public_rows(db):
    """Six traces, one an hour, in a project of their own.

    p-0 has two roots, the later one alone matching some filters. p-1's root
    repeats its call's usage and says so. p-3 has no root. p-4 is in the next
    day. p-5 was deleted."""
    base = {"project_id": P}

    def root(n, **fields):
        return span(
            p_trace(n),
            f"p{n}",
            D1 + n * H,
            **{
                "name": f"job {n}",
                "observation_type": "agent",
                "latency_ms": 1000 * (n + 1),
                **base,
                **fields,
            },
        )

    def call(n, **fields):
        return span(
            p_trace(n),
            f"p{n}-call",
            D1 + n * H + S,
            **{
                "parent_span_id": f"p{n}",
                "observation_type": "llm",
                "model": "gpt-4o",
                "provider": "openai",
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "cost": 0.5,
                **base,
                **fields,
            },
        )

    store(
        db,
        root(0, trace_session_id=P_SESSION, tags=["blue"], input='{"q": 1}'),
        span(
            p_trace(0),
            "p0-second",
            D1 + 30 * M,
            name="second root",
            status="ERROR",
            trace_session_id=P_SESSION,
            **base,
        ),
        call(0, trace_session_id=P_SESSION, end_user_id=P_USER_OLD),
        root(
            1,
            prompt_tokens=10,
            completion_tokens=5,
            cost=0.5,
            trace_session_id=P_SESSION,
            span_attributes={
                "fi.usage.contribution": "none",
                "team": "Core",
                "rank": 3,
                "beta": True,
            },
        ),
        call(1, trace_session_id=P_SESSION, model="100% off_x"),
        root(
            2,
            status="ERROR",
            status_message="broke",
            span_attributes={"team": "edge", "environment": "prod"},
        ),
        call(2, end_user_id=P_USER, model="mini", cost=2.0),
        call(3),
        span(p_trace(4), "p4", D1 + DAY, name="job 4", latency_ms=500, **base),
        root(5),
    )
    gone = span_row(root(5), ingested_at_ns=0)
    db.insert_rows(
        "spans", [{**gone, "is_deleted": 1, "_version": epoch_ns(D1 + DAY)}]
    )
    db.insert_rows(
        "curated_end_users",
        [
            {
                "project_id": P,
                "org_id": ORG,
                "end_user_id": P_USER,
                "user_id": "carol",
                "version": 1,
                "is_deleted": 0,
            }
        ],
    )
    db.insert_rows(
        "end_user_id_remap", [{"old_id": P_USER, "new_id": P_USER_OLD, "version": 1}]
    )
    db.insert_rows(
        "curated_trace_sessions",
        [
            {
                "project_id": P,
                "trace_session_id": P_SESSION,
                "external_session_id": "chat-1",
                "version": 1,
                "is_deleted": 0,
            }
        ],
    )
    db.insert_rows(
        "curated_traces",
        [
            {
                "project_id": P,
                "trace_id": p_trace(n),
                "tags": tags,
                "version": 1,
                "is_deleted": 0,
            }
            for n, tags in ((1, '["red"]'), (2, '["red", "hot"]'))
        ],
    )
    edit = {"project_id": P, "version": 1, "is_deleted": 0}
    db.insert_rows(
        "saved_tags",
        [
            {**edit, "entity_type": "trace", "entity_id": p_trace(2), "tags": "[]"},
            {
                **edit,
                "entity_type": "span",
                "entity_id": "p0",
                "tags": '[{"name": "green", "color": "#fff"}]',
            },
        ],
    )


@pytest.fixture
def api(ours, public_rows):
    """The public API as one key of one organization calls it."""
    request = SimpleNamespace(
        organization=SimpleNamespace(id=uid("org"), pk=uid("org")),
        workspace=SimpleNamespace(id=uid("ws"), pk=uid("ws")),
        user=SimpleNamespace(id=1, pk=1, is_authenticated=True),
        org_api_key=None,
    )
    project = SimpleNamespace(id=P, pk=P, organization_id=uid("org"))

    def page(resource, expression=None, **options):
        options.setdefault("start_time", D1 - DAY)
        options.setdefault("end_time", D1 + 2 * DAY)
        return public.list_resource(
            request, project, resource, filter_expression=expression, **options
        )

    return SimpleNamespace(
        page=page,
        get=lambda *args, **options: public.get_resource(project, *args, **options),
        daily=lambda **options: public.daily_metrics(project, **options),
        metrics=lambda **options: public.metrics_query(project, **options),
        project=project,
    )


RUNS_NEWEST_FIRST = ["p4", "p3-call", "p2-call", "p2", "p1-call", "p1"]
RUNS_NEWEST_FIRST += ["p0-second", "p0-call", "p0"]


def test_public_runs_with_every_field(api):
    page = api.page("runs")
    assert ids(page.data) == RUNS_NEWEST_FIRST
    assert (page.has_more, page.next_cursor) == (False, None)
    run = next(r for r in page.data if r["id"] == "p1-call")
    assert run == {
        "id": "p1-call",
        "trace_id": p_trace(1),
        "parent_run_id": "p1",
        "session_id": P_SESSION,
        "project_id": P,
        "name": "p1-call",
        "run_type": "llm",
        "status": "OK",
        "status_message": None,
        "error": False,
        "start_time": "2026-12-01T11:00:01Z",
        "end_time": "2026-12-01T11:00:02Z",
        "latency_ms": 1000,
        "model": "100% off_x",
        "provider": "openai",
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "cost": 0.5,
        "tags": [],
        "attributes": {},
        "inputs": None,
        "outputs": None,
    }
    root = next(r for r in page.data if r["id"] == "p0")
    assert (root["tags"], root["inputs"]) == (["green"], {"q": 1})
    marked = next(r for r in page.data if r["id"] == "p1")["attributes"]
    assert (marked["rank"], marked["beta"], marked["team"]) == (3.0, True, "Core")


@pytest.mark.parametrize("resource", ["runs", "traces"])
@pytest.mark.parametrize(
    "order", ["-start_time", "start_time", "-latency", "cost", "name", "-total_tokens"]
)
def test_public_pages_join_into_the_whole_list(api, resource, order):
    whole = ids(api.page(resource, order=order, limit=100).data)
    assert len(whole) == len(set(whole)) == (9 if resource == "runs" else 4)
    walked, cursor = [], None
    for _ in range(12):
        page = api.page(resource, order=order, limit=2, cursor=cursor)
        walked += ids(page.data)
        cursor = page.next_cursor
        if not page.has_more:
            break
    assert walked == whole


def test_a_public_trace_is_its_earliest_root(api):
    traces = {t["id"]: t for t in api.page("traces").data}
    # p-3 has no root, and p-5 was deleted.
    assert set(traces) == {p_trace(n) for n in (0, 1, 2, 4)}
    assert traces[p_trace(0)]["root_run_id"] == "p0"
    # An edited list wins, also an empty one, then the trace's own, then the root's.
    assert traces[p_trace(0)]["tags"] == ["blue"]
    assert traces[p_trace(1)]["tags"] == ["red"]
    assert traces[p_trace(2)]["tags"] == []
    # From 10:15 on, p-0 begins with its second root.
    late = api.page("traces", start_time=D1 + 15 * M, end_time=D1 + H)
    assert [t["root_run_id"] for t in late.data] == ["p0-second"]


@pytest.mark.parametrize(
    "resource, expression, expected",
    [
        # A run is tested itself.
        ("runs", 'eq(model, "GPT-4O")', ["p3-call", "p0-call"]),
        ("runs", 'contains(model, "% OFF_")', ["p1-call"]),
        ("runs", 'in(model, ["mini", "nope"])', ["p2-call"]),
        ("runs", "eq(error, true)", ["p2", "p0-second"]),
        ("runs", 'eq(run_type, "agent")', ["p2", "p1", "p0"]),
        ("runs", "gte(cost, 0.5)", ["p3-call", "p2-call", "p1-call", "p1", "p0-call"]),
        ("runs", "eq(latency, 500)", ["p4"]),
        ("runs", "gt(latency, 1999.5)", ["p2", "p1"]),
        ("runs", f'eq(trace_id, "{p_trace(4)}")', ["p4"]),
        ("runs", f'eq(session_id, "{P_SESSION}")', None),
        ("runs", 'contains(tags, ["green"])', ["p0"]),
        ("runs", 'contains(tags, ["blue"])', []),
        ("runs", 'eq(attributes.team, "core")', ["p1"]),
        ("runs", 'neq(attributes.team, "core")', ["p2"]),
        ("runs", "gt(attributes.rank, 2)", ["p1"]),
        ("runs", "eq(attributes.beta, true)", ["p1"]),
        ("runs", "eq(attributes.beta, false)", []),
        ("runs", 'gt(end_time, "2026-12-02T00:00:00Z")', ["p4"]),
        ("runs", 'neq(start_time, "2026-12-01T10:00:00Z")', None),
        # A trace is tested on its root, or for any other field on any span.
        ("traces", "eq(error, true)", [2]),
        ("traces", 'eq(name, "SECOND root")', []),
        ("traces", "gte(cost, 0.5)", [1]),
        ("traces", 'eq(model, "gpt-4o")', [0]),
        ("traces", 'eq(run_type, "llm")', [2, 1, 0]),
        ("traces", f'eq(session_id, "{P_SESSION}")', [1, 0]),
        ("traces", 'contains(tags, ["red"])', [1]),
        ("traces", 'contains(attributes.team, "O")', [1]),
        ("traces", 'and(eq(model, "mini"), eq(status, "error"))', [2]),
    ],
)
def test_public_filters(api, resource, expression, expected):
    found = ids(api.page(resource, expression).data)
    if resource == "traces":
        expected = [p_trace(n) for n in expected]
    elif "session_id" in expression:
        expected = ["p1-call", "p1", "p0-second", "p0-call", "p0"]
    elif "start_time" in expression:
        expected = RUNS_NEWEST_FIRST[:-1]
    assert found == expected


@pytest.mark.parametrize("text", HOSTILE)
def test_a_public_filter_never_leaves_its_literal(api, text):
    value = json.dumps(text)
    assert api.page("runs", f"eq(name, {value})").data == []
    assert api.page("runs", f"contains(model, {value})").data == []
    assert api.page("traces", f"eq(attributes.team, {value})").data == []
    assert api.page("traces", f"contains(tags, [{value}])").data == []
    assert api.get("runs", text) is None
    assert api.get("traces", text) is None
    keyed = api.metrics(
        start_time=D1, end_time=D1 + DAY, group_by=f"attribute:{text}"
    )
    assert [series["group"] for series in keyed.data] == [None]


def test_public_records_by_id(api):
    run = api.get("runs", "p2")
    assert (run["status_message"], run["error"]) == ("broke", True)
    trace = api.get("traces", p_trace(0), select="id,root_run_id,inputs")
    assert trace == {"id": p_trace(0), "root_run_id": "p0", "inputs": {"q": 1}}
    assert api.get("runs", "p5") is None
    assert api.get("traces", p_trace(3)) is None
    assert api.get("runs", "r1") is None, "it is in another project"
    with pytest.raises(PublicQueryError):
        api.get("runs", "p2", select="nope")


def test_public_threads_leave_out_repeated_usage(api):
    (thread,) = api.page("threads").data
    assert thread == {
        "id": P_SESSION,
        "name": "chat-1",
        "project_id": P,
        "start_time": "2026-12-01T10:00:00Z",
        "end_time": "2026-12-01T11:00:02Z",
        "latency_ms": 3_602_000,
        "trace_count": 2,
        "run_count": 5,
        "error_count": 1,
        # p1's root repeats its call, and every other span has no marker at all.
        "prompt_tokens": 20,
        "completion_tokens": 10,
        "total_tokens": 30,
        "cost": 1.0,
    }
    assert api.get("threads", P_SESSION) == thread
    assert api.get("threads", uid("none")) is None
    assert ids(api.page("threads", "gt(cost, 0.9)").data) == [P_SESSION]
    assert api.page("threads", "gt(trace_count, 2)").data == []
    assert api.page("threads", f'neq(session_id, "{P_SESSION}")').data == []


def test_public_daily_metrics(api):
    window = {"start_time": D1 - H, "end_time": D1 + DAY + H}
    page = api.daily(**window)
    second, first = page.data
    assert (second["date"], first["date"]) == ("2026-12-02", "2026-12-01")
    assert first["trace_count"] == 3
    # Their roots took 1, 2 and 3 seconds: rank floor(0.5 * 3) is the second.
    assert (first["latency_p50"], first["latency_p95"]) == (2000, 3000)
    # p-3's call has no root, so its trace is not in the numbers.
    assert first["observation_count"] == 7
    assert (first["total_cost"], first["input_tokens"]) == (3.0, 30)
    # A model that cost the same comes by its name.
    assert [(u["model"], u["cost"]) for u in first["usage"]] == [
        ("mini", 2.0),
        ("100% off_x", 0.5),
        ("gpt-4o", 0.5),
    ]
    assert (second["trace_count"], second["total_cost"]) == (1, 0.0)
    assert (page.total_days, page.has_more) == (2, False)

    def counts(**options):
        return [day["trace_count"] for day in api.daily(**window, **options).data]

    assert counts(user_id="carol") == [0, 2], "by either id of the user"
    assert counts(user_id="nobody") == [0, 0]
    assert counts(environments=["prod"]) == [0, 1]
    assert counts(environments=["default", "prod"]) == [1, 3]
    assert counts(tags=["red"]) == [0, 1]
    assert counts(name="job 4") == [1, 0]
    assert counts(limit=1, page=2) == [3]


def test_public_metrics_by_group(api):
    window = {"start_time": D1 - H, "end_time": D1 + DAY + H, "interval": "none"}

    def groups(group_by, **options):
        page = api.metrics(group_by=group_by, **window, **options)
        return {s["group"]: s["points"][0] for s in page.data}, page

    whole, _ = groups(None)
    assert whole[None]["span_count"] == 8
    assert whole[None]["trace_count"] == 4
    assert (whole[None]["total_cost"], whole[None]["input_tokens"]) == (3.0, 30)
    assert whole[None]["error_rate"] == 0.25
    models, page = groups("model", limit=2)
    assert (list(models), page.has_more) == (["mini", "100% off_x"], True)
    models, _ = groups("model")
    # No run without a model reports a cost: that is no zero.
    assert models[None]["total_cost"] is None
    assert models["mini"]["total_cost"] == 2.0
    users, _ = groups("end_user")
    # Her spans carry two ids, one from before the migration.
    assert set(users) == {"carol", None}
    assert (users["carol"]["span_count"], users["carol"]["total_cost"]) == (2, 2.5)
    teams, _ = groups("attribute:team")
    assert set(teams) == {"Core", "edge", None}
    assert set(groups("attribute:rank")[0]) == {"3", None}
    assert set(groups("attribute:beta")[0]) == {"true", None}
    environments, _ = groups("environment")
    assert environments["prod"]["span_count"] == 1
    hourly = api.metrics(
        start_time=D1, end_time=D1 + 3 * H, interval="hour", metrics=["span_count"]
    )
    assert hourly.data == [
        {
            "group": None,
            "points": [
                {"t": "2026-12-01T10:00:00Z", "span_count": 3},
                {"t": "2026-12-01T11:00:00Z", "span_count": 2},
                {"t": "2026-12-01T12:00:00Z", "span_count": 2},
            ],
        }
    ]


def test_the_traces_of_a_session_to_delete(ours, public_rows):
    from tracer.services.public_query.session_traces import stored_session_trace_ids

    found = stored_session_trace_ids(P, P_SESSION, 10)
    assert found == sorted([p_trace(0), p_trace(1)])
    assert stored_session_trace_ids(P, P_SESSION, 1) == found[:1]
    assert stored_session_trace_ids(A, P_SESSION, 10) == []


# -- the attribute picker ------------------------------------------------------------

C, D = uid("project-attributes"), uid("project-of-somebody-else")
C1, C2, C3 = (uid(f"trace-c{n}") for n in range(1, 4))
AT = D1 + 10 * DAY
ODD_KEY = "it's \\' odd %_ {p:String}"
# What each span of project C carries; one every ten minutes, in this order.
ATTRIBUTES = (
    (C1, {"color": "red", "size": 1, "mixed": "5", "labels": ["a", "b", "a"]}),
    (C1, {"color": "Blue", "size": 2.5, "mixed": 5, "link": "https://rec.test/a.wav"}),
    (C1, {"color": "red", "size": 1, "mixed": True, "link": "https://rec.test/b.wav"}),
    (C2, {"color": "green 100%", "link": "https://rec.test/a.wav", ODD_KEY: "x"}),
    (C2, {"labels": ["b", 3, 3.0, True, "", None, {"x": 1}], "shape": {"w": 1}}),
    (C2, {"color": "red", "prompt_version": "mine", "nothing": None, "size": 0}),
    (C3, {"color": "", "wide": "w" * 20_000, "environment": "staging"}),
    (C3, {"labels": "not a list", "shape": "round"}),
)
WINDOW = {"window_start": AT - DAY, "window_end": AT + DAY}


@pytest.fixture(scope="module")
def attributed(db):
    store(
        db,
        *(
            span(
                trace,
                f"c{number}",
                AT + number * 10 * M,
                project_id=C,
                span_attributes=attributes,
                trace_session_id=SESSION if trace != C3 else None,
            )
            for number, (trace, attributes) in enumerate(ATTRIBUTES)
        ),
        span(
            C1, "c0", AT, project_id=D, org_id=OTHER_ORG,
            span_attributes={"color": "theirs", "foreign": 1, "labels": ["theirs"]},
        ),
    )  # fmt: skip
    ghost = span(
        C1, "ghost", AT, project_id=C,
        span_attributes={"color": "ghost", "haunted": 1, "labels": ["boo"]},
    )  # fmt: skip
    row = span_row(ghost, ingested_at_ns=0)
    db.insert_rows("spans", [row])
    db.insert_rows("spans", [{**row, "is_deleted": 1, "_version": epoch_ns(AT + DAY)}])
    return db


@pytest.fixture
def withheld(ours, monkeypatch):
    """The traces whose recordings are not kept. Who made a call is in Postgres;
    the evidence itself is read from this server."""
    from simulate.utils import recording_visibility
    from tracer.services import simulation_recordings as recordings

    traces: set[str] = set()

    class Gate:
        def __init__(self, organization, rows, keys, *, evidence=None, **_):
            assert evidence is None or set(keys) <= set(evidence.elements)

        def withholds_trace(self, key):
            return key[1] in traces

    monkeypatch.setattr(recordings, "TracePageRecordingGate", Gate)
    monkeypatch.setattr(
        recording_visibility, "organization_has_calls", lambda *_: bool(traces)
    )
    return traces


def picker(db, mode="arrays", **options):
    from tracer.services.trajectdb.attribute_reads import (
        AttributeReadSelector,
        V2AttributeQueryExecutor,
    )

    options.setdefault("executor", V2AttributeQueryExecutor(db))
    return AttributeReadSelector(json_attribute_mode=mode, now=AT + DAY, **options)


def test_the_keys_of_a_project(attributed):
    typed = {
        "color": ("string", 6), "size": ("number", 4), "mixed": ("string", 3),
        "link": ("string", 3), "labels": ("string", 1), "shape": ("string", 1),
        "wide": ("string", 1), ODD_KEY: ("string", 1),
    }  # fmt: skip

    def keys(mode, **options):
        read = picker(attributed, mode).discover_keys([C], horizon_days=30, **options)
        assert read.metadata.query_complete
        assert read.metadata.query_status == "complete"
        return {row.key: (row.type, row.count) for row in read.rows}

    assert keys("none") == typed
    # A list or an object is only in the overflow; "prompt_version" is a column's
    # name, so the writer kept the sender's own value there.
    structured = {**typed, "prompt_version": ("string", 1)}
    assert keys("structured") == structured
    assert keys("all") == {**structured, "nothing": ("json", 1)}
    assert keys("none", exact_key="size") == {"size": ("number", 4)}
    assert keys("all", exact_key="nothing") == {"nothing": ("json", 1)}
    assert keys("structured", exact_key="nothing") == {}
    for absent in ("haunted", "foreign", "observation_type", "environment"):
        assert keys("all", exact_key=absent) == {}
    mixed = picker(attributed, "none").discover_keys([C], exact_key="mixed").rows[0]
    assert mixed.types == ("string", "number", "boolean")
    by_count = picker(attributed).discover_keys([C], order_by_count_desc=True, max_keys=2)
    assert [row.key for row in by_count.rows] == ["color", "size"]
    assert by_count.metadata.query_error_code == "sample_limit"
    assert picker(attributed).discover_keys([]).rows == ()


def key_pages(db, projects, *, size, mode="structured", **options):
    """Every page of keys, each read by a new selector from the cursor alone."""
    state, seen, pages = {}, (), []
    while True:
        page = picker(db, mode).read_key_cursor_page(
            projects, page_size=size, seen_key_digests=seen, **WINDOW, **state, **options
        )
        pages.append(page)
        assert len(pages) < 60
        assert page.metadata.query_complete
        seen = page.seen_key_digests
        assert page.seen_key_count == len(seen)
        if not page.has_more:
            assert page.browse_status == "exhausted"
            return pages
        state = {
            "segment_end": page.next_segment_end,
            "segment_start": page.next_segment_start,
            "before_identity": page.next_before_identity,
            "resume_identity": page.next_resume_identity,
            "resume_key_offset": page.next_resume_key_offset,
        }
        # What the view signs into its cursor.
        for mark in (page.next_before_identity, page.next_resume_identity):
            assert mark is None or (
                all(isinstance(part, str) for part in mark[:3])
                and isinstance(mark[3], datetime)
            )


@pytest.mark.parametrize("size", [1, 3, 50])
def test_pages_of_keys_join_into_all_of_them(attributed, size):
    whole = {row.key for row in picker(attributed, "all").discover_keys([C]).rows}
    pages = key_pages(attributed, [C], size=size, mode="all")
    shown = [row.key for page in pages for row in page.rows]
    assert len(shown) == len(set(shown))
    assert set(shown) == whole
    assert all(len(page.rows) <= size for page in pages)


def test_one_key_by_its_name(attributed):
    def rows(key, projects=(C,), **options):
        pages = key_pages(attributed, list(projects), size=10, exact_key=key, **options)
        return [(row.key, row.type, row.types) for page in pages for row in page.rows]

    assert rows("size") == [("size", "number", ("number",))]
    assert rows(ODD_KEY) == [(ODD_KEY, "string", ("string",))]
    assert rows("haunted") == rows("foreign") == rows("nope") == []
    # Text on one span and a list on two: with every type asked for, both.
    assert rows("labels") == [("labels", "string", ("string",))]
    every = {"dedupe_by_type": True, "exhaustive_exact_types": True}
    assert rows("labels", **every) == [("labels", "string", ("string", "array"))]
    assert rows("labels", (C, D), **every) == [("labels", "string", ("string", "array"))]


def values_of(db, key, *, mode="arrays", projects=(C,), **options):
    read = picker(db, mode).read_values(list(projects), key, **options)
    return {(row.type, row.value): row.count for row in read.rows}, read.metadata


def test_the_values_of_a_key(attributed, withheld):
    def values(key, **options):
        found, metadata = values_of(attributed, key, **options)
        assert metadata.query_complete
        return found

    assert values("color") == {
        ("string", "red"): 3, ("string", "Blue"): 1, ("string", "green 100%"): 1,
    }  # fmt: skip
    assert values("size") == {("number", 1.0): 2, ("number", 2.5): 1, ("number", 0.0): 1}
    assert values("mixed") == {
        ("string", "5"): 1, ("number", 5.0): 1, ("boolean", True): 1,
    }  # fmt: skip
    # A member counts once for a span. 1 == True in Python, so compare by text.
    labels = picker(attributed).read_values([C], "labels").rows
    assert sorted((row.type, repr(row.value), row.count) for row in labels) == [
        ("array", "'a'", 1), ("array", "'b'", 2), ("array", "3", 1),
        ("array", "3.0", 1), ("array", "True", 1), ("string", "'not a list'", 1),
    ]  # fmt: skip
    assert values("labels", mode="none") == {("string", "not a list"): 1}
    assert values("prompt_version") == {("string", "mine"): 1}
    assert values(ODD_KEY) == {("string", "x"): 1}
    assert values("environment") == {("string", "staging"): 1}
    # Too long to be an option, only on another project, or a column's own name.
    for nothing in ("wide", "foreign", "haunted", "observation_type", "input"):
        assert values(nothing) == {}
    assert values("color", search="RE") == {
        ("string", "red"): 3, ("string", "green 100%"): 1,
    }  # fmt: skip
    assert values("color", search="0%") == {("string", "green 100%"): 1}
    assert values("color", search="_") == {}
    assert values("mixed", search="5") == {("string", "5"): 1, ("number", 5.0): 1}
    assert values("color", window_start=AT + 5 * M, window_end=AT + 25 * M) == {
        ("string", "Blue"): 1, ("string", "red"): 1,
    }  # fmt: skip
    assert values("color", projects=(C, D))[("string", "theirs")] == 1
    few, metadata = values_of(attributed, "color", max_values=1)
    assert few == {("string", "red"): 3}
    assert metadata.query_error_code == "sample_limit"
    detail = picker(attributed).read_detail([C], "labels")
    assert detail.attribute_type == "array"
    assert len(detail.rows) == 5


def value_pages(db, key, *, size, projects=(C,), mode="arrays", **options):
    state, seen, rows = {}, (), []
    for _ in range(60):
        page = picker(db, mode).read_value_cursor_page(
            list(projects), key, page_size=size, seen_value_digests=seen,
            **WINDOW, **state, **options,
        )  # fmt: skip
        assert len(page.rows) <= size
        assert page.metadata.query_complete
        rows.extend(page.rows)
        seen = page.seen_value_digests
        if not page.has_more:
            return rows
        state = {
            "segment_end": page.next_segment_end,
            "segment_start": page.next_segment_start,
            "before_identity": page.next_before_identity,
            "resume_identity": page.next_resume_identity,
            "resume_member_offset": page.next_resume_member_offset,
        }
    raise AssertionError("the pages do not end")


@pytest.mark.parametrize("size", [1, 2, 50])
def test_pages_of_values_join_into_all_of_them(attributed, withheld, size):
    for key in (
        "color", "size", "mixed", "labels", "link", "prompt_version", ODD_KEY, "wide",
    ):  # fmt: skip
        whole = [
            (row.type, repr(row.value))
            for row in picker(attributed).read_values([C], key).rows
        ]
        shown = [
            (row.type, repr(row.value)) for row in value_pages(attributed, key, size=size)
        ]
        assert len(shown) == len(set(shown)), key
        assert sorted(shown) == sorted(whole), key
    newest_first = [row.value for row in value_pages(attributed, "color", size=size)]
    assert newest_first == ["red", "green 100%", "Blue"]
    arrays = value_pages(attributed, "labels", size=size, attribute_type="array")
    assert {row.type for row in arrays} == {"array"}
    numbers = value_pages(attributed, "mixed", size=size, attribute_type="number")
    assert [row.value for row in numbers] == [5.0]
    found = value_pages(attributed, "color", size=size, search="E")
    assert [row.value for row in found] == ["red", "green 100%", "Blue"]


def test_a_walk_cuts_a_segment_that_is_too_much(attributed):
    """Every statement over more than twenty minutes runs out of time."""
    from tracer.services.trajectdb.attribute_reads import V2AttributeQueryExecutor
    from tracer.services.trajectdb.errors import TrajectDbTimeoutError

    class Slow(V2AttributeQueryExecutor):
        refused = 0

        def execute(self, query, params, **options):
            width = params.get("to_ns", 0) - params.get("from_ns", 0)
            if "GROUP BY v" in query and width > 20 * 60 * 10**9:
                self.refused += 1
                raise TrajectDbTimeoutError("too much")
            return super().execute(query, params, **options)

    slow = Slow(attributed)
    page = picker(attributed, executor=slow).read_value_cursor_page(
        [C], "color", page_size=50, **WINDOW
    )
    assert [row.value for row in page.rows] == ["red", "green 100%", "Blue"]
    assert not page.has_more
    assert slow.refused
    found = picker(attributed, executor=slow).read_values([C], "color")
    assert {row.value: row.count for row in found.rows}["red"] == 3
    assert found.metadata.query_complete


def test_a_value_with_a_url_needs_a_trace_that_keeps_it(attributed, withheld):
    both = {
        ("string", "https://rec.test/a.wav"): 2,
        ("string", "https://rec.test/b.wav"): 1,
    }
    assert values_of(attributed, "link")[0] == both
    withheld.add(C1)
    only = {("string", "https://rec.test/a.wav"): 2}
    found, metadata = values_of(attributed, "link")
    assert found == only
    assert metadata.query_complete
    page = value_pages(attributed, "link", size=1)
    assert [row.value for row in page] == ["https://rec.test/a.wav"]
    withheld.add(C2)
    assert values_of(attributed, "link")[0] == {}
    # The collecting pass asks nothing and shows no URL.
    keys: set[tuple[str, str]] = set()
    read = picker(attributed, recording_keys_sink=keys).read_values([C], "link")
    assert read.rows == ()
    assert keys == {(C, C1), (C, C2)}


def test_a_failed_check_leaves_the_value_out_and_says_so(
    attributed, withheld, monkeypatch
):
    from tracer.services import simulation_recordings as recordings

    withheld.add(C1)

    def broken(*_args, **_kwargs):
        raise recordings.TraceEvidenceUnavailable("down")

    monkeypatch.setattr(recordings, "read_trace_evidence", broken)
    found, metadata = values_of(attributed, "link")
    assert found == {}
    assert (metadata.query_complete, metadata.query_error_code) == (False, "query_failed")


@pytest.mark.parametrize("text", HOSTILE)
def test_an_attribute_key_or_search_never_leaves_its_literal(attributed, withheld, text):
    select = picker(attributed, "all")
    assert select.discover_keys([C], exact_key=text).rows == ()
    assert select.read_values([C], text).rows == ()
    assert select.read_values([C], "color", search=text).rows == ()
    page = select.read_value_cursor_page([C], text, page_size=5, search=text, **WINDOW)
    assert (page.rows, page.has_more) == ((), False)
    assert key_pages(attributed, [C], size=5, exact_key=text)[0].rows == ()


def test_a_cursor_from_before_the_move_starts_again(attributed):
    from tracer.services.read_deadlines.list_cursor import ListCursorError

    span_of_old = (C, C1, "c1", AT)
    keys, values = (picker(attributed) for _ in range(2))
    for mark in ("before_identity", "resume_identity"):
        with pytest.raises(ListCursorError) as refused:
            keys.read_key_cursor_page([C], page_size=5, **WINDOW, **{mark: span_of_old})
        assert refused.value.code == "cursor_expired"
        with pytest.raises(ListCursorError) as refused:
            values.read_value_cursor_page(
                [C], "color", page_size=5, **WINDOW, **{mark: span_of_old}
            )
        assert refused.value.code == "cursor_expired"


def test_the_shape_and_the_age_of_a_project(attributed):
    select = picker(attributed)
    shape = select.sample_cardinality([C])
    assert (shape.max_spans_per_trace, shape.max_traces_per_session) == (3, 2)
    assert shape.metadata.query_complete
    traces_only = select.sample_cardinality([C], ensure_session_sample=False)
    assert (traces_only.max_spans_per_trace, traces_only.metadata.query_count) == (3, 1)
    assert select.retained_window_start([C], window_end=AT + DAY) == AT
    assert select.retained_window_start([C], window_end=AT) is None
    assert select.retained_window_start([], window_end=AT) is None


def test_a_project_scope_has_to_be_one(attributed):
    from tracer.services.trajectdb.attribute_reads import (
        IncompleteLatestStateReplay,
        ReservedAttributeKey,
    )

    with pytest.raises(IncompleteLatestStateReplay):
        picker(attributed).discover_keys(["' OR 1=1 --"])
    with pytest.raises(ReservedAttributeKey):
        picker(attributed).read_values([C], "fi.skill")


def test_the_exact_detail_of_a_key(attributed, withheld):
    from tracer.services.trajectdb.attribute_reads import V2AttributeQueryExecutor
    from tracer.services.trajectdb.exact_attribute_detail import (
        read_exact_attribute_detail,
    )

    def detail(key):
        return read_exact_attribute_detail(
            project_id=C,
            attribute_key=key,
            executor=V2AttributeQueryExecutor(attributed),
            window_end=AT + DAY,
        )

    size = detail("size")
    assert (size["type"], size["count"], size["unique_values"]) == ("number", 4, 3)
    assert [(row["value"], row["count"], row["percentage"]) for row in size["top_values"]] == [
        (1, 2, 50.0), (0, 1, 25.0), (2.5, 1, 25.0),
    ]  # fmt: skip
    # Of 0, 1, 1, 2.5: the exact quantile is the value at rank floor(level * 4).
    assert size["stats"] == {"min": 0, "max": 2.5, "avg": 1.125, "p50": 1, "p95": 2.5}
    labels = detail("labels")
    assert labels["types"] == [
        {"type": "array", "count": 2, "unique_values": 2},
        {"type": "string", "count": 1, "unique_values": 1},
    ]
    assert labels["count"] == 3
    assert "stats" not in labels
    assert {json.dumps(row["value"]) for row in labels["top_values"]} == {
        '["a", "b", "a"]', '["b", 3, 3.0, true, "", null, {"x": 1}]', '"not a list"',
    }  # fmt: skip
    assert detail("nothing")["types"] == [
        {"type": "json", "count": 1, "unique_values": 1}
    ]
    assert detail("foreign")["count"] == detail("haunted")["count"] == 0
    assert detail("wide")["count"] == 1
    assert [row["value"] for row in detail("link")["top_values"]] == [
        "https://rec.test/a.wav", "https://rec.test/b.wav",
    ]  # fmt: skip
    withheld.add(C1)
    hidden = detail("link")
    assert [row["value"] for row in hidden["top_values"]] == ["https://rec.test/a.wav"]
    # The numbers still count what is not shown.
    assert (hidden["count"], hidden["query_status"]) == (3, "complete")
    for text in HOSTILE:
        assert detail(text)["count"] == 0


# -- the values of system fields -----------------------------------------------------

E = uid("project-fields")
E1, E2, E3 = (uid(f"trace-e{n}") for n in range(1, 4))
PROMPT, VERSION_1, VERSION_2, LABEL = (uid(f"prompt-{n}") for n in range(4))
FIELDS_AT = D1 + 40 * DAY
NOW = FIELDS_AT + DAY


@pytest.fixture(scope="module")
def fielded(db, named):
    store(
        db,
        span(
            E1, "e1", FIELDS_AT, project_id=E, name="checkout", observation_type="agent",
            provider="openai", model="gpt-4o", trace_session_id=SESSION,
            end_user_id=USER, input="first words", tags=["vip", "https://rec.test/t"],
            resource_attributes={"service.name": "shop"},
            span_attributes={"deployment.environment": "staging"},
        ),
        span(
            E1, "e1-llm", FIELDS_AT + S, project_id=E, parent_span_id="e1",
            name="answer 100%", observation_type="llm", model="gpt-4o",
            prompt_version_id=VERSION_1, prompt_label_id=LABEL,
            trace_session_id=SESSION, tags=["ingested"], status="ERROR",
        ),
        span(
            E2, "e2", FIELDS_AT + H, project_id=E, name="Refund", model="o3",
            trace_session_id=OLD_SESSION, input="https://rec.test/last",
            prompt_version_id=VERSION_2,
        ),
        span(
            E3, "e3", FIELDS_AT + 2 * H, project_id=E, name="call", model="",
            observation_type="conversation", input="hello",
            trace_session_id=LONE_SESSION,
            span_attributes={"raw_log": {
                "id": "call-1", "status": "ended", "type": "inboundPhoneCall",
                "endedReason": "customer-ended-call", "cost": 0.125,
            }},
        ),
        span(E3, "e-old", FIELDS_AT - 20 * DAY, project_id=E, name="old", model="ada"),
        span(E1, "other", FIELDS_AT, project_id=D, org_id=OTHER_ORG, model="theirs",
             name="theirs", tags=["theirs"], trace_session_id=uid("s-theirs")),
    )  # fmt: skip
    saved = {"project_id": E, "version": epoch_ns(FIELDS_AT), "is_deleted": 0}
    db.insert_rows(
        "saved_tags",
        [
            {**saved, "entity_type": "span", "entity_id": "e1-llm",
             "tags": '["reviewed", {"name": "good", "color": "#22C55E"}]'},
            {**saved, "entity_type": "trace", "entity_id": E2, "tags": "[]"},
        ],
    )  # fmt: skip
    began = FIELDS_AT.strftime("%Y-%m-%d %H:%M:%S.%f")
    trace = {"project_id": E, "created_at": began, "version": 1, "is_deleted": 0}
    db.insert_rows(
        "curated_traces",
        [
            {**trace, "trace_id": E1, "tags": '["trace tag"]'},
            {**trace, "trace_id": E2, "tags": '["cleared by a user"]'},
        ],
    )
    mirror = {"_peerdb_version": 1, "_peerdb_is_deleted": 0}
    db.insert_rows(
        "pg_model_hub_prompttemplate", [{**mirror, "id": PROMPT, "name": "Greeter"}]
    )
    db.insert_rows(
        "pg_model_hub_promptversion",
        [
            {**mirror, "id": key, "original_template_id": PROMPT, "template_version": v}
            for key, v in ((VERSION_1, "v1"), (VERSION_2, "v2"))
        ],
    )
    db.insert_rows("pg_model_hub_promptlabel", [{**mirror, "id": LABEL, "name": "live"}])
    # The server loads them with the schema and again every minute.
    for name in ("version", "template", "label"):
        db.command(f"SYSTEM RELOAD DICTIONARY pg_prompt_{name}_dict")
    return db


FIELD_VALUES = {
    "trace_id": {E1, E2, E3},
    "span_id": {"e1", "e1-llm", "e2", "e3"},
    "project": {E},
    "model": {"gpt-4o", "o3"},
    "status": {"OK", "ERROR"},
    "provider": {"openai"},
    "observation_type": {"agent", "llm", "chain", "conversation"},
    "service_name": {"shop"},
    "name": {"checkout", "Refund", "call"},
    "trace_name": {"checkout", "Refund", "call"},
    "span_name": {"checkout", "answer 100%", "Refund", "call"},
    "environment": {"staging", "default"},
    "session": {OLD_SESSION, LONE_SESSION},
    "tag": {"vip", "https://rec.test/t", "reviewed", "good", "trace tag"},
    "prompt_name": {"Greeter"},
    "prompt_version": {"Greeter v1", "Greeter v2"},
    "prompt_label": {"live"},
    "call_id": {"call-1"},
    "call_status": {"completed"},
    "call_type": {"inbound"},
    "ended_reason": {"customer-ended-call"},
    "cost_cents": {"12.5"},
}


@pytest.fixture
def values(fielded, ours, withheld):
    from tracer.services.trajectdb import filter_value_reads as reads

    def read(metric, **options):
        options.setdefault("now", NOW)
        return reads.read_span_system_filter_values(
            None, project_ids=[E], metric_name=metric, **options
        )

    return read


@pytest.mark.parametrize("metric", sorted(FIELD_VALUES))
def test_the_values_of_a_field(values, metric):
    read = values(metric)
    assert set(read.values) == FIELD_VALUES[metric]
    assert list(read.values) == sorted(read.values)
    assert (read.query_complete, read.has_more) == (True, False)
    for text in HOSTILE:
        assert values(metric, search=text).values == ()


def test_a_fields_search_window_and_limit(values):
    assert values("span_name", search="REF").values == ("Refund",)
    assert values("span_name", search="0%").values == ("answer 100%",)
    assert values("span_name", search="_").values == ()
    assert values("tag", search="VIEW").values == ("reviewed",)
    assert values("model", lookback_days=30).values == ("ada", "gpt-4o", "o3")
    cut = values("span_name", limit=2)
    assert cut.values == ("Refund", "answer 100%")
    assert (cut.query_status, cut.query_error_code) == ("sampled", "sample_limit")
    with pytest.raises(ValueError):
        values("nope")


@pytest.mark.parametrize("size", [1, 2, 50])
def test_pages_of_a_field_join_into_all_values(fielded, ours, withheld, size):
    from tracer.services.trajectdb.filter_value_reads import (
        read_span_system_filter_value_cursor_page,
    )

    for metric in ("model", "name", "span_name", "tag", "session", "prompt_version"):
        state, seen, shown = {}, (), []
        for _ in range(80):
            page = read_span_system_filter_value_cursor_page(
                None, project_ids=[E], metric_name=metric, page_size=size,
                window_start=FIELDS_AT - 60 * DAY, window_end=NOW,
                seen_value_digests=seen, **state,
            )  # fmt: skip
            assert page.complete
            assert len(page.values) <= size
            shown.extend(page.values)
            seen = page.seen_value_digests
            if not page.has_more:
                break
            state = {
                "segment_end": page.next_segment_end,
                "segment_start": page.next_segment_start,
                "value_after": page.next_value_after,
            }
        else:
            raise AssertionError("the pages do not end")
        older = {"model": {"ada"}, "name": {"old"}, "span_name": {"old"}}
        assert sorted(shown) == sorted(FIELD_VALUES[metric] | older.get(metric, set()))


def test_a_field_value_with_a_url_needs_a_trace_that_keeps_it(values, withheld):
    withheld.add(E1)
    read = values("tag")
    assert set(read.values) == FIELD_VALUES["tag"] - {"https://rec.test/t"}
    assert read.query_complete


def test_every_field_can_find_the_traces_of_its_values(fielded, ours, withheld):
    """``system_metric_url_source_spec`` names the same value as the picker."""
    from tracer.services.trajectdb.filter_value_reads import (
        system_metric_url_source_spec,
    )
    from tracer.services.trajectdb.value_recording_gate import decide_url_values

    withheld.add("none of these")
    for metric, expected in FIELD_VALUES.items():
        value_sql, held_sql, tags = system_metric_url_source_spec(metric)
        wanted = set(expected)
        if metric == "session":
            wanted = {SESSION, OLD_SESSION, LONE_SESSION}
        if metric == "tag":
            wanted = {"vip", "https://rec.test/t", "ingested"}
        verdicts = decide_url_values(
            [*sorted(wanted), "nobody has this"], project_ids=[E], value_sql=value_sql,
            held_sql=held_sql, use_tag_array=tags, window_start=FIELDS_AT - DAY,
            window_end=NOW,
        )  # fmt: skip
        assert (metric, verdicts.served) == (metric, wanted)
        assert verdicts.omitted == {"nobody has this"}
        assert not verdicts.errored
    assert system_metric_url_source_spec("nope") is None


def test_the_values_of_users(db, named, ours, withheld):
    from tracer.services.trajectdb.filter_value_reads import (
        read_end_user_filter_value_cursor_page,
    )

    everybody = {
        str(row[0])
        for row in db.query(
            "SELECT user_id FROM curated_end_users "
            "WHERE project_id = {p:String} AND is_deleted = 0 AND user_id != ''",
            {"p": A},
        ).rows
    }
    assert everybody
    shown, after = [], None
    for _ in range(20):
        page = read_end_user_filter_value_cursor_page(
            None, project_ids=[A], source_column="user_id", page_size=1, value_after=after
        )
        shown.extend(page.values)
        after = page.next_value_after
        if not page.has_more:
            break
    assert shown == sorted(everybody)
    for text in HOSTILE:
        page = read_end_user_filter_value_cursor_page(
            None, project_ids=[A], source_column="user_id", page_size=5, search=text
        )
        assert page.values == ()
    with pytest.raises(ValueError):
        read_end_user_filter_value_cursor_page(
            None, project_ids=[A], source_column="metadata", page_size=1
        )


def test_the_sessions_of_a_picker(db, named, ours):
    """A merged session comes once, under its surviving id."""
    from tracer.services.trajectdb.filter_value_reads import (
        read_session_filter_value_cursor_page,
    )

    def pages(size, **options):
        shown, after = [], None
        for _ in range(20):
            page = read_session_filter_value_cursor_page(
                None, project_ids=[A], page_size=size, value_after=after, **options
            )
            shown.extend(page.values)
            after = page.next_value_after
            if not page.has_more:
                return shown
        raise AssertionError("the pages do not end")

    rows = db.query(
        "SELECT trace_session_id, external_session_id FROM curated_trace_sessions "
        "WHERE project_id = {p:String} AND is_deleted = 0",
        {"p": A},
    ).rows
    merged = {SESSION: OLD_SESSION}
    expected = {merged.get(session, session) for session, _ in rows}
    assert len(rows) > 1
    for size in (1, 2, 50):
        shown = pages(size)
        assert len(shown) == len(set(shown))
        assert set(shown) == expected
    session, label = next(row for row in rows if row[1])
    assert merged.get(session, session) in pages(1, search=label[1:].upper())
    assert pages(5, search="no such session") == []
    by_name = pages(5, search="no such session", overlay_session_ids=[OLD_SESSION])
    assert set(by_name) <= {OLD_SESSION}
    for text in HOSTILE:
        assert pages(5, search=text) == []


def test_the_first_and_the_last_message_of_a_session(fielded, ours, withheld):
    from tracer.services.trajectdb.filter_value_reads import (
        read_session_message_filter_values,
    )

    def messages(position, **options):
        read = read_session_message_filter_values(
            None, project_id=E, message_position=position, now=NOW, **options
        )
        return read.values

    assert messages("first") == ("first words", "hello")
    assert messages("last") == ("hello", "https://rec.test/last")
    assert messages("last", search="HELL") == ("hello",)
    assert messages("last", page_size=1, page=1) == ("https://rec.test/last",)
    withheld.add(E2)
    assert messages("last") == ("hello",)


def test_the_counts_beside_the_values(fielded, ours, monkeypatch):
    from tracer.services.trajectdb import filter_value_counts as counts

    kept: dict[str, Any] = {}

    class Cache:
        get = staticmethod(kept.get)

        @staticmethod
        def set(key, value, seconds):
            kept[key] = value

    monkeypatch.setattr(counts, "cache", Cache)

    def count(metric, asked, **options):
        return counts.count_system_filter_values(
            None, project_ids=[E], metric_name=metric, values=asked, now=NOW, **options
        )

    # Two ids of one merged session are two here, as they were before.
    assert count("model", ["gpt-4o", "o3", "ada"]) == {"gpt-4o": 1, "o3": 1}
    assert count("status", ["OK", "ERROR"]) == {"OK": 3, "ERROR": 1}
    assert count("name", ["checkout", "answer 100%"]) == {"checkout": 1}
    assert count("prompt_name", ["Greeter"]) == {"Greeter": 2}
    assert count("prompt_version", ["Greeter v1", "x"]) == {"Greeter v1": 1}
    assert count("model", list(HOSTILE)) == {}
    assert count("session", [SESSION]) == {}
    assert len(kept) == 6
    assert counts.with_value_counts(
        [{"value": "o3"}, {"value": "old"}, {"value": None}], {"o3": 1}
    ) == [{"value": "o3", "count": 1}, {"value": "old"}, {"value": None}]
    kept.clear()
    assert count("model", ["o3"], deadline=ReadDeadline.start(1000)) == {}


# -- the cluster agent ----------------------------------------------------------------


def test_the_spans_a_cluster_agent_reads(ours):
    from tracer.services.trajectdb import cluster_rca_spans as cluster

    spans = cluster.spans_for_trace(A, T1)
    assert [row["span_id"] for row in spans] == ["r1", "llm1", "tool1"]
    assert spans[1] == {
        "span_id": "llm1", "trace_id": T1, "parent_span_id": "r1", "name": "answer",
        "observation_type": "llm", "operation_name": spans[1]["operation_name"],
        "status": "OK", "status_message": "", "latency_ms": 1000,
        "start_time": "2026-12-01 10:00:01+00:00",
        "end_time": "2026-12-01 10:00:02+00:00",
        "input": SPANS[1]["input"], "output": "fine", "model": "gpt-4o",
        "provider": "openai", "prompt_tokens": 10, "completion_tokens": 5,
        "total_tokens": 15, "cost": 0.25, "tags": spans[1]["tags"],
        "trace_name": "checkout", "trace_session_id": SESSION,
    }  # fmt: skip
    assert cluster.read_span(A, "llm1") == spans[1]
    assert cluster.read_span(B, "llm1") is None
    assert cluster.spans_for_trace(A, uid("no trace")) == []

    page, total = cluster.list_spans_in_traces(A, [T1, T2], limit=2, offset=1)
    order = [(T1, s) for s in ("r1", "llm1", "tool1")] + [(T2, s) for s in ("r2", "llm2")]
    order.sort(key=lambda key: key[0])
    assert [(row["trace_id"], row["span_id"]) for row in page] == order[1:3]
    assert total == 5


def test_a_cluster_in_numbers(ours):
    from tracer.services.trajectdb import cluster_rca_spans as cluster

    traces = [T1, T2, T3]

    def groups(answer):
        rows, total = answer
        return {row["key"]: row["count"] for row in rows}, total

    kinds = cluster.aggregate_span_field(A, [T1, T2], "span_type")
    assert groups(kinds) == ({"agent": 2, "llm": 2, "tool": 1}, 5)
    tools = cluster.aggregate_span_field(A, [T1, T2], "span_tool_name")
    assert groups(tools) == ({"lookup_order": 1}, 1)
    statuses = cluster.aggregate_span_field(A, [T1, T2], "span_status")
    assert groups(statuses) == ({"OK": 4, "ERROR": 1}, 5)
    assert cluster.aggregate_span_field(A, traces, "nope") is None
    sessions = cluster.aggregate_trace_field(A, traces, "session_id")
    assert groups(sessions) == ({OLD_SESSION: 2, "(none)": 1}, 3)
    assert cluster.aggregate_trace_field(A, traces, "nope") is None
    assert cluster.distinct_sessions(A, traces) == [OLD_SESSION]
    assert cluster.timeline_trace_counts(A, traces, "day") == [
        {"bucket_start": "2026-12-01 00:00:00+00:00", "count": 2},
        {"bucket_start": "2026-12-02 00:00:00+00:00", "count": 1},
    ]
    assert len(cluster.timeline_trace_counts(A, traces, "hour")) == 3
    assert cluster.error_messages_in_traces(A, traces) == (
        [{"key": "timeout talking to the warehouse", "count": 1}], 1,
    )  # fmt: skip
    for read in (cluster.trace_roots, cluster.distinct_sessions):
        assert not read(A, [])


def test_what_stands_for_a_trace_of_a_cluster(ours):
    from tracer.services.trajectdb import cluster_rca_spans as cluster

    roots = cluster.trace_roots(A, [T4, T1])
    assert roots[T1] == {
        "input": '{"q": "Where is my ORDER?"}', "output": "On its way",
        "trace_name": "checkout", "trace_session_id": SESSION, "has_error": True,
        "first_start": "2026-12-01 10:00:00+00:00",
    }  # fmt: skip
    assert roots[T4]["has_error"] is False
    # Either id of the merged session gives both of its traces, oldest first.
    for session in (SESSION, OLD_SESSION):
        members = cluster.traces_in_session(A, session)
        assert list(members) == [T1, T2]
        assert [info["has_error"] for info in members.values()] == [True, False]
        assert members[T2]["input"] == "second"
    assert cluster.traces_in_session(A, uid("no session")) == {}


def test_a_cluster_agents_search(ours, monkeypatch):
    from tracer.services.trajectdb import cluster_rca_spans as cluster

    traces = [T1, T2, T3, T4, T5]
    page, counts = cluster.search_spans_in_traces(A, traces, "order")
    assert {row["span_id"] for row in page} == {"r1", "tool1"}
    assert counts == (2, 1)
    page, counts = cluster.search_spans_in_traces(A, traces, "order", limit=1)
    assert [row["span_id"] for row in page] == ["r1"]
    assert counts == (2, 1)
    assert cluster.search_trace_ids(A, traces, "WAREHOUSE") == ([T1], 1)
    assert cluster.search_trace_ids(A, traces, "secret of b") == ([], 0)
    assert cluster.search_sessions_in_traces(A, traces, "warehouse") == (
        [OLD_SESSION], (1, 1),
    )  # fmt: skip
    # A trace without a session.
    assert cluster.search_sessions_in_traces(A, traces, "third") == ([], (0, 0))
    for text in HOSTILE:
        assert cluster.search_spans_in_traces(A, traces, text) == ([], (0, 0))
        assert cluster.search_trace_ids(A, traces, text) == ([], 0)

    real = cluster._matching
    monkeypatch.setattr(cluster, "_SEARCH_TRACES", 1)

    def slow(*args):
        """The time runs out after the trace that matches."""
        for rows in real(*args):
            yield rows
            if rows:
                raise ReadDeadlineExceeded("late")

    monkeypatch.setattr(cluster, "_matching", slow)
    page, counts = cluster.search_spans_in_traces(A, traces, "order", limit=2)
    assert (len(page), counts) == (2, None)
    assert cluster.search_spans_in_traces(A, traces, "order", limit=3) == (None, None)
    assert cluster.search_trace_ids(A, traces, "order", limit=1) == ([T1], None)


def test_a_failed_cluster_read_is_not_an_empty_one(monkeypatch):
    from tracer.services.trajectdb import cluster_rca_spans as cluster

    def broken(*_args, **_kwargs):
        raise TrajectDbError("down")

    monkeypatch.setattr(cluster, "get_reader", broken)
    for read in (cluster.trace_roots, cluster.list_spans_in_traces, cluster.distinct_sessions):
        with pytest.raises(cluster.ClusterReadUnavailable):
            read(A, [T1])


def test_the_attributes_of_a_trace(ours, attributed):
    from tracer.services.trajectdb import span_attribute_lookups as lookups

    found = {row.key: (row.type, row.values) for row in lookups.list_attributes_for_trace(C, C1)}
    assert found["color"][0] == "string"
    assert sorted(found["color"][1]) == ["Blue", "red"]
    assert sorted(found["size"][1]) == ["1", "2.5"]
    assert sorted(found["mixed"][1]) == ["5", "true"]
    assert "foreign" not in found
    assert "haunted" not in found
    with pytest.raises(ValueError):
        lookups.list_attributes_for_trace("", C1)

    whole = lookups.list_attribute_keys_for_project(C)
    assert (whole[0].key, whole[0].type, whole[0].count) == ("color", "string", 6)
    # By traces: "color" is on two of C1's spans and on two of C2's.
    keys = {row.key: row.count for row in lookups.list_attribute_keys_for_traces(C, [C1, C2])}
    assert keys == {"color": 2, "size": 2, "link": 2, "mixed": 1, ODD_KEY: 1}


def test_how_traces_split_over_an_attribute(ours, attributed):
    from tracer.services.trajectdb import span_attribute_lookups as lookups

    def split(key, **options):
        rows = lookups.aggregate_attribute_over_traces(C, [C1, C2, C3], key, **options)
        return {row.value: row.count for row in rows}

    assert split("color") == {"red": 2, "Blue": 1, "green 100%": 1, "": 1}
    assert split("color", distinct_traces=False)["red"] == 3
    assert split("mixed", distinct_traces=False) == {"5": 2, "true": 1}
    assert split(ODD_KEY) == {"x": 1}
    assert split("fi.skill") == {}
    for text in HOSTILE:
        assert split(text) == {}


def test_a_trace_set_narrowed_by_filters(ours, attributed, monkeypatch):
    from tracer.services.trajectdb.span_attribute_lookups import scoped_trace_ids

    def narrowed(project, traces, **simple):
        """In the form ``ee.agenthub.cluster_rca.filter_adapter`` makes."""
        items = []
        for name, (operator, value, kind) in simple.items():
            family, _, column = name.partition("__")
            col_type = {"attr": "SPAN_ATTRIBUTE", "own": "NORMAL"}[family]
            config = {
                "filter_type": kind, "filter_op": operator,
                "filter_value": value, "col_type": col_type,
            }  # fmt: skip
            items.append({"column_id": column, "filter_config": config})
        return scoped_trace_ids(project, traces, items)

    everything = [C1, C2, C3]
    assert narrowed(C, everything) == everything
    red = ("equals", "red", "text")
    assert narrowed(C, everything, attr__color=red) == [C1, C2]
    assert narrowed(C, everything, attr__size=("greater_than", 2, "number")) == [C1]
    # Both on one span: C1 has red with size 1, C2 has red with size 0.
    zero = ("equals", 0, "number")
    assert narrowed(C, everything, attr__color=red, attr__size=zero) == [C2]
    assert narrowed(C, [C3], attr__color=red) == []
    failed = ("equals", "ERROR", "text")
    assert narrowed(A, [T1, T2, T3], own__status=failed) == [T1]
    late = ("greater_than", (D1 + 12 * H).isoformat(), "datetime")
    assert narrowed(A, [T1, T2, T3], own__created_at=late) == [T3]
    for session in (SESSION, OLD_SESSION):
        same = ("equals", session, "text")
        assert narrowed(A, [T1, T2, T3], own__session_id=same) == [T1, T2]
    # Not known is None, never the whole set.
    assert narrowed(A, [T1], own__no_such_column=("equals", "x", "text")) is None
    for text in HOSTILE:
        assert narrowed(C, everything, attr__color=("equals", text, "text")) == []


def test_the_attributes_that_group_traces(ours, attributed):
    from tracer.services.trajectdb.span_attribute_lookups import properties_of_traces

    def grouped(**options):
        window = {"since": AT - H, "until": AT + DAY, "min_traces": 2, **options}
        return {
            row.key: row.values for row in properties_of_traces(C, [C1, C2, C3], **window)
        }

    both = frozenset({C1, C2})
    assert grouped() == {"color": {"red": both}, "link": {"https://rec.test/a.wav": both}}
    assert grouped(min_traces=3) == {}
    # Only C1 and the first span of C2 began by then.
    assert grouped(until=AT + 35 * M) == {"link": {"https://rec.test/a.wav": both}}


F = uid("project-simulated")


def test_the_spans_of_simulation_calls(ours, db):
    from tracer.services.trajectdb.span_attribute_lookups import (
        spans_by_eval_attribute_call_execution_ids,
        trace_ids_with_simulator_call_execution_id,
    )

    key = "fi.simulator.call_execution_id"
    traces = {name: uid(f"trace-f-{name}") for name in ("text", "list", "null", "none", "eval")}
    call = uid("call-1")
    store(
        db,
        span(traces["text"], "f1", AT, project_id=F, span_attributes={key: call}),
        span(traces["list"], "f2", AT, project_id=F, span_attributes={key: [call]}),
        span(traces["null"], "f3", AT, project_id=F, span_attributes={key: None}),
        span(traces["none"], "f4", AT, project_id=F),
        span(
            traces["eval"], "f5", AT, project_id=F,
            span_attributes={"eval_attributes": {key: call, "score": 1}},
        ),
        span(traces["none"], "f1", AT, project_id=D, span_attributes={key: call}),
    )  # fmt: skip
    assert trace_ids_with_simulator_call_execution_id(F, traces.values()) == {
        traces["text"], traces["list"],
    }  # fmt: skip
    found = spans_by_eval_attribute_call_execution_ids(F, [call, uid("call-2"), *HOSTILE])
    assert list(found) == [call]
    (row,) = found[call]
    assert (row["id"], row["trace_id"]) == ("f5", traces["eval"])
    assert json.loads(row["eval_attributes"]) == {key: call, "score": 1}


# -- the property catalog ----------------------------------------------------------------

WORKSPACE = uid("workspace")
CATALOG_SCOPE = {
    "organization_id": ORG,
    "workspace_id": WORKSPACE,
    "project_ids": [C],
    "agent_definition_id": "",
    "dataset_id": "",
}
# What the index holds for project C: every value its spans ever had.
OBSERVED = {
    "color": ("string", ["red", "Blue", "green 100%", "ghost"]),
    "size": ("number", [1, 2.5, 0]),
    "labels": ("array", ["a", "b", 3, True]),
    "link": ("string", ["https://rec.test/a.wav", "https://rec.test/b.wav"]),
    ODD_KEY: ("string", ["x"]),
    "shape": ("map", []),
}


class NoDefinitions:
    """The application's own properties come from Postgres."""

    def read_page(self, **_):
        return []

    def category_counts(self, **_):
        return {}


@pytest.fixture(scope="module")
def observed(attributed):
    from tracer.services.property_catalog.attribute_catalog_codec import (
        encode_catalog_scalar,
    )

    def rows(key, kind, values, **owner):
        seen = {
            "organization_id": ORG, "workspace_id": WORKSPACE, "project_id": C,
            "source_kind": "custom_attribute", "attribute_key": key,
            "attribute_type": kind,
            "first_seen": AT.strftime("%Y-%m-%d %H:%M:%S.%f"),
            "last_seen": (AT + H).strftime("%Y-%m-%d %H:%M:%S.%f"),
            **owner,
        }  # fmt: skip
        keys = [{**seen, "key_folded": key.casefold()}]
        coded = [encode_catalog_scalar(value) for value in values]
        return keys, [
            {**seen, "value_fingerprint": one.fingerprint, "value_json": one.value_json,
             "value_search_text_folded": one.search_text.casefold()}
            for one in coded
        ]  # fmt: skip

    batches = [rows(key, kind, values) for key, (kind, values) in OBSERVED.items()]
    # Seen again, so every row is there twice; "mixed" with two types.
    batches += batches
    batches += [rows("mixed", "string", ["5"]), rows("mixed", "number", [5])]
    for owner in (
        {"project_id": D},
        {"workspace_id": uid("other-workspace")},
        {"organization_id": OTHER_ORG},
    ):
        batches.append(rows("foreign", "string", ["theirs"], **owner))
        batches.append(rows("color", "string", ["theirs"], **owner))
    attributed.insert_rows(
        "fi_observed_attribute_keys", [row for keys, _ in batches for row in keys]
    )
    attributed.insert_rows(
        "fi_observed_attribute_values", [row for _, values in batches for row in values]
    )
    return attributed


def catalog_keys(size=50, **query):
    from tracer.services.property_catalog.reader import PropertyCatalogReader

    shown, cursor = [], None
    for _ in range(30):
        page = PropertyCatalogReader(
            catalog_database="ignored", definition_source=NoDefinitions()
        ).read_page(
            scope=CATALOG_SCOPE, query=query, page_size=size, cursor_token=cursor,
            include_counts=True,
        )  # fmt: skip
        assert len(page.metrics) <= size
        shown.extend(page.metrics)
        if cursor is None:
            counts = page.category_counts
        cursor = page.next_cursor
        if not page.has_more:
            return shown, counts
    raise AssertionError("the pages do not end")


@pytest.mark.parametrize("size", [1, 3, 50])
def test_the_observed_keys_of_the_catalog(observed, ours, size):
    shown, counts = catalog_keys(size)
    names = [metric["name"] for metric in shown]
    assert names == sorted([*OBSERVED, "mixed"], key=lambda key: (key.casefold(), key))
    assert counts["custom_attribute"] == counts["all"] == 7


def test_the_catalogs_filters(observed, ours):
    def names(**query):
        shown, counts = catalog_keys(**query)
        assert counts["all"] == len(shown)
        return {metric["name"] for metric in shown}

    assert names(role="metric") == {"size"}
    assert names(role="dimension") == {*OBSERVED, "mixed"} - {"size"}
    assert names(search="OL") == {"color"}
    assert names(search="%_") == {ODD_KEY}
    for text in HOSTILE:
        assert names(search=text) == set()


def catalog_values(key, *, size=50, **query):
    from tracer.services.property_catalog.value_reader import (
        PropertyCatalogValueReader,
    )

    shown, cursor = [], None
    for _ in range(30):
        page = PropertyCatalogValueReader(catalog_database="ignored").read_page(
            scope=CATALOG_SCOPE,
            query={"property_id": f"custom_attribute:{key}", "source": "traces", **query},
            page_size=size,
            cursor_token=cursor,
        )
        assert page.complete
        assert len(page.values) <= size
        shown.extend(page.values)
        cursor = page.next_cursor
        if not page.has_more:
            return shown
    raise AssertionError("the pages do not end")


@pytest.mark.parametrize("size", [1, 2, 50])
def test_the_observed_values_of_the_catalog(observed, ours, withheld, size):
    def values(key, **query):
        found = catalog_values(key, size=size, **query)
        assert all(value.first_seen == AT for value in found)
        return sorted((value.attribute_type, str(value.value)) for value in found)

    # Only a deleted span held "ghost".
    assert values("color") == [
        ("string", "Blue"), ("string", "green 100%"), ("string", "red"),
    ]  # fmt: skip
    assert values("size") == [("number", "0"), ("number", "1"), ("number", "2.5")]
    assert values("mixed") == [("number", "5"), ("string", "5")]
    assert values("mixed", attribute_type="number") == [("number", "5")]
    assert values("labels") == [
        ("array", "3"), ("array", "True"), ("array", "a"), ("array", "b"),
    ]  # fmt: skip
    assert values(ODD_KEY) == [("string", "x")]
    assert values("shape") == values("foreign") == []
    assert values("color", search="RE") == [("string", "green 100%"), ("string", "red")]
    assert values("link") == [
        ("string", "https://rec.test/a.wav"), ("string", "https://rec.test/b.wav"),
    ]  # fmt: skip
    withheld.add(C1)
    assert values("link") == [("string", "https://rec.test/a.wav")]
    withheld.add(C2)
    assert values("link") == []
    for text in HOSTILE:
        assert values("color", search=text) == []


def test_a_catalog_read_that_fails(observed, ours, withheld, monkeypatch):
    from tracer.services import simulation_recordings as recordings
    from tracer.services.property_catalog import live_values
    from tracer.services.property_catalog.reader import (
        ObservedRead,
        PropertyCatalogUnavailable,
        observed_table,
    )
    from tracer.services.property_catalog.value_reader import (
        PropertyCatalogValueReader,
        PropertyCatalogValueUnavailable,
    )

    assert observed_table("any", "observed_attribute_keys") == "fi_observed_attribute_keys"
    with pytest.raises(ValueError):
        observed_table("any", "spans; DROP TABLE spans")
    with pytest.raises(PropertyCatalogUnavailable):
        ObservedRead().execute("SELECT no_such_function()", {}, 1)
    with pytest.raises(PropertyCatalogUnavailable):
        ObservedRead().execute("SELECT 1 UNION ALL SELECT 2", {}, 1)

    class Broken:
        def execute(self, *_args, **_kwargs):
            raise TrajectDbError("down")

    query = {"property_id": "custom_attribute:color", "source": "traces"}
    with pytest.raises(PropertyCatalogValueUnavailable):
        PropertyCatalogValueReader(Broken()).read_page(
            scope=CATALOG_SCOPE, query=query, page_size=5
        )

    # Asking the spans is an extra: without an answer the index is served, and the
    # page says that it was not checked.
    def refused(*_args, **_kwargs):
        raise TrajectDbError("down")

    monkeypatch.setattr(live_values, "_found", refused)
    page = PropertyCatalogValueReader().read_page(
        scope=CATALOG_SCOPE, query=query, page_size=5
    )
    assert {value.value for value in page.values} == set(OBSERVED["color"][1])
    assert not page.complete

    # A URL that could not be checked is left out, and the page says so.
    withheld.add(C1)

    def unread(*_args, **_kwargs):
        raise recordings.TraceEvidenceUnavailable("down")

    monkeypatch.setattr(recordings, "read_trace_evidence", unread)
    page = PropertyCatalogValueReader().read_page(
        scope=CATALOG_SCOPE,
        query={**query, "property_id": "custom_attribute:link"},
        page_size=5,
    )
    assert (page.values, page.complete) == ((), False)


# -- the error feed ------------------------------------------------------------------------


def test_the_roots_a_feed_row_shows(ours):
    from tracer.queries import feed

    traces, roots = feed._member_traces_and_roots([T1, T4, T5], A)
    # T4 has no root, so it gets no row.
    assert list(traces) == [T1, T5]
    assert traces[T1].input == '{"q": "Where is my ORDER?"}'
    assert (traces[T1].output, traces[T1].created_at) == ("On its way", D1)
    assert isinstance(roots[T1], TrajectDbSpan)
    kept = feed._resolve_member_traces([T4], A, include_unavailable=True)
    assert (kept[T4].input, kept[T4].created_at) == (None, None)
    assert set(feed._resolve_member_traces([T1, T4], A, ids_only=True)) == {T1}
    assert feed._member_traces_with_rows([T5, T4, T1], A) == [T5, T1]
    # The same trace id in another project is another trace.
    preview = feed._ch_trace_preview(T1, A)
    assert (preview.input, preview.output) == (traces[T1].input, "On its way")
    assert feed._ch_trace_preview(T1, B).input == "secret of b"
    assert feed._ch_trace_preview(T4, A) is None
    assert feed._root_input_texts([T1, T2, T4], A) == {T1: traces[T1].input, T2: "second"}


def test_the_numbers_of_a_feed_row(ours):
    from tracer.queries import feed

    traces = [T1, T2, T3]
    # As ``test_totals_of_traces``: every span counts, a summary too.
    assert feed._get_trace_totals_batch(traces, A) == {
        T1: (5000, 10, 5), T2: (1000, 14, 6), T3: (1000, 60, 12),
    }  # fmt: skip
    costs = feed._get_trace_costs_batch(traces, A)
    assert (costs[T1], costs[T2], costs[T3]) == (0.25, None, 1.5)
    assert feed._users_affected_in_window([T1, T2, T5], A) == 2
    assert feed._users_affected_in_window([], A) == 0


def test_the_sessions_of_an_issue(ours):
    from tracer.queries import feed

    assert feed._session_traces_map([SESSION, LONE_SESSION], A) == {
        SESSION: [T2, T1], LONE_SESSION: [T5],
    }  # fmt: skip
    assert feed._session_rep_trace_map([SESSION], A) == {SESSION: T2}
    members = {
        (T1, None, "issue-1", A), (T2, None, "issue-1", A), (T3, None, "issue-1", A),
        (None, LONE_SESSION, "issue-2", A),
    }  # fmt: skip
    # T1 and T2 are of one merged session, T3 of none.
    assert feed._fetch_sessions_batch(members) == {"issue-1": 1, "issue-2": 1}
    assert feed._fetch_users_affected_batch(members) == {"issue-1": 1, "issue-2": 1}


def test_the_search_of_an_issues_traces(ours):
    from tracer.queries import feed

    def search(text, need=10, traces=(T1, T2, T3, T5)):
        return feed._search_member_traces(list(traces), text, project_id=A, need=need)

    assert search("my order") == ([T1], True)
    # The transcript of this call does not say who spoke, so its row shows none
    # of it, and what a row does not show is no match.
    assert search("refund") == ([], True)
    assert search(T3[:13].upper()) == ([T3], True)
    assert search("secret of b") == ([], True)
    for text in HOSTILE:
        assert search(text) == ([], True)


def test_the_traces_an_eval_issue_is_a_share_of(fielded, ours):
    from tracer.models.trace_error_analysis import ClusterSource
    from tracer.queries import feed

    def total(*window):
        return feed._project_scope_total(E, ClusterSource.EVAL, *window)

    # Roots by when they arrived, a minute after each began.
    assert total(FIELDS_AT, FIELDS_AT + 90 * M) == 2
    assert total(FIELDS_AT) == 3
    assert total(FIELDS_AT + 3 * H) == 0


def test_the_spans_a_finding_names(ours, monkeypatch):
    from tracer.queries import feed
    from tracer.services import simulation_recordings as recordings

    monkeypatch.setattr(feed, "_omega_findings_to_reel", lambda *_: [{"span": "llm1"}])
    read = feed._finding_span_context
    found = read({T1: ["a finding"]}, A)
    assert list(found) == [(T1, "llm1")]
    row = found[(T1, "llm1")]
    assert (row["name"], row["output"]) == ("answer", "fine")
    assert row["attrs_string"]["gen_ai.request.model"] == "gpt-4o"

    def broken(*_args, **_kwargs):
        raise TrajectDbError("down")

    monkeypatch.setattr(feed, "get_reader", broken)
    with pytest.raises(recordings.TraceEvidenceUnavailable):
        read({T1: ["a finding"]}, A)


def test_the_recording_gate_of_the_feed(ours, withheld):
    from tracer.queries import feed

    withheld.add(T1)
    gate = feed._feed_recording_gate(object(), A, [T1, T2], also=[T3])
    assert [gate.withholds_trace(trace) for trace in (T1, T2, T3)] == [True, False, False]


def test_the_spans_the_scanner_and_the_analysis_read(ours):
    from types import SimpleNamespace

    from tracer.queries.error_analysis import TraceErrorAnalysisDB
    from tracer.queries.trace_scanner import fetch_trace_data

    # T5 is a simulated call, which the scanner leaves out.
    scanned = fetch_trace_data([T4, T5, uid("no trace"), T1], A, refused=[])
    assert [trace.trace_id for trace in scanned] == [T4, T1]
    assert [span.span_id for span in scanned[0].spans] == ["orphan"]
    (root,) = scanned[1].spans
    assert (root.span_name, root.duration) == ("checkout", "PT5.0S")
    assert root.span_attributes["input.value"] == '{"q": "Where is my ORDER?"}'
    (answer,) = root.child_spans
    assert answer.span_attributes["llm.model_name"] == "gpt-4o"
    assert [span.span_name for span in answer.child_spans] == ["lookup_order"]

    analysis = TraceErrorAnalysisDB()
    assert ids(analysis.get_all_spans(T1, project_id=A)) == ["r1", "llm1", "tool1"]
    failed = analysis.get_error_spans_for_trace(SimpleNamespace(id=T1, project_id=A))
    assert ids(failed) == ["tool1"]
    assert analysis.get_error_spans_for_trace(SimpleNamespace(id=T1)) == []
    (used,) = [
        row for row in analysis.get_tool_usage_patterns(A, D1)
        if row["name"] == "lookup_order"
    ]  # fmt: skip
    assert (used["usage_count"], used["error_count"], used["avg_latency"]) == (1, 1, 1000)
