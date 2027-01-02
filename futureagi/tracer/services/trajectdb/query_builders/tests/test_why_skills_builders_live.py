"""The Why, Insights, Skills and session evidence statements on a real server.

A 200 proves little here: TrajectDB answers an unknown column, a missing
attribute or an alias-qualified ``(a, b) IN (SELECT ...)`` with NULLs or no
rows. So every statement is run over rows with known contents and its numbers
are compared with ones worked out by hand.

Spans are stored through the application's own row converter
(``writers.adapter.span_row``), and evals in the table ``trajectdb pg-mirror``
makes, by the DDL a real mirror run created.

    pytest --noconftest tracer/services/trajectdb/query_builders/tests/test_why_skills_builders_live.py

The server is started here, on 127.0.0.1:14433 (``TRAJECTDB_CH06_PORT``), or on
a free port when that one is taken, and is killed with its data at the end. A
server that does not start fails the run; it never skips it.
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

import pytest

from tracer.services import simulation_recordings
from tracer.services.read_deadlines.read_deadline import ReadDeadline
from tracer.services.trajectdb import skill_bounds, skill_replay_errors
from tracer.services.trajectdb.apply_schema import SchemaApplier, TrajectDBHTTP
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.errors import TrajectDbRateLimitError
from tracer.services.trajectdb.query_builders import (
    insights_split,
    run_session_evals,
    run_summary,
    session_trace_evidence,
    skill_runtime,
    trace_skills,
    why_behaviour,
    why_compare,
    why_decompose,
    why_events,
    why_series,
)
from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.writers.adapter import span_row

BINARY = (
    os.environ.get("TRAJECTDB_BINARY")
    or os.environ.get("TRAJECTDB_TEST_BINARY")
    or shutil.which("trajectdb")
    or ""
)
PORT = int(os.environ.get("TRAJECTDB_CH06_PORT", "14433"))
DATA = Path("/tmp/fagi-tdb-ch06-test")

D1 = datetime(2026, 12, 1, tzinfo=UTC)
D2 = D1 + timedelta(days=1)
D3 = D1 + timedelta(days=2)
H = timedelta(hours=1)
M = timedelta(minutes=1)


def uid(name: str) -> str:
    """A stable UUID for ``name``."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"ws-ch06/{name}"))


EVAL_DDL = """CREATE TABLE pg_tracer_eval_logger (
    id String, _peerdb_version Int64 DEFAULT 0, _peerdb_is_deleted Int64 DEFAULT 0,
    _peerdb_synced_at String DEFAULT '', created_at Nullable(String),
    updated_at Nullable(String), deleted Nullable(Bool), deleted_at Nullable(String),
    trace_id Nullable(String), observation_span_id Nullable(String),
    trace_session_id Nullable(String), target_type Nullable(String),
    output_bool Nullable(Bool), output_float Nullable(Float64),
    output_str Nullable(String), output_str_list Nullable(String),
    custom_eval_config_id Nullable(String), error Nullable(Bool),
    status Nullable(String), config_hash Nullable(String)
) ENGINE = ReplacingMergeTree(_peerdb_version, _peerdb_is_deleted) ORDER BY id"""


# -- the server ----------------------------------------------------------------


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
    # Parallel workers would race for one port and one directory, and another
    # run may own them: never share or remove those.
    own = "PYTEST_XDIST_WORKER" in os.environ or _taken(PORT) or DATA.exists()
    port = _free_port() if own else PORT
    data = Path(tempfile.mkdtemp(prefix=f"{DATA.name}-", dir="/tmp")) if own else DATA
    data.mkdir(exist_ok=True)
    log = data / "server.log"
    with log.open("w") as output:
        process = subprocess.Popen(
            [BINARY, "serve", "--data", str(data / "db")]
            + ["--bind", f"127.0.0.1:{port}"]
            + ["--health-bind", f"127.0.0.1:{_free_port()}"]
            + ["--allow-insecure-bind", "--max-query-memory-mb", "512"],
            env={**os.environ, "TRAJECTDB_AUTO_COST_ESTIMATION": "false"},
            stdout=output,
            stderr=subprocess.STDOUT,
        )
    try:
        url = f"http://127.0.0.1:{port}"
        client = TrajectDbClient(url, timeout_seconds=20)
        for _ in range(200):
            if process.poll() is not None:
                break
            try:
                client.select_one()
                break
            except Exception:
                time.sleep(0.05)
        else:
            pytest.fail("TrajectDB did not become ready")
        if process.poll() is not None:
            pytest.fail(f"TrajectDB stopped: {log.read_text()[-2000:]}")
        yield url, client
        client.close()
    finally:
        process.kill()
        process.wait(timeout=10)
        shutil.rmtree(data, ignore_errors=True)


@pytest.fixture(scope="module")
def db():
    with _server() as (url, client):
        SchemaApplier(TrajectDBHTTP(url)).apply(
            selected=("001_builtin_extensions.sql", "002_core_tables.sql")
        )
        client.command(EVAL_DDL)
        yield client


# -- rows ------------------------------------------------------------------------


def span(project, trace, name_or_id, start, **fields) -> dict:
    """One ``spans`` row, through the application's converter."""
    latency = fields.pop("latency_ms", 1000)
    stored = {
        "id": name_or_id,
        "project_id": uid(project),
        "trace_id": uid(trace),
        "name": name_or_id,
        "observation_type": "llm",
        "start_time": start,
        "end_time": start + timedelta(milliseconds=latency),
        "latency_ms": latency,
        "status": "OK",
        "created_at": start,
        "updated_at": start,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "cost": 0,
    }
    ingested = fields.pop("ingested_at", start)
    stored.update(fields)
    stored["total_tokens"] = stored["prompt_tokens"] + stored["completion_tokens"]
    if session := fields.get("trace_session_id"):
        stored["trace_session_id"] = session
    return span_row(stored, ingested_at_ns=why_events.to_ns(ingested))


def eval_row(name, config, created, **fields) -> dict:
    """One mirrored eval row, times spelled as the mirror spells them."""
    updated = fields.pop("updated", created)
    row = {
        "id": uid(f"eval/{name}"),
        "_peerdb_version": 1,
        "_peerdb_is_deleted": 0,
        "_peerdb_synced_at": "",
        "created_at": f"{created:%Y-%m-%d %H:%M:%S.%f}+00",
        "updated_at": f"{updated:%Y-%m-%d %H:%M:%S.%f}+00",
        "deleted": False,
        "trace_id": None,
        "observation_span_id": None,
        "trace_session_id": None,
        "target_type": "span",
        "output_bool": None,
        "output_float": None,
        "output_str": None,
        "custom_eval_config_id": uid(config),
        "error": False,
        "status": "completed",
        "config_hash": None,
    }
    row.update(fields)
    return row


def read(db, statement) -> list[dict]:
    """The rows of one ``(sql, params)``; the client raises unless it is 200."""
    return db.query(*statement).as_dicts()


def pick(rows, *columns) -> list[tuple]:
    return [tuple(row[column] for column in columns) for row in rows]


# -- why_events ------------------------------------------------------------------

EVENTS = "events"


@pytest.fixture(scope="module")
def events(db):
    """Two hours of spans with every kind of row a lane must leave out."""
    template = {
        "gen_ai.prompt.template.name": "Greeter",
        "gen_ai.prompt.template.version": "v3",
    }
    voice = {
        why_events.STT_MODEL: "nova",
        why_events.STT_PROVIDER: "deepgram",
        why_events.TTS_MODEL: "sonic",
    }
    rows = [
        span(
            EVENTS,
            "e1",
            "a",
            D1 + 5 * M,
            model="gpt",
            provider="openai",
            prompt_version_id=uid("v1"),
            resource_attributes={"service.version": "1.0"},
        ),
        span(
            EVENTS,
            "e1",
            "b",
            D1 + 6 * M,
            model="gpt",
            provider="openai",
            prompt_version_id=uid("v2"),
            resource_attributes={"service.version": "1.1"},
        ),
        span(EVENTS, "e2", "c", D1 + H + M, model="gpt", span_attributes=template),
        span(EVENTS, "e2", "d", D1 + H + 2 * M, model="duo", provider="azure"),
        span(EVENTS, "e2", "e", D1 + H + 3 * M, model="duo", provider="openai"),
        span(
            EVENTS,
            "e3",
            "f",
            D1 + H,
            observation_type="tool",
            name="Search",
            latency_ms=100,
            status="ERROR",
        ),
        span(
            EVENTS,
            "e3",
            "g",
            D1 + H,
            observation_type="tool",
            name="Search",
            latency_ms=300,
        ),
        # Another tool: names differ only by case.
        span(
            EVENTS,
            "e3",
            "h",
            D1 + H,
            observation_type="tool",
            name="search",
            latency_ms=50,
        ),
        span(EVENTS, "e3", "i", D1 + H, observation_type="tool", name=""),
        span(
            EVENTS,
            "e4",
            "j",
            D1 + H,
            observation_type="chain",
            name="call",
            span_attributes=voice,
        ),
        # Outside the window, on both edges, and another customer's project.
        span(EVENTS, "e5", "k", D1 - timedelta(microseconds=1), model="gpt"),
        span(EVENTS, "e5", "l", D1 + 2 * H, model="gpt"),
        span(
            "elsewhere", "e1", "a", D1 + 5 * M, model="gpt", prompt_version_id=uid("v1")
        ),
    ]
    db.insert_rows("spans", rows)
    # A deleted span: its newest state is a tombstone.
    gone = span(
        EVENTS, "e6", "gone", D1 + 5 * M, model="gpt", prompt_version_id=uid("v1")
    )
    db.insert_rows("spans", [gone])
    db.insert_rows(
        "spans", [{**gone, "is_deleted": 1, "_version": gone["_version"] + 1}]
    )
    # The same span sent again with another model counts once, as it now is.
    db.insert_rows(
        "spans",
        [
            span(
                EVENTS,
                "e2",
                "d",
                D1 + H + 2 * M,
                model="duo",
                provider="azure",
                updated_at=D1 + 3 * H,
            )
        ],
    )
    return uid(EVENTS), D1, D1 + 2 * H


def test_the_server_derives_a_spans_kind_from_its_type(db):
    """The builders select by ``kind``. Were it no longer derived, or were a
    sender able to set it, they would quietly read other spans."""
    types = (
        "tool",
        "chain",
        "llm",
        "retriever",
        "embedding",
        "agent",
        "reranker",
        "unknown",
        "guardrail",
        "evaluator",
        "conversation",
        "internal",
    )
    claims = {
        "kind": "LLM",
        "openinference.span.kind": "TOOL",
        "gen_ai.operation.name": "chat",
    }
    db.insert_rows(
        "spans",
        [
            span(
                "kinds",
                "k",
                f"{kind}-{i}",
                D1,
                observation_type=kind,
                span_attributes=claimed,
            )
            for kind in types
            for i, claimed in enumerate(({}, claims))
        ],
    )
    sql = (
        f"SELECT DISTINCT observation_type, {why_events.IS_LLM}, {why_events.IS_TOOL} "
        "FROM spans WHERE project_id = {project:String}"
    )
    found = db.query(sql, {"project": uid("kinds")}).rows
    assert sorted(found) == sorted(
        (kind, kind == "llm", kind == "tool") for kind in types
    )


