"""The last readers that left ClickHouse, on a real TrajectDB: the eval contexts and
mappings, the continuous-eval candidates, the root inputs of scanned traces, the
vector stores and the closing step of the recording backfill.

Most of these catch a failed read and go on with nothing, and TrajectDB answers an
unknown column with NULL. So every test compares contents worked out by hand.
Another project holds copies of the first one's ids.

    pytest --noconftest tracer/services/trajectdb/tests/test_w4_leftovers_live.py

The server is started here on 127.0.0.1:14467 (``TRAJECTDB_W4_PORT``), or on a free
port when that one is taken, and is killed with its data at the end. Postgres is not
used: what the code would read there is given by the tests.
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
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.test")

import django

django.setup()

from tracer.services.trajectdb.apply_schema import main as apply_schema
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.errors import TrajectDbError
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.writers.adapter import SPAN_FIELDS, epoch_ns, span_row

BINARY = (
    os.environ.get("TRAJECTDB_BINARY")
    or os.environ.get("TRAJECTDB_TEST_BINARY")
    or shutil.which("trajectdb")
    or ""
)
PORT = int(os.environ.get("TRAJECTDB_W4_PORT", "14467"))
DATA = Path("/tmp/fagi-tdb-w4left-test")

D1 = datetime(2026, 12, 1, 10, tzinfo=UTC)
S = timedelta(seconds=1)
M = timedelta(minutes=1)
H = timedelta(hours=1)


def uid(name: str) -> str:
    """A stable UUID for ``name``."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"ws-w4-leftovers/{name}"))


A, B = uid("project-a"), uid("project-b")
# FIRST ran before SECOND, and its id sorts after it.
SECOND, FIRST = sorted((uid("trace-1"), uid("trace-2")))
LONE = uid("trace-lone")
SESSION, USER = uid("session"), uid("user")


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
    url = f"http://127.0.0.1:{port}"
    with log.open("w") as output:
        process = subprocess.Popen(
            [BINARY, "serve", "--data", str(data / "db")]
            + ["--bind", f"127.0.0.1:{port}"]
            + ["--health-bind", f"127.0.0.1:{_free_port()}"]
            + ["--max-query-memory-mb", "512", "--wal-fsync-every", "0"],
            stdout=output,
            stderr=subprocess.STDOUT,
            env=env,
        )
    client = TrajectDbClient(url, timeout_seconds=20)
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
        assert apply_schema(["--url", url]) == 0
        yield SimpleNamespace(client=client, url=url, folder=data / "db")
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
        "org_id": uid("org"),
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


def store(client: TrajectDbClient, *spans: dict[str, Any], arrived=None) -> None:
    client.insert_rows(
        "spans",
        [
            span_row(s, ingested_at_ns=epoch_ns(arrived or s["created_at"] + M))
            for s in spans
        ],
    )


TALK = {"trace_session_id": SESSION, "end_user_id": USER}
SPANS = (
    span(
        FIRST,
        "root",
        D1,
        name="checkout",
        observation_type="agent",
        latency_ms=5000,
        input="Where is my order?",
        output="On its way",
        span_attributes={"user.id": "ann", "items": [{"sku": "x-1"}, {"sku": "x-2"}]},
        **TALK,
    ),
    span(
        FIRST,
        "answer",
        D1 + S,
        parent_span_id="root",
        observation_type="llm",
        model="gpt-4o",
        prompt_tokens=10,
        completion_tokens=5,
        cost=0.25,
        input="the question",
        output="the answer",
        **TALK,
    ),
    span(
        FIRST,
        "lookup",
        D1 + 2 * S,
        parent_span_id="answer",
        observation_type="tool",
        status="ERROR",
        status_message="order service is down",
        input='{"id": 7}',
        output="timeout",
        span_attributes={
            "tool.name": "lookup_order",
            "gen_ai.tool.call.id": "call-1",
            "tool.arguments": "secret",
        },
        **TALK,
    ),
    span(
        SECOND,
        "root-2",
        D1 + H,
        name="refund",
        observation_type="agent",
        input="Refund it",
        output="Done",
        **TALK,
    ),
    span(LONE, "lone", D1, input="", span_attributes={"input.value": "from the bag"}),
    # Another customer with the same trace, span and session ids.
    span(
        FIRST,
        "root",
        D1 - H,
        project_id=B,
        org_id=uid("other-org"),
        input="not yours",
        output="not yours",
        **TALK,
    ),
    span(FIRST, "extra", D1, project_id=B, org_id=uid("other-org"), **TALK),
)