def test_prompt_lanes(db, events):
    linked = why_events.timed_rows(read(db, why_events.prompt_linked_query(*events)))
    assert sorted(pick(linked, "hour", "version_id", "n")) == sorted(
        [(D1, uid("v1"), 1), (D1, uid("v2"), 1)]
    )
    unlinked = why_events.timed_rows(
        read(db, why_events.prompt_unlinked_query(*events))
    )
    assert pick(unlinked, "hour", "template_name", "template_version", "n") == [
        (D1 + H, "", "", 2),
        (D1 + H, "Greeter", "v3", 1),
    ]


def test_model_ramp_counts_whole_hours(db, events):
    project, start, end = events
    found = why_events.model_ramp_rows(
        read(db, why_events.model_ramp_query(project, start, end))
    )
    assert pick(found, "hour", "model", "provider", "n") == [
        (D1, "gpt", "openai", 2),
        (D1 + H, "duo", "azure", 1),
        (D1 + H, "duo", "openai", 1),
        (D1 + H, "gpt", "", 1),
    ]
    # An hour the window only starts inside of is not counted; the last one is.
    late = why_events.model_ramp_rows(
        read(db, why_events.model_ramp_query(project, start + M, end - 30 * M))
    )
    assert {row["hour"] for row in late} == {D1 + H}


def test_speech_and_release_ramps(db, events):
    speech = why_events.timed_rows(read(db, why_events.speech_ramp_query(*events)))
    assert pick(speech, "hour", "stt", "stt_provider", "tts", "tts_provider", "n") == [
        (D1 + H, "nova", "deepgram", "sonic", "", 1)
    ]
    release = why_events.release_ramp_rows(
        read(db, why_events.release_ramp_query(*events))
    )
    assert pick(release, "hour", "release", "n") == [
        (D1, "1.0", 1),
        (D1, "1.1", 1),
        (D1 + H, "", 3),
    ]


def test_tool_shift_keeps_case_and_drops_unnamed(db, events):
    tools = why_events.timed_rows(read(db, why_events.tool_shift_query(*events)))
    assert pick(tools, "hour", "tool", "n", "errors") == [
        (D1 + H, "Search", 2, 1),
        (D1 + H, "search", 1, 0),
    ]
    assert tools[0]["p95_ms"] == pytest.approx(290, rel=0.02)
    assert tools[1]["p95_ms"] == pytest.approx(50, rel=0.02)


def test_ran_models_reads_a_bare_name_only_where_one_provider_serves_it(db, events):
    project, start, end = events

    def ran(models, *names):
        predicate, params = why_events.ran_models("names", list(names), start, end)
        sql = f"SELECT {predicate} AS ran FROM (SELECT {{models:Array(String)}} AS models)"
        params.update(project_id=project, models=models)
        return bool(db.query(sql, params).scalar())

    assert ran(["openai/gpt"], "openai/gpt")
    assert ran(["gpt"], "openai/gpt")
    assert not ran(["GPT"], "openai/gpt")
    # Two providers serve "duo": nobody can say whose a bare one is.
    assert not ran(["duo"], "openai/duo")
    assert ran(["openai/duo"], "openai/duo")
    assert not ran([], "openai/gpt")


HASHED = "hashed-eval"


@pytest.fixture(scope="module")
def hashed(db):
    def row(name, at, **fields):
        return eval_row(name, HASHED, at, **{"output_bool": True, **fields})

    db.insert_rows(
        "pg_tracer_eval_logger",
        [
            row(
                "h1", D1 + M, updated=D1 + 9 * M, config_hash="old", trace_id=uid("e1")
            ),
            row(
                "h2",
                D1 + 2 * M,
                updated=D1 + 5 * M,
                config_hash="old",
                trace_id=uid("e2"),
            ),
            row("h3", D1 + 3 * M, config_hash="new", trace_id=uid("e3")),
            row("h4", D1 + H, trace_id=uid("e3"), output_bool=False),
            # None of these is a score.
            row("h5", D1 + M, config_hash="old", deleted=True, trace_id=uid("x")),
            row("h6", D1 + M, config_hash="old", status="pending", trace_id=uid("x")),
            row("h7", D1 + M, config_hash="old", error=True, trace_id=uid("x")),
            row("h8", D1 + M, config_hash="old", output_str="ERROR", trace_id=uid("x")),
            row("h9", D1 - M, config_hash="old", trace_id=uid("x")),
            row("h10", D1 + M, trace_id=None, output_bool=None, output_float=0.5),
        ],
    )
    # Another eval's rows, and a row the app deleted outright.
    db.insert_rows(
        "pg_tracer_eval_logger",
        [
            eval_row("other", "another-eval", D1 + M, output_bool=True),
            {**row("h3-gone", D1 + M, config_hash="old"), "_peerdb_is_deleted": 1},
        ],
    )
    return uid(HASHED), D1, D1 + 2 * H


def test_eval_hashes(db, hashed):
    config, start, end = hashed
    assert db.query(*why_events.eval_hash_column_query()).scalar() == 2
    assert (
        db.query(*why_events.eval_hash_column_query("spans_per_session")).scalar() == 0
    )
    found = why_events.eval_hash_rows(
        read(db, why_events.eval_hash_query([config], start, end))
    )
    assert pick(found, "hour", "config_id", "definition_hash", "n", "first_at") == [
        (D1, config, "", 1, D1 + M),
        (D1, config, "new", 1, D1 + 3 * M),
        (D1, config, "old", 2, D1 + 5 * M),
        (D1 + H, config, "", 1, D1 + H),
    ]
    with pytest.raises(ValueError):
        why_events.eval_hash_query([], start, end)


def test_rescore_sample_pages_through_every_target_once(db, hashed):
    config, start, end = hashed
    targets = why_events.rescore_targets_query(config, start, end, why_events.PASS_FAIL)
    assert pick(read(db, targets), "target_type") == [("span",)]

    db.insert_rows(
        "pg_tracer_eval_logger",
        [
            eval_row(
                f"t{i}",
                "sampled",
                D1 + M,
                output_float=0.1 * (i % 5),
                target_type="trace",
                trace_id=uid(f"sample{i % 7}"),
            )
            for i in range(21)
        ]
        + [
            eval_row(
                "nan",
                "sampled",
                D1 + M,
                output_float=None,
                target_type="trace",
                trace_id=uid("unscored"),
            )
        ],
    )
    seen, after = [], None
    while True:
        page = read(
            db,
            why_events.rescore_sample_query(
                uid("sampled"),
                "traces",
                start,
                end,
                3,
                why_events.SCORE,
                after_row=after,
            ),
        )
        if not page:
            break
        seen += [row["row_id"] for row in page]
        after = seen[-1]
        assert len(seen) < 20
    assert len(seen) == 7
    assert set(seen) == {uid(f"sample{i}") for i in range(7)}


def test_a_result_at_its_cap_is_refused_not_cut(db, events):
    from tracer.services.trajectdb.errors import is_read_budget_error

    sql, params = why_events.model_ramp_query(*events)
    rows = db.query(sql, {**params, "result_rows": 3}).as_dicts()
    with pytest.raises(why_events.ResultTooLarge) as refused:
        why_events.timed_rows(rows, cap=2)
    assert is_read_budget_error(refused.value)


# -- why_series -------------------------------------------------------------------


def test_system_series(db, events):
    project, start, end = events

    def series(metric, bucket="hour", filters=()):
        statement = why_series.system_series_query(
            project, metric, start, end, bucket, filters
        )
        return pick(why_series.series_rows(read(db, statement)), "t", "value", "units")

    # Hour one: two LLM spans. Hour two: three, four tools and the voice call.
    assert series("span_count") == [(D1, 2, 2), (D1 + H, 8, 8)]
    assert series("span_count", "day") == [(D1, 10, 10)]
    assert series("error_rate") == [(D1, 0, 2), (D1 + H, 12.5, 8)]
    assert series("cost") == [(D1, 0, 2), (D1 + H, 0, 8)]
    [(_, p50, _), (_, p95, _)] = series("latency_p50")[:1] + series("latency_p95")[:1]
    assert (p50, p95) == (pytest.approx(1000, rel=0.02), pytest.approx(1000, rel=0.02))
    scoped = [
        {"key": "attr:gen_ai.prompt.template.name", "op": "eq", "value": "GREETER"}
    ]
    assert series("span_count", filters=scoped) == [(D1 + H, 1, 1)]
    missing = [{"key": "attr:no.such.key", "op": "eq", "value": ""}]
    assert series("span_count", filters=missing) == []
    service = [{"key": "service_name", "op": "eq", "value": ""}]
    assert series("span_count", "day", filters=service) == [(D1, 10, 10)]
    with pytest.raises(ValueError):
        why_series.scope_predicate([{"key": "nope", "op": "eq", "value": "x"}])
    with pytest.raises(ValueError):
        why_series.scope_predicate([{"key": "attr:a", "op": "ne", "value": "x"}])


def test_eval_series(db):
    def row(name, at, **fields):
        return eval_row(f"s-{name}", "series-eval", at, **fields)

    db.insert_rows(
        "pg_tracer_eval_logger",
        [
            row("1", D1 + M, output_bool=True, output_float=0.25),
            row("2", D1 + 2 * M, output_bool=False, output_float=0.75),
            row("3", D1 + 3 * M, output_bool=True, output_float=1.0),
            row("4", D1 + 3 * M, output_bool=True, output_float=1.0, status="errored"),
            row("5", D1 + H, status="pending"),
        ],
    )

    def series(output, bucket="hour"):
        statement = why_series.eval_series_query(
            uid("series-eval"), D1, D2, bucket, output
        )
        return pick(why_series.series_rows(read(db, statement)), "t", "value", "units")

    assert series(why_series.PASS_FAIL) == [
        (D1, pytest.approx(200 / 3), 3),
        (D1 + H, None, 0),
    ]
    assert series(why_series.SCORE, "day") == [(D1, pytest.approx(200 / 3), 3)]


# -- why_behaviour ----------------------------------------------------------------


def run(
    project,
    trace,
    start,
    *,
    version=None,
    model="gpt-a",
    provider="openai",
    tokens=(5,),
    tools=(),
    ms=100,
    tool_ms=10,
    error=False,
    entry="agent",
    service="svc",
    cost=0.0,
    release=None,
    rooted=True,
    **fields,
) -> list[dict]:
    """One agent run: a root, its LLM calls under it and their tools under the
    last call. Tools start after the calls."""
    resource = {"service.name": service}
    if release:
        resource["service.version"] = release
    shared = {"resource_attributes": resource, **fields}
    rows = []
    if rooted:
        rows.append(
            span(
                project,
                trace,
                f"{trace}-root",
                start,
                name=entry,
                observation_type="chain",
                latency_ms=2000,
                status="ERROR" if error else "OK",
                **shared,
            )
        )
    calls = [
        span(
            project,
            trace,
            f"{trace}-llm{i}",
            start + (i + 1) * timedelta(seconds=1),
            name=f"plan{i}",
            parent_span_id=f"{trace}-root",
            model=model,
            provider=provider,
            prompt_version_id=version and uid(version),
            completion_tokens=count,
            prompt_tokens=10,
            latency_ms=ms,
            cost=cost,
            **shared,
        )
        for i, count in enumerate(tokens)
    ]
    used = [
        span(
            project,
            trace,
            f"{trace}-tool{i}",
            start + (i + 30) * timedelta(seconds=1),
            name=name,
            observation_type="tool",
            latency_ms=tool_ms,
            parent_span_id=f"{trace}-llm{len(tokens) - 1}"
            if tokens
            else f"{trace}-root",
            **shared,
        )
        for i, name in enumerate(tools)
    ]
    return rows + calls + used


PROMPT_V2 = {"kind": "prompt", "value": uid("v2"), "peers": [uid("v1"), uid("v0")]}


@pytest.fixture(scope="module")
def behaviour(db):
    name = "behaviour"
    rows = [
        *run(name, "a1", D1 + H, version="v1", tools=("Search", "Search")),
        *run(
            name,
            "a2",
            D1 + 2 * H,
            version="v1",
            tokens=(7,),
            tools=("Search", "search"),
        ),
        *run(
            name,
            "a4",
            D1 + 3 * H,
            version="v1",
            tools=("Search", "Search"),
            ms=300,
            tool_ms=30,
        ),
        *run(
            name,
            "b1",
            D1 + 4 * H,
            version="v2",
            tokens=(10, 20),
            tools=("Lookup",),
            error=True,
        ),
        *run(name, "b2", D1 + 5 * H, version="v2", tokens=(30,)),
        *run(name, "a3", D2 + H, version="v1", tokens=(1,)),
        # Another template's version, and no version at all: in neither side.
        *run(name, "x1", D1 + H, version="v9", tools=("Search",)),
        *run(name, "x2", D1 + H, tools=("Search",)),
        # The same trace id in another project.
        *run("behaviour-2", "a1", D1 + H, version="v2", tools=("Other",) * 5),
    ]
    db.insert_rows("spans", rows)
    return uid(name)


def test_measures_by_day_and_side(db, behaviour):
    statement = why_behaviour.measures_query(behaviour, D1, D3, PROMPT_V2)
    found = why_behaviour.measures_rows(read(db, statement))
    assert found == [
        {
            "day": D1,
            "had": False,
            "traces": 3,
            "llm_sum": 3,
            "llm_sq": 3,
            "span_sum": 12,
            "span_sq": 48,
            "token_sum": 17,
            "token_sq": 99,
            "token_llm": 17,
            "errored_sum": 0,
            "tool_sum": (["Search", "search"], [5, 1]),
            "tool_sq": (["Search", "search"], [9, 1]),
        },
        {
            "day": D1,
            "had": True,
            "traces": 2,
            "llm_sum": 3,
            "llm_sq": 5,
            "span_sum": 6,
            "span_sq": 20,
            "token_sum": 60,
            "token_sq": 1800,
            "token_llm": 90,
            "errored_sum": 1,
            "tool_sum": (["Lookup"], [1]),
            "tool_sq": (["Lookup"], [1]),
        },
        {
            "day": D2,
            "had": False,
            "traces": 1,
            "llm_sum": 1,
            "llm_sq": 1,
            "span_sum": 2,
            "span_sq": 4,
            "token_sum": 1,
            "token_sq": 1,
            "token_llm": 1,
            "errored_sum": 0,
            "tool_sum": ([], []),
            "tool_sq": ([], []),
        },
    ]


def test_paths_and_their_median_step_times(db, behaviour):
    statement = why_behaviour.path_query(behaviour, D1, D3, PROMPT_V2, ["2026-12-01"])
    found = why_behaviour.path_rows(read(db, statement))
    # Two of side a's three runs took one path: medians of 100 and 300, 10 and 30.
    assert found == [
        {
            "had": False,
            "path": ["plan0", "Search", "Search"],
            "truncated": False,
            "traces": 2,
            "step_ms": [300, 30, 30],
        },
        {
            "had": True,
            "path": ["plan0"],
            "truncated": False,
            "traces": 1,
            "step_ms": [100],
        },
    ]
    other_day = why_behaviour.path_query(behaviour, D1, D3, PROMPT_V2, ["2026-12-02"])
    assert why_behaviour.path_rows(read(db, other_day)) == [
        {
            "had": False,
            "path": ["plan0"],
            "truncated": False,
            "traces": 1,
            "step_ms": [100],
        }
    ]


def test_a_longer_run_never_pools_with_one_of_exactly_the_cap(db):
    tools = tuple(f"t{i}" for i in range(9))
    rows = [
        *run("paths", "p1", D1 + H, model="gpt-b", tools=tools),
        *run("paths", "p2", D1 + H, model="gpt-b", tools=(*tools, "more")),
        *run("paths", "p3", D1 + H, model="gpt-b", tools=tools[:7]),
        # A bare name is this model: only one provider serves it.
        *run("paths", "p4", D1 + H, model="gpt-b", provider=None, tools=tools),
        *run("paths", "p5", D1 + H, model="gpt-a", tools=("only",)),
    ]
    db.insert_rows("spans", rows)
    candidate = {"kind": "model", "value": "openai/gpt-b"}
    statement = why_behaviour.path_query(
        uid("paths"), D1, D2, candidate, ["2026-12-01"]
    )
    long, short = why_behaviour.path_rows(read(db, statement))
    assert (long["had"], long["traces"], long["truncated"]) == (True, 3, True)
    assert long["path"] == ["plan0", *tools[:7]]
    assert long["step_ms"] == [100] + [10] * 7
    assert (short["had"], short["path"]) == (False, ["plan0", "only"])


@pytest.fixture(scope="module")
def paired(db):
    name = "pairs"
    at = D1 + H
    a = [f"pa{i}" for i in range(3)]
    b = [f"pb{i}" for i in range(2)]
    rows = [
        r
        for i, t in enumerate(a)
        for r in run(name, t, at + i * M, version="v1", tools=("Search",))
    ]
    rows += [
        r
        for i, t in enumerate(b)
        for r in run(name, t, at + i * M, version="v2", tools=("Search",), error=i == 0)
    ]
    rows += [
        *run(
            name, "other-service", at, version="v1", tools=("Search",), service="svc2"
        ),
        *run(name, "other-tool", at, version="v1", tools=("search",)),
        *run(name, "other-day", D2 + H, version="v1", tools=("Search",)),
        *run(name, "rootless", at, version="v1", tools=("Search",), rooted=False),
    ]
    db.insert_rows("spans", rows)

    def by_hash(names):
        order = (
            "SELECT arrayJoin({ids:Array(String)}) AS id ORDER BY cityHash64(id), id"
        )
        return [r[0] for r in db.query(order, {"ids": [uid(n) for n in names]}).rows]

    return uid(name), by_hash(a), by_hash(b)


def test_pairs_match_runs_of_one_day_and_cell(db, paired):
    project, a, b = paired
    found = why_behaviour.pairs_rows(
        read(db, why_behaviour.pairs_query(project, D1, D3, PROMPT_V2, ["2026-12-01"]))
    )
    # Three runs without the change and two with it: the third stays unpaired.
    assert {(row["a_trace"], row["b_trace"]) for row in found} == set(
        zip(a[:2], b, strict=True)
    )
    assert {row["day"] for row in found} == {D1}
    assert {row["b_trace"]: bool(row["b_failed"]) for row in found} == {
        uid("pb0"): True,
        uid("pb1"): False,
    }
    assert not any(row["a_failed"] for row in found)
    hashes = [row["pair_hash"] for row in found]
    assert hashes == sorted(hashes)


def test_pairs_by_an_evals_newest_verdicts(db, paired):
    project, _, _ = paired

    def score(name, trace, passed, at=D1 + 5 * H, **fields):
        return eval_row(
            f"pair-{name}",
            "pair-eval",
            at,
            output_bool=passed,
            trace_id=uid(trace),
            **fields,
        )

    db.insert_rows(
        "pg_tracer_eval_logger",
        [
            score("1", "pa0", True),
            # Scored twice: the newer verdict counts.
            score("2", "pa1", True, observation_span_id="s1"),
            score("3", "pa1", False, at=D1 + 6 * H, observation_span_id="s1"),
            # One failed target of two fails the run.
            score("4", "pb0", True, observation_span_id="s1"),
            score("5", "pb0", False, observation_span_id="s2"),
            score("6", "pb1", True),
            score("7", "pb1", False, at=D1 + 7 * H, status="errored"),
            # pa2 has no score, so it is in no pair; and one after as_of.
            score("8", "pa2", True, at=D2 + 12 * H),
        ],
    )
    statement = why_behaviour.pairs_query(
        project, D1, D3, PROMPT_V2, ["2026-12-01"], uid("pair-eval"), D2
    )
    found = why_behaviour.pairs_rows(read(db, statement))
    failed = {row["a_trace"]: bool(row["a_failed"]) for row in found}
    failed |= {row["b_trace"]: bool(row["b_failed"]) for row in found}
    assert failed == {
        uid("pa0"): False,
        uid("pa1"): True,
        uid("pb0"): True,
        uid("pb1"): False,
    }


def test_transcript_units_and_arrival(db):
    name, at = "transcript", D1 + H + 30 * M
    long = "é" * (why_behaviour.MAX_TEXT_CHARS + 5)
    rows = [
        span(
            name,
            "talk",
            f"s{i:02}",
            at + i * timedelta(seconds=1),
            input=f"in {i}",
            output=long if i == 0 else f"out {i}",
            trace_session_id=uid("chat"),
            ingested_at=D1 + (20 - i) * H,
            observation_type="tool" if i % 2 else "llm",
        )
        for i in range(15)
    ]
    rows += [
        span(name, "talk", "root", at, observation_type="chain", input="never read"),
        span(name, "quiet", "q", at, input='{"a": "it\'s"}'),
        span("transcript-2", "talk", "s00", at, input="another customer's"),
    ]
    db.insert_rows("spans", rows)
    project, units = uid(name), [uid("talk"), uid("quiet"), uid("absent")]
    talk = read(db, why_behaviour.transcript_query(project, D1, D2, units[:2]))
    by_trace = {trace: [r for r in talk if r["trace_id"] == trace] for trace in units}
    assert [r["input_text"] for r in by_trace[uid("talk")]] == [
        f"in {i}" for i in range(why_behaviour.MAX_TRANSCRIPT_SPANS)
    ]
    first = by_trace[uid("talk")][0]
    assert first["output_text"] == long[: why_behaviour.MAX_TEXT_CHARS]
    assert (first["observation_type"], first["trace_session_id"]) == (
        "llm",
        uid("chat"),
    )
    [quiet] = by_trace[uid("quiet")]
    assert (quiet["input_text"], quiet["trace_session_id"]) == ('{"a": "it\'s"}', None)

    # The window starts after the spans, in their hour: that hour is still read.
    late = (project, at + 20 * M, D2)
    present = why_behaviour.units_present_query(*late, units, sessions=False)
    assert pick(read(db, present), "unit") == sorted([(units[0],), (units[1],)])
    sessions = why_behaviour.units_present_query(
        *late, [uid("chat"), "not-a-uuid"], sessions=True
    )
    assert pick(read(db, sessions), "unit") == [(uid("chat"),)]
    arrived = why_behaviour.arrival_rows(
        read(db, why_behaviour.arrival_query(*late, units[:1] + ["nope"]))
    )
    assert arrived == [{"trace_id": uid("talk"), "arrived": at}]


# -- why_decompose ------------------------------------------------------------------

NOON = D1 + 12 * H
BEFORE, AFTER = (D1, D1 + 10 * H), (NOON, D2)
WRAPPER = {"gen_ai.operation.name": "invoke_agent"}