@pytest.fixture(scope="module")
def server():
    with _server() as running:
        client = running.client
        store(client, *SPANS)
        client.insert_rows(
            "curated_trace_sessions",
            [
                {
                    "project_id": A,
                    "trace_session_id": SESSION,
                    "external_session_id": "order-7",
                    "first_seen": "2026-12-01 10:00:00.000000",
                    "version": 1,
                    "is_deleted": 0,
                }
            ],
        )
        yield running


@pytest.fixture
def db(server, monkeypatch):
    """The server, as every client the application asks for."""
    from tracer.services import trajectdb
    from tracer.services.trajectdb import client as client_module
    from tracer.services.trajectdb import query_service, span_reader
    from tracer.services.trajectdb import trace_session_dict_reader as sessions

    for module in (trajectdb, client_module, query_service, span_reader):
        monkeypatch.setattr(
            module,
            "get_trajectdb_client",
            lambda role="app": server.client,
            raising=False,
        )
    # Bookmarks and renames are in Postgres.
    monkeypatch.setattr(sessions, "_overlays", lambda *_: {})
    return server.client


@pytest.fixture
def down(db, monkeypatch):
    """Nobody answers the readers."""
    from tracer.services.trajectdb import span_reader

    nowhere = TrajectDbClient(f"http://127.0.0.1:{_free_port()}", timeout_seconds=1)
    monkeypatch.setattr(span_reader, "get_trajectdb_client", lambda role="app": nowhere)


@pytest.fixture
def no_trace_rows(monkeypatch):
    """The collector writes no trace to Postgres."""
    from tracer.models.trace import Trace

    none = SimpleNamespace(filter=lambda **_: Trace.no_workspace_objects.none())
    monkeypatch.setattr(Trace, "objects", none)


def _trace(trace_id: str = FIRST, project_id: str = A):
    from tracer.services.trajectdb.eval_loader import get_trace

    return get_trace(trace_id, project_id=project_id)


def _session(project_id: str = A) -> SimpleNamespace:
    return SimpleNamespace(
        id=SESSION, project_id=project_id, name="talk", bookmarked=False, created_at=D1
    )


def _template():
    from model_hub.models.evals_metric import EvalTemplate

    return EvalTemplate(id=uuid.uuid4(), name="judge", config={})


# -- eval.py: what the judge is told ---------------------------------------------------------


@pytest.mark.parametrize("digest", [False, True])
def test_the_trace_context_describes_the_projects_own_spans(db, digest):
    from tracer.utils.eval import build_trace_context

    context = build_trace_context(_trace(), anchor_span_id="lookup", digest=digest)

    assert [s["id"] for s in context["spans"]] == ["root", "answer", "lookup"]
    assert (context["span_count"], context["error_count"]) == (3, 1)
    assert (context["total_tokens"], context["total_cost"]) == (15, 0.25)
    assert context["total_latency_ms"] == 7000
    assert (context["span_id"], context["has_error"]) == ("lookup", True)
    assert context["span_evidence_available"] is True
    evidence = {s["id"]: s["tool_call_evidence"] for s in context["spans"]}
    assert evidence["lookup"] == {
        "tool.name": "lookup_order",
        "gen_ai.tool.call.id": "call-1",
    }
    if digest:
        shown = {e["span_id"]: e for e in context["span_io"]["entries"]}
        assert shown["root"]["input"] == "Where is my order?"
        assert shown["lookup"]["output"] == "timeout"
        assert shown["lookup"]["status_message"] == "order service is down"
        assert context["span_io"]["truncated"] is False


def test_a_capped_trace_context_says_so(db, monkeypatch):
    from tracer.utils import eval as evals

    monkeypatch.setattr(evals, "TRACE_CONTEXT_SPAN_READ_CAP", 2)
    context = evals.build_trace_context(_trace(), digest=True)
    # The tool span first, then the agent before the model call.
    assert [s["id"] for s in context["spans"]] == ["root", "lookup"]
    assert context["span_read_truncated"].startswith("truncated: 2 of 3 spans")


@pytest.mark.parametrize("digest", [False, True])
def test_the_session_context_covers_every_trace(db, no_trace_rows, digest):
    from tracer.utils.eval import build_session_context

    context = build_session_context(_session(), digest=digest)

    assert context["trace_count"] == 2
    assert [t["id"] for t in context["traces"]] == [FIRST, SECOND], "by start"
    assert [t["name"] for t in context["traces"]] == ["checkout", "refund"]
    assert [t["span_count"] for t in context["traces"]] == [3, 1]
    assert (context["total_spans"], context["error_count"]) == (4, 1)
    assert (context["total_tokens"], context["total_cost"]) == (15, 0.25)
    assert context["duration_seconds"] == 3601
    if digest:
        inputs = {e["span_id"]: e["input"] for e in context["span_io"]["entries"]}
        assert inputs["root-2"] == "Refund it"
        assert "not yours" not in inputs.values()


def test_a_spans_trace_leads_to_its_session(db):
    from tracer.utils.eval import eval_session_for_trace

    session = eval_session_for_trace(FIRST, A)
    assert (str(session.id), session.name) == (SESSION, "order-7")
    assert session.created_at == D1
    assert eval_session_for_trace(LONE, A) is None


# -- eval.py: mappings --------------------------------------------------------------------------


def test_the_anchor_is_the_projects_root(db):
    from tracer.utils.eval import _find_anchor_span

    anchor = _find_anchor_span(_trace())
    assert (anchor.id, anchor.input) == ("root", "Where is my order?")
    assert _find_anchor_span(SimpleNamespace(id=uid("none"), project_id=A)) is None


def test_the_anchor_without_a_root_is_the_earliest_span(db):
    from tracer.utils.eval import _find_anchor_span

    trace = uid("trace-rootless")
    store(
        db,
        span(trace, "later", D1 + S, parent_span_id="lost"),
        span(trace, "earlier", D1, parent_span_id="lost"),
    )
    assert _find_anchor_span(SimpleNamespace(id=trace, project_id=A)).id == "earlier"


def test_a_trace_mapping_reads_columns_and_overflow_attributes(db):
    from tracer.utils.eval import resolve_trace_mapping_lean_first

    assert resolve_trace_mapping_lean_first(
        {
            "question": "spans.first.input",
            "tool": "spans.2.tool.name",
            "sku": "spans.0.items.1.sku",
            "items": "spans.first.items",
            "answer": "spans.1.output",
        },
        _trace(),
        _template(),
    ) == {
        "question": "Where is my order?",
        "tool": "lookup_order",
        "sku": "x-2",
        "items": json.dumps([{"sku": "x-1"}, {"sku": "x-2"}]),
        "answer": "the answer",
    }


def test_a_mapping_to_the_latency_fields_reads_the_spans_duration(db):
    """Both are milliseconds, as the ingest path stores them in Postgres."""
    from tracer.utils.eval import resolve_trace_mapping_lean_first

    assert resolve_trace_mapping_lean_first(
        {"latency": "spans.first.latency_ms", "response": "spans.first.response_time"},
        _trace(),
        _template(),
    ) == {"latency": "5000", "response": "5000.0"}


def test_a_span_without_a_duration_has_no_response_time(db):
    from tracer.services.trajectdb.eval_loader import get_observation_span

    trace = uid("latency")
    store(
        db,
        # The server stores a span without an end as one that ended at its start.
        {**span(trace, "running", D1, latency_ms=0), "end_time": None},
        span(trace, "instant", D1, latency_ms=0),
        span(trace, "timed", D1, latency_ms=250),
    )

    def fields(span_id: str) -> tuple[int | None, float | None]:
        found = get_observation_span(span_id, project_id=A)
        return found.latency_ms, found.response_time

    assert fields("running") == (0, None)
    assert fields("instant") == (0, None)
    assert fields("timed") == (250, 250.0)


def test_a_filters_witness_is_found_by_its_whole_identity(db):
    from tracer.utils.eval import resolve_trace_mapping_lean_first

    witness = {
        "filter_ordinal": 0,
        "column_id": "tool.name",
        "project_id": A,
        "trace_id": FIRST,
        "span_id": "lookup",
        "start_time": (D1 + 2 * S).isoformat(),
    }

    def resolve(**changed):
        return resolve_trace_mapping_lean_first(
            {"tool": "filter_spans.0.tool.name"},
            _trace(),
            _template(),
            filter_witnesses=[{**witness, **changed}],
        )

    assert resolve() == {"tool": "lookup_order"}
    with pytest.raises(ValueError, match="resolved safely"):
        resolve(start_time=D1.isoformat())