def used(project, trace, name, at, cost=0.0, tokens=(0, 0), **fields) -> dict:
    prompt, completion = tokens
    return span(
        project,
        trace,
        f"{trace}-{name}",
        at,
        cost=cost,
        prompt_tokens=prompt,
        completion_tokens=completion,
        **fields,
    )


def test_cost_factors_charge_each_run_once(db):
    name, early, late = "costs", D1 + H, D1 + 13 * H

    def agent(trace, at, **fields):
        return used(name, trace, "root", at, observation_type="agent", **fields)

    def call(trace, i, at, cost, tokens, parent="root", **fields):
        return used(
            name,
            trace,
            f"llm{i}",
            at,
            cost,
            tokens,
            parent_span_id=f"{trace}-{parent}",
            **fields,
        )

    db.insert_rows(
        "spans",
        [
            # A wrapper equal to the calls below it, two levels down, repeats them.
            agent("c1", early, cost=0.6, tokens=(30, 12), span_attributes=WRAPPER),
            used(
                name,
                "c1",
                "loop",
                early,
                observation_type="chain",
                parent_span_id="c1-root",
            ),
            call("c1", 1, early, 0.2, (10, 5), "loop"),
            call("c1", 2, early, 0.4, (20, 7), "loop"),
            # An unequal one holds usage of its own.
            agent("c2", early, cost=0.7, tokens=(30, 12), span_attributes=WRAPPER),
            call("c2", 1, early, 0.2, (10, 5)),
            # A run that crosses the change counts where its root starts.
            agent("c6", early),
            call("c6", 1, late, 0.3, (5, 5)),
            # A Pydantic AI run equal to its direct child.
            agent("c3", late, cost=0.5, tokens=(4, 6))
            | {"name": "pydantic_ai.agent.run"},
            call("c3", 1, late, 0.5, (4, 6)),
            # Usage of unknown price.
            agent("c4", late),
            call("c4", 1, late, 0, (3, 4), span_attributes={"fi.cost.kind": "unknown"}),
            # A wrapper that says it adds nothing.
            agent(
                "c5",
                late,
                cost=9,
                tokens=(100, 100),
                span_attributes={"fi.usage.contribution": "none"},
            ),
            call("c5", 1, late, 0.1, (1, 1)),
            # Not counted: no root here, a root before the windows, one in the gap.
            call("c7", 1, early, 5, (50, 50)),
            agent("c8", D1 - M),
            call("c8", 1, early, 5, (50, 50)),
            agent("c9", D1 + 11 * H, cost=5, tokens=(50, 50)),
        ],
    )
    [row] = read(db, why_decompose.cost_factors_query(uid(name), BEFORE, AFTER))
    assert row == {
        "n0": 3,
        "s0": pytest.approx(0.6 + 0.9 + 0.3),
        "k0": 42 + 57 + 10,
        "u0": 0,
        "n1": 3,
        "s1": pytest.approx(0.5 + 0.1),
        "k1": 10 + 7 + 2,
        "u1": 1,
    }


@pytest.fixture(scope="module")
def segmented(db):
    name, early, late = "segments", D1 + H, D1 + 13 * H
    gold = {"span_attributes": {"Plan": "gold"}}
    db.insert_rows(
        "spans",
        [
            used(name, "g1", "root", early, **gold),
            used(
                name, "g1", "child", early + M, parent_span_id="g1-root", status="ERROR"
            ),
            used(name, "g2", "root", early),
            used(name, "g3", "root", late, status="ERROR", **gold),
            # Another value: segments keep their case.
            used(name, "g4", "root", late, span_attributes={"Plan": "Gold"}),
            used(name, "g5", "root", late, span_attributes={"plan": "gold"}),
            used(name, "g6", "root", D1 + 11 * H, status="ERROR", **gold),
            # Its trace started the day before the windows.
            used(name, "g7", "root", D1 - 2 * H, **gold),
            used(name, "g7", "child", early, parent_span_id="g7-root"),
        ],
    )
    return uid(name)


SEGMENT = ("rest", "has_value", "segment", "n0", "s0", "q0", "n1", "s1", "q1")


def test_span_segments(db, segmented):
    metric = "error_rate"
    statement = why_decompose.span_segments_query(
        segmented, metric, BEFORE, AFTER, "attr:Plan"
    )
    assert pick(read(db, statement), *SEGMENT) == [
        (0, 1, "gold", 3, 100, 10000, 1, 100, 10000),
        (0, 0, "", 1, 0, 0, 1, 0, 0),
        (0, 1, "Gold", 0, 0, 0, 1, 0, 0),
    ]
    # Past the largest segment, the small ones merge into one row.
    sql, params = statement
    folded = db.query(sql, {**params, "kept_segments": 1, "min_units": 2}).as_dicts()
    assert pick(folded, *SEGMENT) == [
        (0, 1, "gold", 3, 100, 10000, 1, 100, 10000),
        (1, 0, "", 1, 0, 0, 2, 0, 0),
    ]
    service = why_decompose.span_segments_query(
        segmented, metric, BEFORE, AFTER, "service_name"
    )
    assert pick(read(db, service), *SEGMENT) == [
        (0, 0, "", 4, 100, 10000, 3, 100, 10000)
    ]
    with pytest.raises(ValueError):
        why_decompose.segment_columns("plan")


def test_eval_segments(db, segmented):
    def score(name, trace, at, value, **fields):
        return eval_row(
            f"seg-{name}",
            "segment-eval",
            at,
            output_float=value,
            trace_id=trace and uid(trace),
            **fields,
        )

    db.insert_rows(
        "pg_tracer_eval_logger",
        [
            score("1", "g1", D1 + 2 * H, 0.5),
            score("2", "g2", D1 + 2 * H, 0.25),
            score("3", "g3", D1 + 14 * H, 1.0),
            score("4", "g3", D1 + 14 * H, 0.5),
            score(
                "5",
                None,
                D1 + 14 * H,
                0.1,
                target_type="session",
                trace_session_id=uid("some-session"),
            ),
            score("6", "g1", D1 + 11 * H, 0.5),
            score("7", "g1", D1 + 2 * H, 0.5, deleted=True),
        ],
    )
    statement = why_decompose.eval_segments_query(
        segmented, uid("segment-eval"), why_events.SCORE, BEFORE, AFTER, "attr:Plan"
    )
    assert pick(read(db, statement), *SEGMENT) == [
        (0, 1, "gold", 1, 50, 2500, 2, 150, 12500),
        (0, 0, "", 1, 25, 625, 1, pytest.approx(10), pytest.approx(100)),
    ]


# -- why_compare --------------------------------------------------------------------


@pytest.fixture(scope="module")
def compared(db):
    name = "compare"
    db.insert_rows(
        "spans",
        [
            *run(name, "k1", D1 + H, version="v1", cost=0.25, release="1.0"),
            *run(
                name,
                "k2",
                D1 + 2 * H,
                version="v1",
                cost=0.25,
                release="1.0",
                tools=("T",),
            ),
            *run(
                name,
                "k3",
                D1 + H,
                version="v2",
                model="gpt-b",
                cost=0.5,
                error=True,
                release="2.0",
            ),
            *run(name, "k4", D1 + H, model="gpt-c", release="3.0"),
            *run(name, "k5", D2 + H, version="v1"),
            *run("compare-2", "k1", D1 + H, version="v2"),
        ],
    )
    return uid(name)


def cells(db, *args) -> dict[tuple, dict]:
    rows = why_compare.compare_rows(read(db, why_compare.compare_query(*args)))
    return {
        (row["day"], row["member"], row["had"], row["session_row"]): row for row in rows
    }


ERRORS = {"type": "system_metric", "id": "error_rate"}


def test_compare_an_error_rate_by_prompt_version(db, compared):
    found = cells(db, compared, ERRORS, D1, D3, PROMPT_V2, ["day", "model"])
    without, with_change = found[D1, True, False, False], found[D1, True, True, False]
    outside, later = found[D1, False, False, False], found[D2, True, False, False]
    assert len(found) == 4

    # Two runs of 2 and 3 live spans, none in error.
    assert {
        key: without[key]
        for key in (
            "model_set",
            "traces",
            "m_sum",
            "y_sum",
            "m_sq",
            "s_sum",
            "c_sum",
            "l_sum",
            "r_sum",
            "g_sum",
            "o_sum",
            "t_sum",
        )
    } == {
        "model_set": "openai/gpt-a",
        "traces": 2,
        "m_sum": 5,
        "y_sum": 0,
        "m_sq": 13,
        "s_sum": 5,
        "c_sum": 0.5,
        "l_sum": 4000,
        "r_sum": 2,
        "g_sum": 2,
        "o_sum": 10,
        "t_sum": 1,
    }
    assert {
        key: with_change[key]
        for key in (
            "model_set",
            "traces",
            "m_sum",
            "y_sum",
            "m_sq",
            "y_sq",
            "ym_sum",
            "e_sum",
            "c_sum",
        )
    } == {
        "model_set": "openai/gpt-b",
        "traces": 1,
        "m_sum": 2,
        "y_sum": 100,
        "m_sq": 4,
        "y_sq": 10000,
        "ym_sum": 200,
        "e_sum": 1,
        "c_sum": 0.5,
    }
    assert (outside["model_set"], outside["m_sum"]) == ("", 2)
    assert later["traces"] == 1

    one, two = (int((D1 + n * H).timestamp()) for n in (1, 2))
    assert without["control_hours"] == ([one, two], [0, 0], [2, 3])
    assert without["item_hours"] == without["own_hours"] == ([one, two], [2, 3])
    assert with_change["item_hours"] == ([one], [2])
    # Only a day both sides ran has controls, and only the side without.
    assert with_change["control_hours"] == later["control_hours"] == ([], [], [])
    assert outside["own_hours"] == ([], [])
    levels = [level for row in found.values() for level in row["side_levels"]]
    assert sorted(levels) == sorted([(uid("v1"), 0, 2), (uid("v2"), 1, 0)])
    assert later["side_levels"] == outside["side_levels"] == []


def test_compare_leaves_out_what_came_after_the_change(db, compared):
    candidate = {
        "kind": "model",
        "value": "openai/gpt-b",
        "replaces": "openai/gpt-a",
        "later": ["openai/gpt-c"],
    }
    found = cells(db, compared, ERRORS, D1, D2, candidate, ["day", "prompt"])
    assert found[D1, True, False, False]["traces"] == 2
    assert found[D1, True, False, False]["prompt_set"] == uid("v1")
    assert found[D1, True, True, False]["traces"] == 1
    late = found[D1, False, False, False]
    # On gpt-c alone: not compared, and not a run of the lane that was replaced.
    assert (late["traces"], late["own_hours"]) == (1, ([], []))

    release = {"kind": "release", "value": "2.0", "later": ["3.0"]}
    found = cells(db, compared, ERRORS, D1, D2, release, ["day"])
    late = found[D1, False, False, False]
    assert late["traces"] == 1
    # A later release does count among the hours the release's own lane ran.
    assert late["own_hours"] == late["item_hours"] != ([], [])