def test_a_session_mapping_walks_the_traces_in_the_order_they_ran(db):
    from tracer.utils.eval import resolve_session_mapping_lean_first

    found = resolve_session_mapping_lean_first(
        {
            "opening": "traces.0.spans.first.input",
            "sku": "traces.first.spans.first.items.0.sku",
            "last": "traces.last.output",
            "talk": "transcript",
        },
        _session(),
        _template(),
    )
    assert (found["opening"], found["sku"]) == ("Where is my order?", "x-1")
    assert found["last"] == "Done"
    assert found["talk"].index("Where is my order?") < found["talk"].index("Refund it")
    assert "not yours" not in found["talk"]


def test_a_session_mapping_keeps_to_its_limits(db):
    from tracer.utils.eval import (
        SessionMappingLimitExceeded,
        _process_session_mapping,
        session_mapping_limits,
    )

    mapping = {"opening": "traces.0.spans.first.input"}
    for limits in ({"max_traces": 1}, {"max_spans": 2}):
        with session_mapping_limits(**limits), pytest.raises(SessionMappingLimitExceeded):
            _process_session_mapping(mapping, _session(), _template())


# -- eval.py: a store that does not answer ---------------------------------------------------------


def test_a_failed_read_is_never_an_empty_trace(down, no_trace_rows):
    from tracer.services.trajectdb.eval_loader import EvalTelemetryReadError
    from tracer.utils import eval as evals

    trace = SimpleNamespace(id=FIRST, project_id=A, name="", created_at=None)
    assert evals.build_trace_context(trace, digest=True) is None
    assert evals.build_session_context(_session(), digest=True) is None
    with pytest.raises(EvalTelemetryReadError):
        evals._find_anchor_span(trace)
    with pytest.raises(EvalTelemetryReadError):
        evals.resolve_trace_mapping_lean_first(
            {"q": "spans.first.input"}, trace, _template()
        )
    with pytest.raises(EvalTelemetryReadError):
        evals.resolve_session_mapping_lean_first(
            {"q": "transcript"}, _session(), _template()
        )


def test_only_the_engine_tries_an_unanswered_read_again(monkeypatch):
    from tracer.services.eval_tasks import entries
    from tracer.services.trajectdb.errors import (
        TrajectDbConnectionError,
        TrajectDbQueryError,
    )
    from tracer.services.trajectdb.eval_loader import EvalTelemetryReadError
    from tracer.utils.eval import _deferred_input_error

    unanswered = TrajectDbConnectionError("nobody there")
    monkeypatch.setattr(entries, "in_engine_write_mode", lambda: True)
    assert isinstance(_deferred_input_error(unanswered), EvalTelemetryReadError)
    assert isinstance(
        _deferred_input_error(EvalTelemetryReadError("x")), EvalTelemetryReadError
    )
    assert _deferred_input_error(TrajectDbQueryError("bad statement")) is None
    assert _deferred_input_error(ValueError("bad input")) is None
    monkeypatch.setattr(entries, "in_engine_write_mode", lambda: False)
    assert _deferred_input_error(unanswered) is None


# -- continuous_candidates.py ------------------------------------------------------------------------


@pytest.fixture(params=[False, True], ids=["fast", "workflow"])
def discover(db, request):
    """``discover_continuous_candidates`` for one project, on both of its paths."""
    from tracer.selectors.eval_tasks import continuous_candidates as candidates

    def run(row_type, project, *, filters=(), floor, ceiling, rate=100):
        budget = None
        if request.param:
            budget = candidates.ContinuousWorkflowReadBudget(
                row_type=row_type, deadline_seconds=60
            )
        return candidates.discover_continuous_candidates(
            TrajectDbQueryService(db),
            project_id=project,
            row_type=row_type,
            filters=list(filters),
            floor=floor,
            ceiling=ceiling,
            salt="task",
            sampling_rate=rate,
            deadline_seconds=60,
            workflow_budget=budget,
        )

    return run


def test_the_rows_that_arrived_are_candidates(db, discover):
    project, session = str(uuid.uuid4()), str(uuid.uuid4())
    old, new = str(uuid.uuid4()), str(uuid.uuid4())
    late = D1 + 24 * H
    ours = {"project_id": project, "trace_session_id": session}
    store(db, span(old, "old-root", D1, **ours))
    store(
        db,
        span(new, "new-root", D1, **ours),
        span(new, "new-child", D1 + S, parent_span_id="new-root", **ours),
        arrived=late,
    )
    window = {"floor": late - M, "ceiling": late + M}

    assert discover("traces", project, **window).public_ids == (new,)
    assert discover("spans", project, **window).public_ids == ("new-child", "new-root")
    assert discover("sessions", project, **window).public_ids == (session,)
    voice = discover("voiceCalls", project, **window)
    assert (voice.classifier_ids, voice.public_ids) == ((new,), ("new-root",))
    assert discover("traces", str(uuid.uuid4()), **window).public_ids == ()
    assert discover("traces", project, rate=0, **window).public_ids == ()


def _remap(db, table: str, *pairs: tuple[str, str], at: datetime = D1) -> None:
    db.insert_rows(
        table,
        [{"old_id": old, "new_id": new, "version": epoch_ns(at)} for old, new in pairs],
    )


def test_a_merged_session_is_known_by_its_smallest_old_id(db, monkeypatch):
    from tracer.selectors.eval_tasks import continuous_candidates as candidates

    first, second, new, alone = sorted(str(uuid.uuid4()) for _ in range(4))
    # The new id sorts before both old ones in the other group.
    low, third, fourth = sorted(str(uuid.uuid4()) for _ in range(3))
    _remap(
        db,
        "trace_session_id_remap",
        (first, new),
        (second, new),
        (fourth, low),
        (third, low),
    )

    def resolve(*ids):
        return candidates._resolve_session_ids(
            candidates._trajectdb_reader(TrajectDbQueryService(db)),
            ids,
            budget=candidates._ReadBudget(time.monotonic() + 30),
        )

    assert resolve(alone) == (alone,)
    assert resolve(first) == resolve(second) == resolve(new) == (first,)
    assert resolve(second.upper()) == (first,)
    assert resolve(low) == resolve(fourth) == (third,)
    assert resolve(new, second, alone, fourth) == tuple(sorted((first, alone, third)))
    assert resolve() == ()
    monkeypatch.setattr(candidates, "_CANDIDATE_ID_BATCH_SIZE", 1)
    assert resolve(new, second, alone) == tuple(sorted((first, alone)))


def test_a_remap_counts_when_its_newest_row_is_in_the_window(db):
    """A replaced row is not read, though no statement here says ``FINAL``."""
    from tracer.selectors.eval_tasks import continuous_candidates as candidates

    # A time of its own, for the tables are shared.
    then = D1 + 1000 * H
    moved, kept, new, newer = (str(uuid.uuid4()) for _ in range(4))
    table = "end_user_id_remap"
    _remap(db, table, (moved, new), (kept, new), at=then)
    _remap(db, table, (moved, newer), at=then + H)

    def changed(floor, ceiling):
        return candidates._read_changed_remap_ids(
            candidates._trajectdb_reader(TrajectDbQueryService(db)),
            table=table,
            floor=floor,
            ceiling=ceiling,
            budget=candidates._ReadBudget(time.monotonic() + 30),
        )

    assert set(changed(then - M, then + M)) == {kept, new}
    assert set(changed(then + M, then + 2 * H)) == {moved, newer}


def test_the_spans_of_a_merged_user_are_candidates(db, discover):
    project, trace, user, new = (str(uuid.uuid4()) for _ in range(4))
    then = D1 + timedelta(days=100, seconds=uuid.uuid4().int % 10**6)
    store(db, span(trace, "u-root", D1, project_id=project, end_user_id=user))
    _remap(db, "end_user_id_remap", (user, new), at=then)
    by_user = {"column_id": "user_id", "filter_config": {"col_type": "TEXT"}}
    window = {"floor": then - S, "ceiling": then + S}

    found = discover("traces", project, filters=[by_user], **window)
    assert found.classifier_ids == (trace,)
    assert discover("traces", project, **window).classifier_ids == ()


# -- scan_clustering.py ----------------------------------------------------------------------------------