def test_compare_an_eval_by_the_versions_its_traces_ran(db, compared):
    def verdict(name, trace, at, passed, **fields):
        return eval_row(
            f"cmp-{name}",
            "compare-eval",
            at,
            output_bool=passed,
            trace_id=trace and uid(trace),
            **fields,
        )

    db.insert_rows(
        "pg_tracer_eval_logger",
        [
            verdict("1", "k1", D1 + 3 * H, True),
            verdict("2", "k2", D1 + 3 * H, False),
            verdict("3", "k3", D1 + 4 * H, True),
            verdict("4", "k3", D1 + 4 * H + M, False),
            verdict("5", "never-stored", D1 + 4 * H, True),
            verdict(
                "6",
                None,
                D1 + 4 * H,
                True,
                target_type="session",
                trace_session_id=uid("s"),
            ),
            verdict("7", "k1", D1 + 3 * H, None),
        ],
    )
    metric = {
        "type": "eval_metric",
        "id": uid("compare-eval"),
        "output": why_events.PASS_FAIL,
    }
    found = cells(db, compared, metric, D1, D2, PROMPT_V2, ["day", "model"])
    summed = {
        key: (row["traces"], row["m_sum"], row["y_sum"], row["y_sq"], row["ym_sum"])
        for key, row in found.items()
    }
    assert summed == {
        (D1, True, False, False): (2, 2, 100, 10000, 100),
        (D1, True, True, False): (1, 2, 100, 10000, 200),
        (D1, False, False, False): (1, 1, 100, 10000, 100),
        (D1, False, False, True): (1, 1, 100, 10000, 100),
    }
    three, four = (int((D1 + n * H).timestamp()) for n in (3, 4))
    assert found[D1, True, False, False]["control_hours"] == ([three], [100], [2])
    assert found[D1, True, True, False]["item_hours"] == ([four], [2])
    assert found[D1, True, False, False]["g_sum"] == 2


# -- insights_split, run_summary, run_session_evals -----------------------------------


def test_what_each_sampled_unit_ran(db):
    name, chat = "split", uid("split-chat")
    db.insert_rows(
        "spans",
        [
            *run(name, "u1", D1 + H, version="v1", trace_session_id=chat),
            *run(name, "u2", D1 + H, version="v2", model="solo", trace_session_id=chat),
            *run(name, "u3", D1 + H, provider="azure"),
            *run(name, "u4", D1 + H, provider=None, model="solo"),
            *run(name, "u5", D1 - H, version="v1"),
            *run("split-2", "u1", D1 + H, version="v9", model="theirs"),
        ],
    )

    def ran(unit, ids, **kwargs):
        statement = insights_split.ran_query(uid(name), unit, ids, D1, D2, **kwargs)
        return {row["unit_id"]: row for row in read(db, statement)}

    traces = ran("traces", [uid(f"u{i}") for i in (1, 2, 4, 5)], shared=True)
    assert {key: (row["prompts"], row["models"]) for key, row in traces.items()} == {
        uid("u1"): ([uid("v1")], ["openai/gpt-a"]),
        uid("u2"): ([uid("v2")], ["openai/solo"]),
        uid("u4"): ([], ["solo"]),
    }
    # openai and azure both serve gpt-a.
    assert {tuple(row["shared_models"]) for row in traces.values()} == {("gpt-a",)}
    [session] = ran("sessions", [chat, uid("other")]).values()
    assert "shared_models" not in session
    assert (sorted(session["prompts"]), sorted(session["models"])) == (
        sorted([uid("v1"), uid("v2")]),
        ["openai/gpt-a", "openai/solo"],
    )


def test_run_summary(db):
    name, start, end = "summary", D1 + 30 * M, D1 + 5 * H + 30 * M

    def root(trace, at, latency_ms, **fields):
        return used(
            name,
            trace,
            "root",
            at,
            observation_type="chain",
            latency_ms=latency_ms,
            **fields,
        )

    db.insert_rows(
        "spans",
        [
            root("r1", start, 100, cost=0.5),
            used(name, "r1", "llm", start + M, 0.25, parent_span_id="r1-root"),
            # It says that it repeats usage counted elsewhere.
            used(
                name,
                "r1",
                "sum",
                start + M,
                0.75,
                parent_span_id="r1-root",
                span_attributes={"fi.usage.contribution": "none"},
            ),
            root("r2", start + H, 300, status="Failed"),
            # A later second root of the same trace does not decide anything.
            used(
                name,
                "r2",
                "again",
                start + 2 * H,
                observation_type="chain",
                latency_ms=9000,
                status="ERROR",
            ),
            root("r3", start + 3 * H, 200, status="ERROR"),
            root("r4", start + 4 * H, 400),
            # Not runs of this window: the root is too early, too late, or absent.
            root("r5", start - M, 5000),
            used(name, "r5", "again", start + M, 5000, observation_type="chain"),
            root("r6", end, 5000),
            used(name, "r7", "llm", start + H, 5, parent_span_id="gone"),
            used("summary-2", "r1", "root", start + H, 2, latency_ms=50),
        ],
    )
    build = run_summary.RunSummaryQueryBuilder(
        project_ids=[uid(name), uid("summary-2"), uid("empty")],
        window_start=start,
        window_end=end,
    ).build_run_summary()
    found = {
        row["project_id_text"]: row
        for row in run_summary.run_summary_rows(read(db, build))
    }
    assert found == {
        uid(name): {
            "project_id_text": uid(name),
            "runs": 4,
            "errors": 2,
            "latency_p50": 300,
            "latency_p95": 400,
            "last_run_at": start + 4 * H,
            "usd_span_count": 2,
            "usd_total": 0.75,
        },
        uid("summary-2"): {
            "project_id_text": uid("summary-2"),
            "runs": 1,
            "errors": 0,
            "latency_p50": 50,
            "latency_p95": 50,
            "last_run_at": start + H,
            "usd_span_count": 1,
            "usd_total": 2,
        },
    }
    with pytest.raises(ValueError):
        run_summary.RunSummaryQueryBuilder(
            project_ids=[], window_start=start, window_end=end
        )


def test_run_session_evals_total_by_session_day_and_all(db):
    name, one, two = "report", uid("s-one"), uid("s-two")
    db.insert_rows(
        "spans",
        [
            *run(name, "w1", D1 + H, trace_session_id=one),
            *run(name, "w2", D1 + 2 * H, trace_session_id=two),
            *run(name, "w3", D1 + 2 * H, trace_session_id=uid("s-three")),
            *run("report-2", "w4", D1 + H, trace_session_id=one),
        ],
    )

    def score(n, at, passed, value, **fields):
        return eval_row(
            f"rep-{n}",
            "report-eval",
            at,
            output_bool=passed,
            output_float=value,
            **fields,
        )

    late = D1 + timedelta(days=20)
    in_session = {"target_type": "session", "trace_session_id": one}
    db.insert_rows(
        "pg_tracer_eval_logger",
        [
            score(1, D1 + 3 * H, True, 0.5, trace_id=uid("w1")),
            score(2, D1 + 3 * H, False, 0.25, trace_id=uid("w1"), target_type="trace"),
            score(3, late, True, 0.75, trace_id=uid("w2")),
            score(4, D1 + 4 * H, True, 1.0, **in_session),
            # A live row with no verdict is a unit, and moves no pass rate.
            score(5, D1 + 4 * H, None, None, status="pending", **in_session),
            # A session of another report, another project's trace, too late, deleted.
            score(6, D1 + 3 * H, True, 1.0, trace_id=uid("w3")),
            score(7, D1 + 3 * H, True, 1.0, trace_id=uid("w4")),
            score(8, D2 + timedelta(days=31), True, 1.0, trace_id=uid("w1")),
            score(9, D1 + 3 * H, True, 1.0, trace_id=uid("w1"), deleted=True),
        ],
    )

    def totals(output):
        statement = run_session_evals.run_session_evals_query(
            uid(name), uid("report-eval"), output, [one, two], D1, D2
        )
        rows = run_session_evals.run_session_evals_rows(read(db, statement))
        return {
            (row["level"], row["session_id"], row["day"]): (row["value"], row["units"])
            for row in rows
        }

    assert totals(why_events.PASS_FAIL) == {
        ("total", None, None): (75, 5),
        ("session", one, None): (pytest.approx(200 / 3), 4),
        ("session", two, None): (100, 1),
        ("day", None, D1): (pytest.approx(200 / 3), 4),
        ("day", None, late): (100, 1),
    }
    assert totals(why_events.SCORE)["total", None, None] == (62.5, 5)
    nothing = run_session_evals.run_session_evals_query(
        uid(name), uid("no-such-eval"), why_events.SCORE, [one], D1, D2
    )
    assert read(db, nothing) == []
    with pytest.raises(ValueError):
        run_session_evals.run_session_evals_query(
            uid(name), "c", "CHOICES", [one], D1, D2
        )


# -- skill_runtime --------------------------------------------------------------------

S1, S2 = uid("skill-one"), uid("skill-two")
V1, V2, V3 = uid("sv1"), uid("sv2"), uid("sv3")
CATALOGUE = [(S1, V1, "sha256:a"), (S1, V2, "sha256:b"), (S2, V3, "sha256:c")]
A, B = uid("skills-a"), uid("skills-b")
CTX, CTX_V = uid("context"), uid("context-v1")
DENIED = skill_runtime.SkillLoadViaExclusions(("host.codex",))


def load(project, trace, name, at, identity=None, ms=10, **attributes) -> dict:
    skill, version, digest = identity or ("", "", "")
    given = {
        "fi.skill.id": skill,
        "fi.skill.version_id": version,
        "fi.skill.digest": digest,
        "fi.skill.load.evidence": "delivered",
        "gen_ai.agent.name": "Planner",
    }
    status = attributes.pop("status", "OK")
    given.update({key.replace("__", "."): value for key, value in attributes.items()})
    return span(
        project,
        trace,
        f"{trace}-{name}",
        at,
        name="skill.load",
        observation_type="tool",
        latency_ms=ms,
        status=status,
        span_attributes={k: v for k, v in given.items() if v != ""},
        resource_attributes={"service.name": "svc"},
        parent_span_id=f"{trace}-root",
    )


@pytest.fixture(scope="module")
def skills(db):
    a, b, one, two, three = "skills-a", "skills-b", *CATALOGUE

    def root(trace, at, ms, cost=0.0, project=a, **fields):
        return used(
            project,
            trace,
            "root",
            at,
            cost,
            observation_type="chain",
            latency_ms=ms,
            **fields,
        )

    files = {"fi__skill__files_read__ordinal": [0, 2]}
    deleted = load(a, "t8", "load", D1 + H, one)
    db.insert_rows(
        "spans",
        [
            root("t1", D1 + H, 500, 1),
            load(
                a,
                "t1",
                "load",
                D1 + H + M,
                one,
                fi__skill__requested_label="prod",
                fi__skill__load__cached=True,
                fi__skill__version=7,
                fi__context__id=CTX,
            ),
            load(a, "t1", "batch", D1 + H + 2 * M, one, ms=20, **files),
            used(
                a,
                "t1",
                "child",
                D1 + H + 3 * M,
                2,
                (10, 5),
                parent_span_id="t1-root",
                span_attributes={"fi.skills.version_ids": [V1, "other"]},
            ),
            # The version of the catalogue, with other bytes.
            root("t2", D1 + H, 700, status="ERROR"),
            load(a, "t2", "load", D1 + H, (S1, V1, "sha256:zz")),
            root("t3", D1 + H, 900, 0.5),
            load(a, "t3", "load", D1 + H, two, fi__skill__requested_label="beta"),
            load(
                a,
                "t3",
                "load2",
                D1 + H,
                three,
                gen_ai__agent__name="",
                fi__context__name="Desk",
            ),
            root("t4", D1 + H, 100, status="ERROR"),
            load(
                a,
                "t4",
                "load",
                D1 + H,
                status="ERROR",
                fi__skill__name="Refund",
                error__type="Timeout",
            ),
            # It only says how many files were read: no load.
            root("t5", D1 + H, 100),
            load(
                a, "t5", "load", D1 + H, one, fi__skill__files_read__unmanaged_count=3
            ),
            # Its request started before the window, and counts whole.
            root("t6", D1 - 2 * H, 100, 5),
            load(a, "t6", "load", D1 + M, one, ms=30),
            root("t7", D1 + H, 100),
            load(a, "t7", "load", D1 + H, one, fi__skill__load__via="host.codex"),
            root("t8", D1 + H, 100),
            deleted,
            root("t9", D1 + H, 100),
            root("t10", D2 + H, 100),
            load(a, "t10", "load", D2 + H, one),
            # Another customer's project has the same trace id.
            root("t1", D1 + H, 50, 100, project=b),
            load(b, "t1", "load", D1 + H, one, gen_ai__agent__name="Theirs"),
        ],
    )
    db.insert_rows(
        "spans", [{**deleted, "is_deleted": 1, "_version": deleted["_version"] + 1}]
    )
    context = {
        "fi.context.id": CTX,
        "fi.context.version_id": CTX_V,
        "fi.context.digest": "sha256:ctx",
        "gen_ai.agent.name": "Planner",
    }
    linked = {**context, "fi.context.linked_skill_version_ids": [V1, V3]}
    db.insert_rows(
        "spans",
        [
            used(
                a,
                "x1",
                "load",
                D1 + 3 * H,
                observation_type="tool",
                span_attributes=linked,
            )
            | {"name": "context.load"},
            used(a, "x1", "child", D1 + 3 * H + M, span_attributes=context),
            used(
                a,
                "x2",
                "load",
                D1 + 4 * H,
                observation_type="tool",
                status="ERROR",
                span_attributes=context,
            )
            | {"name": "context.load"},
            used(
                a,
                "x3",
                "child",
                D1 + 4 * H,
                parent_span_id="x3-never-arrived",
                span_attributes={**context, "fi.context.digest": "sha256:not"},
            ),
        ],
    )
    deadline = ReadDeadline.start(60_000)
    return skill_runtime.RuntimeReadSession(
        TrajectDbQueryService(db), deadline=deadline
    )


def runtime(*projects, start=D1, end=D2, exclusions=DENIED):
    return skill_runtime.SkillRuntimeQueryBuilder(
        project_ids=projects or [A], start=start, end=end, exclusions=exclusions
    )


def spans_of(result) -> list[str]:
    return sorted(row["span_id"] for row in result.data)


def test_skill_pickers(skills):
    def values(field, builder=None, **kwargs):
        kwargs.setdefault("verified_identities", CATALOGUE)
        statement = (builder or runtime()).build_filter_values(field=field, **kwargs)
        return [row["value"] for row in skills.execute(statement).data]

    assert values("skill.name") == sorted([S1, S2])
    assert values("skill.version_id") == sorted([V1, V2, V3])
    assert values("skill.version_id", limit=1) == sorted([V1, V2, V3])[:2]
    assert values("skill.version_id", after=min(V1, V2, V3)) == sorted([V1, V2, V3])[1:]
    assert values("skill.agent") == ["Desk", "Planner"]
    assert values("skill.agent", search="LANN") == ["Planner"]
    assert values("skill.agent", runtime(A, B)) == ["Desk", "Planner", "Theirs"]
    assert values("skill.service") == ["svc"]
    assert values("skill.requested_label", search="et") == ["beta"]
    assert values("skill.context_id", context_ids=[CTX, uid("none")]) == [CTX]
    assert values("skill.context_id") == []
    assert values("skill.name", verified_identities=[]) == []
    failed = {"failed": True, "verified_identities": ()}
    assert values("skill.name", **failed) == ["Refund"]
    assert values("skill.agent", skill_name="Refund", **failed) == ["Planner"]
    assert values("skill.agent", skill_name="refund", **failed) == []
    with pytest.raises(ValueError):
        values("skill.version_id", **failed)
    with pytest.raises(ValueError):
        skill_runtime.identity_keys([(S1, "a\nb", "c")])


def test_observed_files_versions_and_whether_anything_loaded(skills):
    files = runtime().build_observed_files(verified_identities=CATALOGUE, limit=10)
    assert skills.execute(files).data == [
        {"value": V1, "ordinal": 0},
        {"value": V1, "ordinal": 2},
    ]
    excess = runtime().build_observed_files(verified_identities=CATALOGUE, limit=1)
    assert skills.execute(excess).row_count == 2
    versions = skills.execute(runtime().build_loaded_version_ids(limit=5))
    assert [row["skill_version_id"] for row in versions.data] == sorted([V1, V2, V3])
    assert skills.execute(runtime().build_any_load()).row_count == 1
    quiet = runtime(start=D1 - timedelta(days=9), end=D1 - timedelta(days=8))
    assert skills.execute(quiet.build_any_load()).row_count == 0


def test_usage_loads(skills):
    def loads(builder=None, **kwargs):
        options = {"identities": CATALOGUE, "skill_names": ["Refund"], **kwargs}
        return skills.execute((builder or runtime()).build_usage_loads(**options))

    everything = ["t1-batch", "t1-load", "t3-load", "t3-load2", "t6-load"]
    assert spans_of(loads()) == everything
    # With nothing denied the switched-off host's load is evidence again.
    allowed = runtime(exclusions=skill_runtime.SkillLoadViaExclusions())
    assert spans_of(loads(allowed)) == sorted([*everything, "t7-load"])
    only_b = skill_runtime.SkillLoadViaExclusions((), (((B,), ("host.codex",)),))
    assert "t7-load" in spans_of(loads(runtime(exclusions=only_b)))
    assert spans_of(loads(identities=CATALOGUE[:1])) == [
        "t1-batch",
        "t1-load",
        "t6-load",
    ]
    assert spans_of(loads(label="prod")) == ["t1-load"]
    assert spans_of(loads(context_id=CTX)) == ["t1-load"]
    assert spans_of(loads(agent=(A, "svc", "Desk"))) == ["t3-load2"]
    assert spans_of(loads(mismatch=True)) == ["t2-load"]
    assert spans_of(loads(mismatch=True, identities=[CATALOGUE[2]])) == []

    [first] = loads(label="prod").data
    assert {
        key: first[key]
        for key in (
            "project_id",
            "trace_id",
            "start_time",
            "skill_id",
            "skill_version_id",
            "skill_digest",
            "skill_version",
            "cached",
            "root_file",
            "evidence",
            "agent_name",
            "service_name",
            "requested_version",
        )
    } == {
        "project_id": A,
        "trace_id": uid("t1"),
        "start_time": D1 + H + M,
        "skill_id": S1,
        "skill_version_id": V1,
        "skill_digest": "sha256:a",
        "skill_version": 7,
        "cached": 1,
        "root_file": 0,
        "evidence": "delivered",
        "agent_name": "Planner",
        "service_name": "svc",
        "requested_version": 0,
    }
    [failed] = loads(failed=True).data
    assert (failed["skill_name"], failed["error_type"]) == ("Refund", "Timeout")
    assert loads(failed=True, skill_names=[]).data == []

    read = {row["span_id"]: row for row in loads(files_read=True).data}
    assert read["t1-batch"]["files_read_ordinals"] == [0, 2]
    assert read["t5-load"]["files_read_unmanaged"] == 3

    # Two windows of one identity overlap on t1's loads: each still counts once.
    def us(at):
        return why_events.to_ns(at) // 1000

    windows = [
        (CATALOGUE[0], us(D1 + H), us(D1 + H + 2 * M)),
        (CATALOGUE[0], us(D1 + H), us(D1 + 2 * H)),
        (CATALOGUE[1], us(D1 + 2 * H), us(D1 + 3 * H)),
    ]
    assert spans_of(loads(identity_windows=windows)) == ["t1-batch", "t1-load"]
    assert loads(identity_windows=[]).data == []
    with pytest.raises(ValueError):
        loads(agent=(B, "svc", "Planner"))


def test_context_members_and_latest_loads(skills):
    members = skills.execute(
        runtime().build_context_members(
            resource_id=CTX, identities=[(CTX, CTX_V, "sha256:ctx")]
        )
    )
    assert spans_of(members) == ["x1-child", "x1-load"]
    assert {row["span_id"]: row["is_load"] for row in members.data} == {
        "x1-load": 1,
        "x1-child": 0,
    }
    assert {row["skill_version_id"] for row in members.data} == {CTX_V}

    def latest(kind, resource, versions, builder=None):
        statement = (builder or runtime()).build_latest_load(
            kind=kind, resource_id=resource, version_ids=versions
        )
        return pick(
            skills.execute(statement).data, "version_id", "start_time", "span_id"
        )

    assert latest("skill", S1, [V1]) == [(V1, D1 + H + 2 * M, "t1-batch")]
    assert latest("skill", S1, [V3]) == []
    assert latest("skill", S2, [V1, V3]) == [(V3, D1 + H, "t3-load2")]
    assert latest("agent_context", CTX, [CTX_V]) == [(CTX_V, D1 + 3 * H, "x1-load")]


def test_member_spans_evals_and_loads(db, skills, monkeypatch):
    members = [(A, uid("t1")), (A, uid("t6"))]

    def member_spans():
        found = skills.execute(runtime(A, B).build_usage_spans(members=members))
        return {row["id"]: row for row in found.data}

    indexed = member_spans()
    # All of the traces, from before the window too, and not B's trace t1.
    assert sorted(indexed) == sorted(
        ["t1-root", "t1-load", "t1-batch", "t1-child", "t6-root", "t6-load"]
    )
    child = indexed["t1-child"]
    assert (child["parent_span_id"], child["cost"], child["total_tokens"]) == (
        "t1-root",
        2,
        15,
    )
    assert child["skill_version_ids"] == [V1, "other"]
    assert indexed["t1-root"]["parent_span_id"] == ""
    assert indexed["t6-root"]["start_time"] == D1 - 2 * H
    assert indexed["t1-load"]["skill_version_ids"] == []
    # More ids than the index looks up are joined, to the same rows.
    monkeypatch.setattr(skill_runtime, "INDEXED_IDS", 0)
    assert member_spans() == indexed
    monkeypatch.undo()
    with pytest.raises(ValueError):
        runtime(A).build_usage_spans(members=[(B, uid("t1"))])

    def score(n, trace, **fields):
        fields.setdefault("output_float", 0.5)
        return eval_row(f"use-{n}", "usage-eval", D1 + H, trace_id=uid(trace), **fields)

    db.insert_rows(
        "pg_tracer_eval_logger",
        [
            score(1, "t1", observation_span_id="t1-child"),
            score(2, "t1", output_float=None, output_bool=True, target_type="trace"),
            score(3, "t9"),
            score(4, "t6", error=True),
            score(5, "t6", output_str="ERROR"),
            score(6, "t6", deleted=True),
        ],
    )
    evals = skills.execute(
        runtime().build_usage_evals(
            config_ids=[uid("usage-eval")], members=[*members, (A, "not-a-uuid")]
        )
    )
    assert sorted(
        pick(
            evals.data, "trace_id", "observation_span_id", "output_float", "output_bool"
        ),
        key=str,
    ) == sorted(
        [(uid("t1"), "t1-child", 0.5, None), (uid("t1"), None, None, True)], key=str
    )
    assert {row["config_id"] for row in evals.data} == {uid("usage-eval")}

    loaded = skills.execute(
        runtime(A, B).build_member_loads(
            members=[(A, uid("t3")), (B, uid("t1")), (A, uid("t9"))]
        )
    )
    columns = ("project_id", "trace_id", "skill_id", "skill_version_id", "skill_digest")
    assert pick(loaded.data, *columns) == sorted(
        [
            (A, uid("t3"), *CATALOGUE[1]),
            (A, uid("t3"), *CATALOGUE[2]),
            (B, uid("t1"), *CATALOGUE[0]),
        ]
    )
    with pytest.raises(ValueError):
        runtime().build_member_loads(members=[])