def test_the_input_of_a_scanned_trace_is_its_first_roots(db, monkeypatch):
    from tracer.queries import scan_clustering

    scanned = [(FIRST, True), (SECOND, False), (LONE, False), (uid("gone"), False)]
    rows = SimpleNamespace(
        filter=lambda **_: SimpleNamespace(values_list=lambda *_: scanned)
    )
    monkeypatch.setattr(scan_clustering.TraceScanResult, "objects", rows)

    unscanned = uid("unscanned")
    found = scan_clustering.get_trace_input_data(
        [FIRST, SECOND, LONE, uid("gone"), unscanned], A
    )
    assert [(f.trace_id, f.input_text, f.has_issues) for f in found] == [
        (FIRST, "Where is my order?", True),
        (SECOND, "Refund it", False),
        (LONE, "from the bag", False),
    ]


# -- tdb_vector.py -----------------------------------------------------------------------------------------


@pytest.fixture
def vectors(server):
    from agentic_eval.core.database.tdb_vector import TrajectDBVectorDB

    store_ = TrajectDBVectorDB(config={"url": server.url, "api_key": ""})
    for table in ("feedbacks", "syn", "ground_truths"):
        store_.create_table(table)
    yield store_
    store_.close()


# An id, and the one a server reads that unescapes it as it was sent.
ODD_IDS = [
    ("a\\b", "a\b"),
    ("dir\\new", "dir\new"),
    ("C:\\temp\\x", "C:\temp\\x"),
    ("it\\'s", "it's"),
    ("two\\\\slashes", "two\\slashes"),
    ("line\nbreak", "linebreak"),
    ("quote's", "quotes"),
    ("ends\\", "ends"),
    ("größe\\n", "größe\n"),
]


@pytest.mark.parametrize("wanted, misread", ODD_IDS)
def test_a_delete_finds_an_id_with_a_backslash(vectors, wanted, misread):
    org, kb = str(uuid.uuid4()), str(uuid.uuid4())
    for file_id in (wanted, misread):
        vectors.upsert_vector(
            "syn",
            kb,
            [1.0] + [0.0] * 383,
            {
                "organization_id": org,
                "file_id": file_id,
                "chunk_id": f"{file_id}/0",
                "chunk_text": "text",
            },
            [],
        )

    def files() -> list[str]:
        rows = vectors._matching_rows("syn", {"organization_id": org}, eval_id=kb)
        return sorted(row["file_id"] for row in rows)

    assert files() == sorted([wanted, misread])
    assert [
        row["file_id"] for row in vectors._matching_rows("syn", {"file_id": [wanted]})
    ] == [wanted], "in a list"

    vectors.mark_file_chunks_deleted("syn", kb, wanted, org)

    assert files() == [misread]


def test_a_list_too_long_for_the_url_finds_the_same_rows(vectors):
    org = str(uuid.uuid4())
    for wanted, misread in ODD_IDS:
        for file_id in (wanted, misread):
            vectors.upsert_vector(
                "syn",
                org,
                [1.0] + [0.0] * 383,
                {"organization_id": org, "file_id": file_id, "chunk_id": file_id},
                [],
            )
    asked = [wanted for wanted, _ in ODD_IDS]
    many = asked + [str(uuid.uuid4()) for _ in range(2000)]

    found = vectors._matching_rows("syn", {"organization_id": org, "file_id": many})

    assert sorted(row["file_id"] for row in found) == sorted(asked)


def test_a_delete_by_a_name_that_is_no_column_is_refused(vectors):
    org, kb = str(uuid.uuid4()), str(uuid.uuid4())
    item = {"organization_id": org, "file_id": "kept", "chunk_id": "kept/0"}
    vectors.upsert_vector("syn", kb, [1.0] + [0.0] * 383, item, [])

    with pytest.raises(ValueError, match="dataset"):
        vectors.mark_deleted_by_metadata(
            "syn", {"organization_id": org, "dataset": "d"}, eval_id=kb
        )

    assert len(vectors._matching_rows("syn", {"organization_id": org})) == 1


@pytest.mark.parametrize("wanted, misread", ODD_IDS)
def test_an_upsert_replaces_the_item_with_a_backslash(vectors, wanted, misread):
    org, template = str(uuid.uuid4()), str(uuid.uuid4())

    def upsert(item: str, vector: list[float]) -> str:
        return vectors.upsert_vector(
            "ground_truths",
            template,
            vector,
            {
                "organization_id": org,
                "workspace_id": "w",
                "column_name": "q",
                "item_id": item,
            },
            ["item_id"],
        )

    kept = upsert(misread, [0.0, 1.0])
    replaced = upsert(wanted, [1.0, 0.0])
    newest = upsert(wanted, [0.5, 0.5])

    rows = vectors._matching_rows("ground_truths", {}, eval_id=template)
    assert {row["id"]: row["item_id"] for row in rows} == {kept: misread, newest: wanted}
    assert vectors.fetch_vector_by_id("ground_truths", replaced) is None
    found = vectors.vector_similarity_search(
        "ground_truths",
        [1.0, 0.0],
        filter_by={"item_id": wanted},
        eval_id=template,
    )
    assert [row[0] for row in found] == [newest]