def test_library_and_mismatch_counts(skills):
    counts = skills.execute(
        runtime(A, B).build_library_counts(verified_identities=CATALOGUE)
    )
    # t1 and t6 of A, t1 of B, and t3 by its other version.
    assert {row["skill_id"]: row["traces"] for row in counts.data} == {S1: 4, S2: 1}
    loaded = runtime().build_library_loaded(verified_identities=CATALOGUE[2:])
    assert skills.execute(loaded).data == [{"skill_id": S2}]
    mismatch = runtime().build_mismatch_counts(
        skill_id=S1, verified_identities=CATALOGUE
    )
    assert skills.execute(mismatch).data == [{"loads": 1, "traces": 1}]
    all_loads = runtime().build_mismatch_counts(skill_id=S1, verified_identities=[])
    assert skills.execute(all_loads).data == [{"loads": 4, "traces": 4}]


def test_cohort_metrics(skills):
    def metrics(**kwargs):
        [row] = skills.execute(
            runtime().build_cohort_metrics(
                skill_id=S1, version_id=V1, digest="sha256:a", **kwargs
            )
        ).data
        return row

    assert metrics() == {
        "traces": 2,
        "incomplete": 0,
        "failed_count": 0,
        "failed_rate": 0,
        "errors_any_span": 0,
        "latency_p50": 500,
        "latency_p95": 500,
        "cost_total": 8,
        "cost_mean": 4,
        "cost_p50": 5,
        "tokens_total": 15,
        "tokens_mean": 7.5,
        "scope_cost_total": 2,
        "scope_coverage": 0.5,
        "loads": 2,
        "cached_share": 0.5,
        "first_seen": D1 + M,
        "last_seen": D1 + H + 2 * M,
        "load_overhead_ms_p50": 20,
    }
    nobody = metrics(agent=(A, "svc", "Nobody"))
    assert (nobody["traces"], nobody["loads"], nobody["cost_total"]) == (0, 0, 0)
    assert nobody["failed_rate"] is nobody["cost_mean"] is nobody["first_seen"] is None


def test_the_typed_refusal_becomes_the_hubs_503(skills):
    from model_hub.services.skills_hub.errors import SkillsHubError

    def refuse(rows):
        return skill_replay_errors.refuse_overflow(rows, 0)

    statement = skill_runtime.RuntimeStatement("SELECT 1 AS n", {}, refuse)
    with pytest.raises(SkillsHubError) as refused:
        skills.execute(statement)
    assert (refused.value.code, refused.value.status) == ("runtime_read_too_large", 503)
    assert not skill_replay_errors.is_skill_replay_overflow(TimeoutError("late"))


# -- trace_skills and the skill window ------------------------------------------------


def only(column, op, value, group=0, kind="text") -> dict:
    return {
        "column_id": column,
        "group": group,
        "filter_config": {
            "col_type": "SKILL",
            "filter_type": kind,
            "filter_op": op,
            "filter_value": value,
        },
    }


def trace_builder(**kwargs):
    window = {"start": D1, "end": D2, "exclusions": DENIED, **kwargs}
    return trace_skills.TraceSkillsQueryBuilder(project_ids=[A], **window)


@pytest.fixture
def summary(skills):
    def read_summary(*filters, identities=CATALOGUE, **kwargs):
        [row] = skills.execute(
            trace_builder(**kwargs).build_summary(
                filters=list(filters), verified_identities=identities
            )
        ).data
        return row

    return read_summary


def test_cohort_summary_of_one_skill(summary):
    # t1, t3 and t6: t2 has other bytes, t7's host is denied, t8's load is gone.
    assert summary(only("skill.id", "equals", S1)) == {
        "traces": 3,
        "incomplete": 0,
        "failed_count": 0,
        "failed_rate": 0,
        "latency_p95": 900,
        "cost_mean": pytest.approx(8.5 / 3),
    }
    empty = summary(only("skill.id", "equals", uid("nothing")))
    assert empty == {
        "traces": 0,
        "incomplete": 0,
        "failed_count": 0,
        "failed_rate": None,
        "latency_p95": None,
        "cost_mean": None,
    }


def test_a_group_describes_one_load(summary):
    def traces(*filters, **kwargs):
        return summary(*filters, **kwargs)["traces"]

    version, skill = (
        only("skill.version_id", "equals", V2),
        only("skill.id", "equals", S2),
    )
    assert traces(version, skill) == 0
    assert traces(version, {**skill, "group": 1}) == 1
    assert (
        traces(
            only("skill.version", "gte", 7, kind="number"), only("skill.id", "in", [S1])
        )
        == 1
    )
    assert traces(only("skill.requested_label", "in", ["prod", "beta"])) == 2
    assert traces(only("skill.agent", "equals", "Desk")) == 1
    assert traces(only("skill.evidence", "in", ["declared"])) == 0
    assert traces(only("skill.evidence", "in", ["delivered"])) == 3
    # A negative alone includes traces that never loaded a skill; with a
    # positive beside it, the trace needs that load.
    without = summary(only("skill.id", "not_equals", S2))
    # All but t3 and t10; the roots of t2, t4 and x2 failed, and x3 has none.
    assert (without["traces"], without["failed_count"]) == (11, 3)
    assert (without["incomplete"], without["failed_rate"]) == (1, 0.3)
    assert (
        traces(
            only("skill.id", "not_in", [S2]), only("skill.agent", "equals", "Planner")
        )
        == 3
    )


def test_failed_loads_roots_cohorts_and_files(summary, monkeypatch):
    def traces(*filters, **kwargs):
        return summary(*filters, **kwargs)["traces"]

    failed = only("skill.load_result", "equals", "failed")
    assert summary(failed)["failed_rate"] == 1
    assert traces(failed, only("skill.name", "contains", "efun")) == 1
    monkeypatch.setattr(
        trace_skills,
        "resolve_failed_skill_names",
        lambda ids, projects: [(A, "Refund")],
    )
    assert traces(failed, only("skill.id", "equals", S2)) == 1

    loaded = only("skill.load_result", "equals", "loaded")
    ok, error = (
        only("skill.root_status", "equals", value) for value in ("ok", "error")
    )
    assert (traces(loaded, ok), traces(loaded, error)) == (3, 0)
    assert (traces(failed, ok), traces(failed, error)) == (0, 1)
    assert traces(loaded, ok, {**error, "group": 1}) == 0

    monkeypatch.setattr(
        trace_skills,
        "_stored_cohort",
        lambda token, project: [uid("t1"), uid("t9"), uid("absent")],
    )
    cohort = only("skill.trace_cohort", "equals", "f" * 64)
    assert traces(cohort) == 2
    assert traces(cohort, loaded) == 1

    keys = {
        f"{V1}:2": (A, S1, V1, "sha256:a", "2"),
        f"{V1}:9": (A, S1, V1, "sha256:a", "9"),
    }
    monkeypatch.setattr(
        trace_skills,
        "resolve_skill_file_keys",
        lambda values, projects: [keys[value] for value in values],
    )
    # One batch of the load read the file, another carries the label.
    label = only("skill.requested_label", "equals", "prod")
    assert traces(only("skill.file", "equals", f"{V1}:2"), label) == 1
    assert traces(only("skill.file", "in", [f"{V1}:9"])) == 0


def test_other_filters_match_any_span_and_time_narrows_the_loads(summary):
    skill = only("skill.id", "equals", S1)
    cost = {
        "column_id": "cost",
        "filter_config": {
            "filter_type": "number",
            "filter_op": "greater_than",
            "filter_value": 1.5,
        },
    }
    assert summary(skill, cost)["traces"] == 2

    def at(op, value):
        return {
            "column_id": "start_time",
            "filter_config": {
                "filter_type": "datetime",
                "filter_op": op,
                "filter_value": value,
            },
        }

    early = (D1 + 30 * M).isoformat()
    assert summary(skill, at("greater_than", early))["traces"] == 2
    assert summary(skill, at("less_than", early))["cost_mean"] == 5
    excluded = [D1.isoformat(), early]
    assert summary(skill, at("not_between", excluded))["traces"] == 2
    assert summary(skill, at("not_equals", (D1 + M).isoformat()))["traces"] == 2
    assert summary(skill, at("greater_than", D3.isoformat()))["traces"] == 0
    for refused in (
        only("skill.in_scope", "equals", V1),
        only("skill.id", "contains", "x"),
        {
            "column_id": "no_such_column",
            "filter_config": {
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "x",
            },
        },
        at("sometime", early),
    ):
        with pytest.raises(trace_skills.UnsupportedFilterShapeError):
            trace_builder().build_summary(filters=[refused], verified_identities=[])


def test_trace_loads_and_spans(skills):
    whole = trace_builder(
        start=datetime(1970, 1, 1, tzinfo=UTC), end=datetime(2100, 1, 1, tzinfo=UTC)
    )
    ids = [uid("t1"), uid("t4"), uid("t10")]
    loads = skills.execute(whole.build_trace_loads(trace_ids=ids)).data
    assert [row["span_id"] for row in loads] == ["t1-load", "t1-batch", "t10-load"]
    failed = skills.execute(whole.build_trace_loads(trace_ids=ids, failed=True)).data
    assert pick(failed, "span_id", "skill_name", "error_type") == [
        ("t4-load", "Refund", "Timeout")
    ]
    with pytest.raises(ValueError):
        whole.build_trace_loads(trace_ids=[])

    spans = skills.execute(whole.build_spans(trace_ids=[uid("t1"), uid("x1")])).data
    by_id = {row["id"]: row for row in spans}
    assert [row["id"] for row in spans] == [
        "t1-root",
        "t1-load",
        "t1-batch",
        "t1-child",
        "x1-load",
        "x1-child",
    ]
    assert by_id["t1-child"]["version_ids"] == [V1, "other"]
    assert by_id["t1-root"]["attrs"] == {}
    assert by_id["x1-load"]["attrs"] == {
        "fi.context.id": CTX,
        "fi.context.version_id": CTX_V,
        "fi.context.digest": "sha256:ctx",
    }
    linked = json.loads(by_id["x1-load"]["attributes"])
    assert linked == {"fi.context.linked_skill_version_ids": [V1, V3]}