# -- the recording backfill --------------------------------------------------------------------------------


def test_the_backfill_ends_with_a_reconciled_store(db, server, monkeypatch):
    from tfc.temporal.backfill import minimal_backfill as backfill

    ran = []

    def command(sql, *args, **kwargs):
        result = TrajectDbClient.command(db, sql, *args, **kwargs)
        ran.append((sql, kwargs["idempotency_key"], result.rows[0][:2]))
        return result

    monkeypatch.setattr(db, "command", command)
    project, trace = str(uuid.uuid4()), str(uuid.uuid4())
    url = "https://storage.vapi.ai/rec.wav"
    attributes = {"conversation.recording.stereo": url, "user.id": "ann", "n": 3}
    call = span(
        trace,
        "call",
        D1,
        project_id=project,
        input="hello",
        span_attributes=attributes,
        **TALK,
    )
    store(db, call)
    inp = backfill.VapiBackfillInput(source="observability", project_id=project)
    (day,) = backfill._project_days(project)
    (pending,) = backfill._pending_spans(inp, day, 10)
    patch = {
        "span": pending,
        "attributes": {"conversation.recording.stereo": "https://ours/rec.wav"},
        "extra": None,
    }
    rows = backfill._patch_rows([patch])
    assert rows[0]["is_deleted"] == 0
    assert rows[0]["_version"] > pending["span_version"]

    before = backfill._whole_spans([patch])
    db.insert_rows("spans", rows)
    backfill._verify_patches(before, [patch])

    backfill.drop_observability_mapping("run", 0)
    backfill.drop_observability_mapping("run", 1)

    done = ("OPTIMIZE TABLE spans FINAL", ("spans", "OPTIMIZED"))
    assert [(sql, answer) for sql, _, answer in ran] == [done, done]
    assert ran[0][1] != ran[1][1], "a repeated key would not run again"
    assert not (server.folder / "lww_unreconciled").exists()
    backfill._verify_patches(before, [patch])
    assert backfill._pending_spans(inp, day, 10) == []


def test_the_closing_step_is_retried_and_then_lets_the_run_end(monkeypatch, db):
    from temporalio.testing import ActivityEnvironment

    from tfc.temporal.backfill import minimal_backfill as backfill
    from tracer.services import trajectdb

    nowhere = TrajectDbClient(f"http://127.0.0.1:{_free_port()}", timeout_seconds=1)
    monkeypatch.setattr(trajectdb, "get_trajectdb_client", lambda role="app": nowhere)
    monkeypatch.setattr(backfill, "RECONCILE_SECONDS", 1)

    def attempt(number: int) -> None:
        environment = ActivityEnvironment()
        environment.info = replace(environment.info, attempt=number)
        environment.run(backfill.drop_observability_mapping, "run", 0)

    with pytest.raises(TrajectDbError):
        attempt(1)
    attempt(backfill.DROP_MAPPING_RETRY_POLICY.maximum_attempts)


# -- all of it ---------------------------------------------------------------------------------------------


def test_none_of_these_modules_names_clickhouses_packages():
    root = Path(__file__).resolve().parents[4]
    # Spelled in parts, so a search of the tree finds no match here.
    names = (".".join(("tracer", "services", "clickhouse")),)
    names += tuple("_".join(("clickhouse", name)) for name in ("connect", "driver"))
    for path in (
        "tracer/utils/eval.py",
        "tracer/selectors/eval_tasks/continuous_candidates.py",
        "tracer/queries/scan_clustering.py",
        "tracer/serializers/public_query.py",
        "tracer/management/commands/_insights_demo_scenarios.py",
        "tracer/utils/trace_scanner.py",
        "agentic_eval/core/database/tdb_vector.py",
        "tfc/temporal/backfill/minimal_backfill.py",
    ):
        text = (root / path).read_text()
        assert not [name for name in names if name in text], path