def test_an_embedded_skill_window_takes_the_enclosing_dates():
    query = f"SELECT 1 FROM spans WHERE {skill_bounds.WINDOW_BOUNDS}"
    bind = skill_bounds.bind_outer_skill_bounds
    bound = {
        skill_bounds.WINDOW_START: why_events.to_ns(D1),
        skill_bounds.WINDOW_END: why_events.to_ns(D2),
    }
    dates = {"start_date": D1.replace(tzinfo=None), "end_date": D2.isoformat()}
    assert bind(query, dates) == {**dates, **bound}
    assert bind(query, {"start_ns": 1, "end_ns": 2})[skill_bounds.WINDOW_END] == 2
    assert bind(query, bound) == bound
    assert bind("SELECT 1", dates) == dates
    # An unknown end is never guessed.
    assert bind(query, {"start_date": D1}) == {"start_date": D1}
    window = skill_bounds.SkillEvidenceWindow.from_filters(
        [
            {
                "column_id": "start_time",
                "filter_config": {"filter_op": "between", "filter_value": [D1, D2]},
            }
        ]
    )
    assert (window.condition, window.params) == (skill_bounds.WINDOW_BOUNDS, bound)


# -- session_trace_evidence -----------------------------------------------------------

CALL = uid("call")
MARK = {"fi.simulation.origin": "simulate", "fi.simulation.run_id": uid("run")}
NESTED = {"fi": {"simulator": {"call_execution_id": CALL}}}
# Every place a span can name something, as a sender's attributes, metadata and
# resource attributes. What it names is asked of the application's resolver.
SHAPES = {
    "flat link": ({"fi.simulator.call_execution_id": CALL.upper()}, {}, {}),
    "bare link": ({"callExecutionId": "not-a-uuid"}, {}, {}),
    "number link": ({"call_execution_id": 42}, {}, {}),
    "nested link": (NESTED, {}, {}),
    "metadata column": ({}, NESTED, {}),
    "metadata attribute": (
        {"metadata": json.dumps({"call_execution_id": CALL})},
        {},
        {},
    ),
    "eval attributes text": ({"eval_attributes": json.dumps(NESTED)}, {}, {}),
    "eval attributes object": ({"eval_attributes": NESTED}, {}, {}),
    "call log": ({"raw_log": {"id": "vapi-1", "transcript": "x" * 5000}}, {}, {}),
    "call log link": ({"raw_log": {"sid": "tw-1", **NESTED}}, {}, {}),
    "call log text": ({"raw_log": json.dumps({"call_id": "retell-1"})}, {}, {}),
    "call log twice text": ({"raw_log": json.dumps(json.dumps(NESTED))}, {}, {}),
    "empty call log": ({"raw_log": {"transcript": "nothing named"}}, {}, {}),
    "mark": (MARK, {}, {}),
    "mark is false": ({**MARK, "fi.simulation.origin": False}, {}, {}),
    "nested mark": (
        {},
        {"fi": {"simulation": {"origin": "x", "run_test_id": "r"}}},
        {},
    ),
    "resource mark": ({}, {}, MARK),
    "only talks of it": ({"note": "the simulator said call_execution_id"}, {}, {}),
    "quotes": ({"note": 'it\'s "quoted" \\ and é', **MARK}, {}, {}),
}


def named(attributes, metadata, resource):
    links, provider = simulation_recordings.span_call_links(
        attributes, metadata=metadata
    )
    marked, runs = simulation_recordings._mark_and_runs(attributes, metadata, resource)
    found = simulation_recordings.SpanEvidence(
        links, provider, marked, frozenset(runs) if marked else frozenset()
    )
    return (found,) if links or provider or marked else ()


@pytest.fixture(scope="module")
def talks(db):
    """A session per shape, and what decides where a trace belongs."""

    def said(trace, name, session, at=D1 + H, project="talks", **fields):
        return span(
            project,
            trace,
            f"{trace}-{name}",
            at,
            trace_session_id=session and uid(session),
            **fields,
        )

    rows = [
        said(
            shape,
            "root",
            shape,
            span_attributes=attributes,
            metadata=metadata,
            resource_attributes=resource,
        )
        for shape, (attributes, metadata, resource) in SHAPES.items()
    ]
    for row in rows:
        if row["trace_id"] == uid("metadata attribute"):
            # As the collector writes it: the attribute, and no metadata column.
            row["attrs_string"]["metadata"] = row.pop("metadata")
    link = {"span_attributes": {"call_execution_id": CALL}}
    by_backend = {
        "span_attributes": {"metadata": json.dumps({"call_execution_id": CALL})}
    }
    rows += [
        said("by backend", "root", "by backend", **by_backend),
        # Found in the window, read whole: the call is named the day after, by
        # a span that names no session.
        said("late", "root", "whole"),
        said("late", "child", None, D2 + H, parent_span_id="late-root", **link),
        said("quiet", "root", "whole"),
        # Not found in the window at all.
        said("old", "root", "whole", D1 - 5 * H, **link),
        # The sender claims another session.
        said(
            "claims",
            "root",
            "claimed",
            span_attributes={
                "session.id": "x",
                "session_id": "y",
                "call_execution_id": CALL,
            },
        ),
        # The same trace and session in another customer's project.
        said("quiet", "theirs", "whole", project="talks-2", **link),
        # One session under three ids.
        said("before", "root", "alias-new"),
        said("after", "root", "alias-b", **link),
    ]
    db.insert_rows("spans", rows)
    db.insert_rows(
        "trace_session_id_remap",
        [
            {"old_id": uid(old), "new_id": uid("alias-new"), "version": 1}
            for old in ("alias-a", "alias-b")
        ],
    )
    return min(uid("alias-a"), uid("alias-b"))


def session_page(*sessions, window=None, project="talks"):
    return session_trace_evidence.session_trace_evidence_query(
        project_id=uid(project),
        project_ids=None,
        window=window,
        filters=[
            {
                "column_id": "start_time",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [D1.isoformat(), D2.isoformat()],
                },
            }
        ],
        candidates=[(uid(project), session) for session in sessions],
    )


@pytest.fixture
def gate(db):
    def read_gate(page, execute=None):
        def live(sql, params, settings, timeout_ms):
            return db.query(sql, params, timeout_seconds=timeout_ms / 1000).as_dicts()

        # Through the function every surface uses, as a SessionPageScope.
        return simulation_recordings.read_trace_evidence(
            page, execute=execute or live, deadline=ReadDeadline.start(30_000)
        )

    gate.live = db
    return read_gate


def test_the_gate_reads_a_name_wherever_a_span_holds_it(gate, talks):
    found = gate(session_page(*map(uid, SHAPES)))
    assert (found.strict, found.strict_sessions) == ({}, frozenset())
    assert set(found.session_traces) == set(map(uid, SHAPES))
    decided = {shape: found.elements[uid("talks"), uid(shape)] for shape in SHAPES}
    assert decided == {shape: named(*sent) for shape, sent in SHAPES.items()}
    # The oracle itself is not empty.
    assert decided["flat link"][0].links == {CALL}
    assert decided["call log"][0].provider_call_id == "vapi-1"
    assert decided["resource mark"][0].run_references == {("run_id", uid("run"))}
    assert decided["empty call log"] == decided["only talks of it"] == ()


def test_the_gate_reads_a_metadata_attribute_the_backend_wrote(gate, talks):
    found = gate(session_page(uid("by backend")))
    [one] = found.elements[uid("talks"), uid("by backend")]
    assert one.links == {CALL}


def test_the_gate_reads_whole_traces_of_exactly_the_pages_sessions(gate, talks):
    found = gate(session_page(uid("whole"), talks, uid("claimed")))
    project = uid("talks")
    assert found.session_traces == {
        uid("whole"): {(project, uid("late")), (project, uid("quiet"))},
        talks: {(project, uid("before")), (project, uid("after"))},
        uid("claimed"): {(project, uid("claims"))},
    }
    assert {
        key[1]: [one.links for one in named_] for key, named_ in found.elements.items()
    } == {
        uid("late"): [{CALL}],
        uid("quiet"): [],
        uid("before"): [],
        uid("after"): [{CALL}],
        uid("claims"): [{CALL}],
    }
    # A hydration that read further back finds that trace as well.
    wider = gate(session_page(uid("whole"), window=(why_events.to_ns(D1 - 9 * H), 1)))
    assert (project, uid("old")) in wider.session_traces[uid("whole")]


def test_no_verdict_is_never_read_as_nothing_named(gate, db, talks, monkeypatch):
    unavailable = simulation_recordings.TraceEvidenceUnavailable
    whole = session_page(uid("whole"))
    for page in (
        session_page(uid("whole"), uid("no-such-session")),
        # An id that is not its remap group's own stands for no session here.
        session_page(uid("alias-new")),
    ):
        with pytest.raises(unavailable):
            gate(page)
    for candidates in ([], [(uid("talks-2"), uid("whole"))], [(uid("talks"), "")]):
        with pytest.raises(unavailable):
            session_trace_evidence.session_trace_evidence_query(
                project_id=uid("talks"),
                project_ids=None,
                filters=[],
                candidates=candidates,
            )

    def run_live(sql, params):
        return db.query(sql, params).as_dicts()

    def losing(sql, params, settings, timeout_ms):
        return [row for row in run_live(sql, params) if row.get("ev_part") != "trace"]

    def failing(sql, params, settings, timeout_ms):
        raise TimeoutError("late")

    for execute in (losing, failing):
        with pytest.raises(unavailable):
            gate(whole, execute)

    # A read past the server's memory is tried a trace at a time, then withheld.
    asked = []

    def overrun(sql, params, settings, timeout_ms):
        traces = params.get("ev_key_traces")
        if "FROM spans" in sql:  # not the read of what replaced spans had named
            asked.append(traces)
        if traces and uid("late") in traces:
            raise TrajectDbRateLimitError("memory", code=241)
        return run_live(sql, params)

    found = gate(whole, overrun)
    assert found.strict == {(uid("talks"), uid("late")): "cap_overrun"}
    assert found.elements == {(uid("talks"), uid("quiet")): ()}
    assert len([traces for traces in asked if traces]) == 3


def test_the_gate_withholds_what_is_too_large_to_read(gate, talks, monkeypatch):
    page = [uid("whole"), uid("mark")]
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_CAP", 0)
    found = gate(session_page(*page))
    assert set(found.strict.values()) == {"overflow"}
    assert {key[1] for key in found.strict} == {uid("late"), uid("mark")}
    monkeypatch.undo()

    # "whole" has a trace of two spans, and three spans in all.
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_MAX_ROWS", 1)
    assert gate(session_page(*page)).strict_sessions == {uid("whole")}
    monkeypatch.undo()
    monkeypatch.setattr(simulation_recordings, "EVIDENCE_PAGE_ROWS", 3)
    assert gate(session_page(*page)).strict_sessions == {uid("whole")}
    monkeypatch.undo()
    monkeypatch.setattr(session_trace_evidence, "MAX_PAGE_TRACES", 1)
    assert gate(session_page(*page)).strict_sessions == set(page)


def test_the_window_of_a_hydration():
    read = session_trace_evidence.hydration_window
    assert read({"window_start_ns": 1, "window_end_ns": 2, "limit": 3}) == (1, 2)
    assert (
        read({"window_start_ns": 1})
        is read({"window_start_ns": True})
        is read(None)
        is None
    )
    assert session_trace_evidence.session_evidence_key(CALL.upper()) == CALL
    assert session_trace_evidence.session_evidence_key("chat 1") == "chat 1"
