"""The TrajectDB writers against a real server.

Starts a throwaway ``trajectdb serve``, applies the shipped schema and writes
through the package. It needs the binary: ``TRAJECTDB_TEST_BINARY``, or
``trajectdb`` on ``PATH``; without it the live tests are skipped. No Django,
ClickHouse or PostgreSQL is needed:

    uv run --no-project --with pytest --with urllib3 --with pyjwt \
        --with structlog --with opentelemetry-sdk \
        python -m pytest -c /dev/null --rootdir . --noconftest \
        tracer/services/trajectdb/writers/tests/test_writers_live.py

``TRAJECTDB_TEST_PORT`` fixes the port (default: a free one).
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tracer.services.trajectdb.apply_schema import TrajectDBHTTP
from tracer.services.trajectdb.apply_schema import main as apply_schema
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.services.trajectdb.errors import (
    TrajectDbConnectionError,
    TrajectDbError,
    TrajectDbQueryError,
)
from tracer.services.trajectdb.retention import _sql_literal
from tracer.services.trajectdb.writers import (
    adapter,
    deletes,
    dimensions,
    spans,
    tags,
    traces,
)

START = datetime(2026, 12, 1, 1, 0, 0, 123456, tzinfo=UTC)
PROJECT = "aaaaaaaa-0000-4000-8000-00000000000a"
OTHER_PROJECT = "bbbbbbbb-0000-4000-8000-00000000000b"
ORG = "cccccccc-0000-4000-8000-00000000000c"

# What the collector sends (deletedTracesQuery in
# fi-collector/pkg/tdbwriter/deleted_traces.go), character for character.
COLLECTOR_DELETED_TRACES_SQL = (
    "SELECT DISTINCT trace_id FROM deleted_traces"
    " WHERE project_id = {project_id:String}"
    " AND trace_id IN {trace_ids:Array(String)}"
)


# Columns of each table once ``schema/`` is applied.
SHIPPED_COLUMNS: dict[str, set[str]] = {}


# -- server ----------------------------------------------------------------------


def _columns(client: TrajectDbClient) -> dict[str, set[str]]:
    found = {}
    for table in (
        "spans",
        "curated_end_users",
        "curated_trace_sessions",
        "curated_traces",
        "saved_tags",
        "deleted_traces",
    ):
        try:
            rows = client.query(f"DESCRIBE TABLE {table}").rows
        except TrajectDbQueryError:
            rows = []
        found[table] = {str(row[0]) for row in rows}
    return found


def _binary() -> str | None:
    return (
        os.environ.get("TRAJECTDB_TEST_BINARY")
        or os.environ.get("TRAJECTDB_BINARY")
        or shutil.which("trajectdb")
    )


def _port() -> int:
    if configured := os.environ.get("TRAJECTDB_TEST_PORT"):
        return int(configured)
    preferred = 14582
    with socket.socket() as check:
        check.settimeout(0.2)
        if check.connect_ex(("127.0.0.1", preferred)) != 0:
            return preferred
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture(scope="module")
def tdb(tmp_path_factory) -> Iterator[TrajectDbClient]:
    binary = _binary()
    if not binary:
        pytest.skip("no trajectdb binary: set TRAJECTDB_TEST_BINARY")
    directory: Path = tmp_path_factory.mktemp("tdb-writers")
    url = f"http://127.0.0.1:{_port()}"
    # The server also reads TRAJECTDB_* variables; keep the caller's out.
    env = {k: v for k, v in os.environ.items() if not k.startswith("TRAJECTDB_")}
    env["TRAJECTDB_AUTO_COST_ESTIMATION"] = "false"
    log_path = directory / "server.log"
    with log_path.open("wb") as log:
        process = subprocess.Popen(
            [
                binary,
                "serve",
                "--data",
                str(directory / "data"),
                "--bind",
                url.removeprefix("http://"),
                "--drain-secs",
                "0",
            ],
            stdout=log,
            stderr=subprocess.STDOUT,
            env=env,
        )
    client = TrajectDbClient(url)
    try:
        for _ in range(150):
            if process.poll() is not None:
                raise RuntimeError(log_path.read_text()[-2_000:])
            try:
                client.readyz(timeout_seconds=1)
                break
            except TrajectDbError:
                time.sleep(0.1)
        else:
            raise RuntimeError(log_path.read_text()[-2_000:])
        assert apply_schema(["--url", url]) == 0
        SHIPPED_COLUMNS.update(_columns(client))
        yield client
    finally:
        client.close()
        process.terminate()
        try:
            process.wait(15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        shutil.rmtree(directory, ignore_errors=True)


# -- data ------------------------------------------------------------------------


def new_trace() -> str:
    return str(uuid.uuid4())


def span(trace_id: str, span_id: str = "00000000000000a1", **fields) -> dict[str, Any]:
    """A stored span as ``spans.stored_spans`` returns it."""
    return {
        **dict.fromkeys(adapter.SPAN_FIELDS),
        "id": span_id,
        "project_id": uuid.UUID(PROJECT),
        "trace_id": uuid.UUID(trace_id),
        "org_id": uuid.UUID(ORG),
        "name": "root",
        "observation_type": "llm",
        "start_time": START,
        "end_time": START + timedelta(seconds=1),
        "latency_ms": 1000,
        "status": "OK",
        "created_at": START,
        "updated_at": START,
        "deleted": False,
        "trace_session_id": None,
        "trace_name": "a trace",
        **fields,
    }


def read(tdb: TrajectDbClient, trace_id: str, *columns: str) -> list[dict[str, Any]]:
    return tdb.query(
        f"SELECT {', '.join(columns)} FROM spans"
        " WHERE trace_id = {t:String} ORDER BY project_id, span_id",
        {"t": trace_id},
    ).as_dicts()


def read_one(tdb: TrajectDbClient, trace_id: str, *columns: str) -> dict[str, Any]:
    (row,) = read(tdb, trace_id, *columns)
    return row


# -- the row, without a server -----------------------------------------------------


def test_a_literal_escapes_backslashes_before_quotes():
    assert _sql_literal("a") == "'a'"
    assert _sql_literal("it's") == "'it''s'"
    assert _sql_literal("ends with \\") == "'ends with \\\\'"
    assert _sql_literal("\\'") == "'\\\\'''"


def test_attributes_are_split_as_the_collector_splits_them():
    strings, numbers, booleans, overflow = adapter.split_attributes(
        {
            "s": "text",
            "i": 3,
            "f": 1.5,
            "b": True,
            "none": None,
            "list": [1],
            "big": 2**60,
            "nan": float("nan"),
            "llm.prompts": "kept whole",
            "llm.prompt_template.version": "typed",
            "metadata": json.dumps({"score": 7, "ok": False, "text": "x"}),
        }
    )
    assert numbers == {"i": 3.0, "f": 1.5, "metadata.score": 7.0}
    assert booleans == {"b": 1, "metadata.ok": 0}
    assert set(strings) == {"s", "llm.prompt_template.version", "metadata"}
    assert set(overflow) == {"none", "list", "big", "nan", "llm.prompts"}


def test_a_metadata_object_with_a_repeated_key_derives_nothing():
    _, numbers, _, _ = adapter.split_attributes({"metadata": '{"a": 1, "a": 2}'})
    assert numbers == {}


@pytest.mark.parametrize(
    "bad",
    [
        {"project_id": None},
        {"id": ""},
        {"project_id": "not-a-uuid"},
        {"span_attributes": "{broken"},
        {"start_time": None, "end_time": None, "created_at": None},
    ],
)
def test_a_span_without_its_identity_or_a_form_is_refused(bad):
    with pytest.raises(adapter.AdapterError):
        adapter.span_row(span(new_trace(), **bad), ingested_at_ns=1)


@pytest.mark.parametrize(
    ("stamp", "expected"),
    [
        (1_798_592_400, 1_798_592_400_000_000_000),
        (1_798_592_400_123, 1_798_592_400_123_000_000),
        (1_798_592_400_123_456, 1_798_592_400_123_456_000),
        (1_798_592_400_123_456_789, 1_798_592_400_123_456_789),
        ("2026-12-30T01:00:00+00:00", 1_798_592_400_000_000_000),
        ("not a time", 0),
        (float("inf"), 0),
        (None, 0),
    ],
)
def test_event_times_are_read_in_every_unit(stamp, expected):
    (event,) = adapter.event_rows([{"name": "e", "timestamp": stamp, "extra": 1}])
    assert event == {"name": "e", "timestamp_ns": expected, "attributes": {"extra": 1}}


def test_a_trace_id_has_one_form():
    trace_id = new_trace()
    assert adapter.trace_key(uuid.UUID(trace_id).hex.upper()) == trace_id
    assert adapter.trace_key("call-17") == "call-17"


@pytest.mark.parametrize(
    ("raw_tags", "expected"),
    [
        (["prod", "canary"], ["prod", "canary"]),
        ('["prod","canary"]', ["prod", "canary"]),
        ({"values": ["prod", "canary"]}, ["prod", "canary"]),
        ({"values": ("prod", "canary")}, ["prod", "canary"]),
        ('{"values":["prod","canary"]}', ["prod", "canary"]),
        (
            {
                "values": [
                    "prod",
                    "",
                    None,
                    {"name": "red", "color": "#EF4444"},
                    {"name": ""},
                    42,
                    True,
                    "50%_<x>&",
                ]
            },
            ["prod", "red", "42", "true", "50%_<x>&"],
        ),
        (
            '{"values":["prod","",null,{"name":"red","color":"#EF4444"},{"name":""},42,true,"50%_<x>&"]}',
            ["prod", "red", "42", "true", "50%_<x>&"],
        ),
        (
            {
                "values": [
                    {"string_value": "prod"},
                    {"stringValue": "canary"},
                    {"string_value": ""},
                    {"stringValue": None},
                    {"int_value": 42},
                    {"intValue": "7"},
                    {"int_value": 0},
                    {"double_value": 3.5},
                    {"doubleValue": 0.25},
                    {"bool_value": True},
                    {"boolValue": False},
                    {"name": "red", "color": "#EF4444"},
                ]
            },
            ["prod", "canary", "42", "7", "0", "3.5", "0.25", "true", "false", "red"],
        ),
        (
            '{"values":[{"string_value":"prod"},{"stringValue":"canary"},{"string_value":""},{"stringValue":null},{"int_value":42},{"intValue":"7"},{"double_value":3.5},{"doubleValue":0.25},{"bool_value":true},{"boolValue":false},{"name":"red","color":"#EF4444"}]}',
            ["prod", "canary", "42", "7", "3.5", "0.25", "true", "false", "red"],
        ),
        (
            {"values": [{"string_value": "prod", "extra": 1}]},
            ['{"string_value": "prod", "extra": 1}'],
        ),
        ({"values": []}, []),
        ('{"values":[]}', []),
        ({"values": ["", None]}, []),
        ({"values": None}, []),
        ({"values": "not-a-list"}, []),
        ({"values": 123}, []),
        ({"k": "v"}, []),
        ('{"k":"v"}', []),
        ({"VALUES": ["prod"]}, []),
        ('{"values":["unterminated', []),
    ],
)
def test_tag_names_unwraps_wrapped_values_shape(raw_tags, expected):
    assert adapter.tag_names(raw_tags) == expected


def test_wrapped_values_tags_match_plain_list_in_span_index_and_trace_rows():
    plain = ["prod", "red", 'a,"b"', "50%_<x>&"]
    trace_id = new_trace()
    base = adapter.span_row(span(trace_id, tags=plain), ingested_at_ns=1)
    expected_mark = '["prod","red","a,\\"b\\"","50%_<x>&"]'
    assert base["tags"] == plain
    assert base["attrs_string"][adapter.TAGS_MARK] == expected_mark
    assert adapter.search_index_row(base)[0]["tags_text"] == expected_mark

    for wrapped in (
        {"values": ["prod", "", None, {"name": "red", "color": "#EF4444"}, 'a,"b"', "50%_<x>&"]},
        '{"values":["prod","",null,{"name":"red","color":"#EF4444"},"a,\\"b\\"","50%_<x>&"]}',
        {
            "values": [
                {"string_value": "prod"},
                {"stringValue": ""},
                {"string_value": None},
                {"name": "red", "color": "#EF4444"},
                {"stringValue": 'a,"b"'},
                {"string_value": "50%_<x>&"},
            ]
        },
        '{"values":[{"string_value":"prod"},{"stringValue":""},{"string_value":null},{"name":"red","color":"#EF4444"},{"stringValue":"a,\\"b\\""},{"string_value":"50%_<x>&"}]}',
    ):
        row = adapter.span_row(span(trace_id, tags=wrapped), ingested_at_ns=1)
        assert row["tags"] == plain
        assert row["attrs_string"][adapter.TAGS_MARK] == expected_mark
        assert adapter.search_index_row(row)[0]["tags_text"] == expected_mark
        trace = adapter.trace_row(_trace(trace_id, tags=wrapped), version_ns=1)
        assert json.loads(trace["tags"]) == plain


# -- spans -------------------------------------------------------------------------


def test_the_literal_round_trips_through_the_server(tdb):
    http = TrajectDBHTTP(tdb._base_url)
    for value in ("plain", "it's", "back\\slash", "trailing\\", "\\'", "' OR 1=1 --"):
        reply = http.execute(f"SELECT {_sql_literal(value)} AS v FORMAT JSONEachRow")
        text = reply if isinstance(reply, str) else reply.decode()
        assert json.loads(text)["v"] == value


def test_a_span_is_stored_with_every_field(tdb):
    trace_id = new_trace()
    before = time.time_ns()
    stored = spans.write_spans(
        [
            span(
                trace_id,
                parent_span_id=None,
                input={"q": "hi"},
                output="yo",
                model="m1",
                provider="openai",
                operation_name="chat",
                prompt_tokens=3,
                completion_tokens=4,
                total_tokens=9,
                cost=0.5,
                status_message="fine",
                tags=[{"name": "red", "color": "#EF4444"}, "blue", None],
                metadata={"plan": "pro"},
                span_events=[{"name": "tok", "timestamp": 1_798_592_400_000}],
                eval_status="Completed",
                semconv_source="traceai",
                trace_session_id=uuid.UUID(ORG),
                end_user_id=uuid.UUID(OTHER_PROJECT),
                prompt_version_id=uuid.UUID(PROJECT),
                prompt_label_id=uuid.UUID(ORG),
                span_attributes={
                    "user.id": "u-1",
                    "n": 2,
                    "flag": True,
                    "items": [1, 2],
                    "fi.cost.kind": "unknown",
                    "langfuse.environment": "staging",
                },
                resource_attributes={"service.name": "svc", "service.version": "1.2"},
                model_parameters={"temperature": 0.1},
            )
        ],
        client=tdb,
    )
    assert stored == 1
    row = read_one(
        tdb,
        trace_id,
        *("project_id", "span_id", "id", "parent_span_id", "name", "trace_name"),
        *("observation_type", "service_name", "start_ns", "duration_ms", "status"),
        *("status_message", "model", "provider", "operation_name", "input_tokens"),
        *("output_tokens", "total_tokens", "cost_usd", "cost_unknown", "org_id"),
        *("trace_session_id", "end_user_id", "prompt_version", "environment"),
        *("release", "semconv_source", "eval_status", "input", "output", "tags"),
        *("events", "attributes_extra", "metadata", "resource_attrs", "attributes"),
        *("_version", "ingested_at_ns", "is_deleted"),
    )
    attributes = row.pop("attributes")
    ingested = row.pop("ingested_at_ns")
    assert json.loads(row.pop("attributes_extra")) == {
        "items": [1, 2],
        "model_parameters": {"temperature": 0.1},
    }
    assert json.loads(row.pop("resource_attrs"))["service.name"] == "svc"
    assert row == {
        "project_id": PROJECT,
        "span_id": "00000000000000a1",
        "id": "00000000000000a1",
        "parent_span_id": None,
        "name": "root",
        "trace_name": "a trace",
        "observation_type": "llm",
        "service_name": "svc",
        "start_ns": adapter.epoch_ns(START),
        "duration_ms": 1000.0,
        "status": "OK",
        "status_message": "fine",
        "model": "m1",
        "provider": "openai",
        "operation_name": "chat",
        "input_tokens": 3,
        "output_tokens": 4,
        "total_tokens": 7,  # the server's own sum; see the attribute below
        "cost_usd": 0.5,
        "cost_unknown": 1,
        "org_id": ORG,
        "trace_session_id": ORG,
        "end_user_id": OTHER_PROJECT,
        "prompt_version": PROJECT,
        "environment": "staging",
        "release": "1.2",
        "semconv_source": "traceai",
        "eval_status": "Completed",
        "input": '{"q": "hi"}',
        "output": "yo",
        "tags": ["red", "blue"],
        "events": [{"attributes": {}, "name": "tok", "timestamp_ns": 1_798_592_400_000_000_000}],
        "metadata": '{"plan": "pro"}',
        "_version": adapter.epoch_ns(START),
        "is_deleted": 0,
    }
    assert isinstance(ingested, int) and before <= ingested <= time.time_ns()
    assert attributes["user.id"] == "u-1"
    assert attributes["n"] == 2.0
    assert attributes["flag"] is True
    assert attributes["prompt_label_id"] == ORG
    assert attributes["gen_ai.usage.total_tokens"] == 9.0


def test_wrapped_values_tags_round_trip_through_live_trajectdb(tdb):
    trace_id = new_trace()
    expected_tags = ["prod", "red", "50%_<x>&"]
    expected_mark = '["prod","red","50%_<x>&"]'
    cases = [
        ("00000000000000b1", ["prod", {"name": "red", "color": "#EF4444"}, "50%_<x>&"], expected_tags, expected_mark),
        (
            "00000000000000b2",
            {"values": ["prod", "", None, {"name": "red", "color": "#EF4444"}, {"name": ""}, "50%_<x>&"]},
            expected_tags,
            expected_mark,
        ),
        (
            "00000000000000b3",
            '{"values":["prod","",null,{"name":"red","color":"#EF4444"},{"name":""},"50%_<x>&"]}',
            expected_tags,
            expected_mark,
        ),
        (
            "00000000000000b6",
            {"values": [{"string_value": "prod"}, {"stringValue": ""}, {"string_value": None}, {"name": "red", "color": "#EF4444"}, {"stringValue": "50%_<x>&"}]},
            expected_tags,
            expected_mark,
        ),
        (
            "00000000000000b7",
            '{"values":[{"string_value":"prod"},{"stringValue":""},{"string_value":null},{"name":"red","color":"#EF4444"},{"stringValue":"50%_<x>&"}]}',
            expected_tags,
            expected_mark,
        ),
        ("00000000000000b4", {"k": "v"}, [], "[]"),
        ("00000000000000b5", '{"values":null}', [], "[]"),
    ]
    assert (
        spans.write_spans(
            [span(trace_id, span_id, tags=raw_tags) for span_id, raw_tags, _, _ in cases],
            client=tdb,
        )
        == len(cases)
    )
    stored = {
        row["span_id"]: row
        for row in read(tdb, trace_id, "span_id", "tags", "attributes")
    }
    indexed = {
        row["span_id"]: row["tags_text"]
        for row in tdb.query(
            f"SELECT span_id, tags_text FROM {adapter.SEARCH_INDEX_TABLE}"
            " WHERE trace_id = {t:String}",
            {"t": trace_id},
        ).as_dicts()
    }
    for span_id, _, want_tags, want_mark in cases:
        assert stored[span_id]["tags"] == want_tags
        assert stored[span_id]["attributes"][adapter.TAGS_MARK] == want_mark
        assert indexed[span_id] == want_mark

    wrapped_trace_map, wrapped_trace_json = new_trace(), new_trace()
    traces.insert_trace_rows(
        [
            adapter.trace_row(
                _trace(wrapped_trace_map, tags={"values": ["prod", "", None, "red"]}),
                version_ns=100,
            ),
            adapter.trace_row(
                _trace(wrapped_trace_json, tags='{"values":["prod",null,"red"]}'),
                version_ns=100,
            ),
        ],
        client=tdb,
    )
    live_traces = {
        row["trace_id"]: json.loads(row["tags"])
        for row in traces.live_trace_rows(
            [PROJECT], [wrapped_trace_map, wrapped_trace_json], client=tdb
        )
    }
    assert live_traces == {
        wrapped_trace_map: ["prod", "red"],
        wrapped_trace_json: ["prod", "red"],
    }


def test_an_as_of_read_can_select_on_ingested_at_ns(tdb):
    first, second = new_trace(), new_trace()
    spans.write_spans([span(first)], client=tdb)
    cutoff = time.time_ns()
    spans.write_spans([span(second)], client=tdb)
    rows = tdb.query(
        "SELECT trace_id FROM spans WHERE ingested_at_ns <= {cutoff:UInt64}"
        " AND trace_id IN {ids:Array(String)}",
        {"cutoff": cutoff, "ids": [first, second]},
    ).rows
    assert rows == [(first,)]


NAMES_OF_COLUMNS = (
    "project_id",
    "workspace_id",
    "id",
    "trace_session_id",
    "end_user_id",
    "input",
    "output",
    "trace_name",
    "prompt_version",
)


@pytest.mark.parametrize("field", ["span_attributes", "metadata", "resource_attributes"])
@pytest.mark.parametrize("known", [True, False])
def test_a_senders_attributes_never_replace_a_column(tdb, field, known):
    """An attribute named project_id must not move a span to that project."""
    trace_id = new_trace()
    planted = dict.fromkeys(NAMES_OF_COLUMNS, "planted") | {"project_id": OTHER_PROJECT}
    ours = (
        {
            "trace_session_id": ORG,
            "end_user_id": ORG,
            "input": "in",
            "output": "out",
            "prompt_version_id": ORG,
        }
        if known
        else {"trace_name": None}
    )
    spans.write_spans([span(trace_id, **{field: planted}, **ours)], client=tdb)
    row = read_one(tdb, trace_id, *NAMES_OF_COLUMNS, "session_id", "user_id")
    assert row == {
        "project_id": PROJECT,
        "workspace_id": "",
        "id": "00000000000000a1",
        "trace_session_id": ORG if known else "",
        "session_id": ORG if known else "",
        "end_user_id": ORG if known else "",
        "user_id": ORG if known else "",
        "input": "in" if known else "",
        "output": "out" if known else "",
        "trace_name": "a trace" if known else "",
        "prompt_version": ORG if known else "",
    }
    if field == "span_attributes":
        extra = json.loads(read_one(tdb, trace_id, "attributes_extra")["attributes_extra"])
        assert extra["project_id"] == OTHER_PROJECT, "the sender's value is kept"


LINK = {"call_execution_id": "0b9a3c1e-0000-4000-8000-0000000000ca"}


@pytest.mark.parametrize(
    ("column", "attribute", "metadata", "extra"),
    [
        # traceAI: only the attribute. It becomes the span's metadata.
        (None, json.dumps(LINK), LINK, None),
        (None, LINK, LINK, None),
        # Both: joined, and nothing left over.
        ({"plan": "pro"}, json.dumps(LINK), {**LINK, "plan": "pro"}, None),
        ({"plan": "pro"}, json.dumps({**LINK, "plan": "pro"}), {**LINK, "plan": "pro"}, None),
        # Both name the call: the span's own wins, the other is kept as sent.
        (
            {"call_execution_id": "own"},
            json.dumps(LINK),
            {"call_execution_id": "own"},
            json.dumps(LINK),
        ),
        # Not an object: kept as sent.
        ({"plan": "pro"}, "just text", {"plan": "pro"}, "just text"),
        ({"plan": "pro"}, ["a"], {"plan": "pro"}, ["a"]),
        ({"plan": "pro"}, 5, {"plan": "pro"}, 5.0),
        ({"plan": "pro"}, "", {"plan": "pro"}, None),
        ({"plan": "pro"}, None, {"plan": "pro"}, None),
    ],
)
def test_the_metadata_attribute_is_never_lost(tdb, column, attribute, metadata, extra):
    trace_id = new_trace()
    sent = span(trace_id, metadata=column, span_attributes={"metadata": attribute})
    spans.write_spans([sent], client=tdb)
    row = read_one(tdb, trace_id, "metadata", "attributes", "attributes_extra")
    assert json.loads(row["metadata"]) == metadata
    assert json.loads(row["attributes"]["metadata"]) == metadata
    assert json.loads(row["attributes_extra"]).get("metadata") == extra


def test_metadata_cannot_replace_a_column_or_hide_the_span(tdb):
    """The server spreads the metadata's keys over the span's attributes."""
    trace_id = new_trace()
    planted = {
        **dict.fromkeys(NAMES_OF_COLUMNS, "planted"),
        "project_id": OTHER_PROJECT,
        "org_id": OTHER_PROJECT,
        "tracer_project_id": OTHER_PROJECT,
        "is_deleted": 1,
        "_peerdb_is_deleted": 1,
        "_version": "9999999999999999999",
        "_peerdb_version": "9999999999999999999",
        "ingested_at_ns": 1,
    }
    sent = span(trace_id, span_attributes={"metadata": json.dumps(planted)})
    spans.write_spans([sent], client=tdb)
    columns = ("project_id", "org_id", "id", "workspace_id", "_version", "is_deleted")
    assert read_one(tdb, trace_id, *columns) == {
        "project_id": PROJECT,
        "org_id": ORG,
        "id": sent["id"],
        "workspace_id": "",
        "_version": adapter.epoch_ns(START),
        "is_deleted": 0,
    }


@pytest.mark.parametrize("metadata", [None, {"plan": "pro"}])
@pytest.mark.parametrize("attribute", [None, json.dumps(LINK)])
def test_a_removed_attribute_goes_whatever_the_metadata(tdb, metadata, attribute):
    """With metadata in it, a row sent again was merged into the stored one."""
    trace_id = new_trace()
    sent = {"metadata": attribute} if attribute else {}
    first = span(
        trace_id,
        metadata={**(metadata or {}), "old": "x"},
        span_attributes={**sent, "gone": "x", "n": 1, "flag": True},
    )
    second = {
        **first,
        "metadata": metadata,
        "span_attributes": {**sent, "kept": "y"},
        "updated_at": START + timedelta(seconds=5),
    }
    spans.write_spans([first], client=tdb)
    spans.write_spans([second], client=tdb)
    row = read_one(tdb, trace_id, "attributes", "metadata")
    assert row["attributes"]["kept"] == "y"
    assert not {"gone", "n", "flag", "old"} & set(row["attributes"])
    assert json.loads(row["metadata"]) == {
        **(LINK if attribute else {}),
        **(metadata or {}),
    }


def test_a_newer_write_replaces_the_span_and_an_older_one_does_not(tdb):
    trace_id = new_trace()
    first = span(
        trace_id,
        input="secret",
        tags=["a"],
        span_attributes={"gone": "x", "kept": "1"},
    )
    later = START + timedelta(seconds=5)
    spans.write_spans([first], client=tdb)
    spans.write_spans(
        [
            {
                **first,
                "input": None,
                "tags": [],
                "span_attributes": {"kept": "2"},
                "start_time": START + timedelta(hours=3),
                "observation_type": "tool",
                "updated_at": later,
            }
        ],
        client=tdb,
    )
    columns = ("input", "tags", "attributes", "observation_type", "start_ns")
    row = read_one(tdb, trace_id, *columns)
    assert row["input"] == ""
    assert row["tags"] == []
    assert row["attributes"]["kept"] == "2"
    assert "gone" not in row["attributes"]
    assert row["observation_type"] == "tool"
    assert row["start_ns"] == adapter.epoch_ns(START + timedelta(hours=3))

    spans.write_spans([first], client=tdb)
    assert read_one(tdb, trace_id, *columns) == row


def test_a_bad_row_does_not_take_the_batch_with_it(tdb):
    trace_id = new_trace()
    good = [
        adapter.span_row(span(trace_id, f"{n:016x}"), ingested_at_ns=time.time_ns())
        for n in range(1, 6)
    ]
    bad = {**good[0], "span_id": "bad", "id": "bad", "start_time": "2300-01-01 00:00:00"}
    assert spans.insert_span_rows([*good[:2], bad, *good[2:]], client=tdb) == 5
    assert len(read(tdb, trace_id, "span_id")) == 5
    with pytest.raises(TrajectDbQueryError):
        spans.insert_span_rows([bad], client=tdb)


def test_a_time_the_server_would_refuse_falls_back(tdb):
    trace_id = new_trace()
    spans.write_spans(
        [span(trace_id, start_time=datetime(1960, 1, 1, tzinfo=UTC), end_time=None)],
        client=tdb,
    )
    assert read_one(tdb, trace_id, "start_ns")["start_ns"] == adapter.epoch_ns(START)


def test_a_misspelled_column_raises_and_stores_nothing(tdb):
    trace_id = new_trace()
    row = adapter.span_row(span(trace_id), ingested_at_ns=1)
    with pytest.raises(TrajectDbQueryError, match="deterministic_client"):
        spans.insert_span_rows([{**row, "input_tokns": 1}], client=tdb)
    assert read(tdb, trace_id, "span_id") == []


def test_large_batches_are_cut_into_inserts(tdb):
    trace_id = new_trace()
    small = TrajectDbClient(tdb._base_url, max_batch_bytes=60_000)
    batch = [span(trace_id, f"{n:016x}", input="x" * 9_000) for n in range(40)]
    assert spans.write_spans(batch, client=small) == 40
    assert deletes.live_span_counts(PROJECT, [trace_id], client=tdb) == {trace_id: 40}


def test_a_span_marked_deleted_is_erased_and_its_trace_is_not(tdb):
    trace_id = new_trace()
    spans.write_spans(
        [span(trace_id), span(trace_id, "00000000000000a2")], client=tdb
    )
    spans.write_spans([span(trace_id, deleted=True)], client=tdb)
    assert [r["span_id"] for r in read(tdb, trace_id, "span_id")] == [
        "00000000000000a2"
    ]
    assert deletes.deleted_trace_ids(PROJECT, [trace_id], client=tdb) == set()


def test_a_span_that_moves_leaves_nothing_behind(tdb):
    old, new = new_trace(), new_trace()
    before = span(old)
    after = {**before, "trace_id": new, "updated_at": START + timedelta(seconds=1)}
    spans.write_spans([before], client=tdb)
    moved = spans._left_behind([after], [before])
    assert moved == [(PROJECT, old, before["id"])]
    spans.write_spans([after], moved=moved, client=tdb)
    assert read(tdb, old, "span_id") == []
    assert len(read(tdb, new, "span_id")) == 1
    assert spans._left_behind([before], [before]) == []


def test_changed_spans_ignores_updated_at():
    before = span(new_trace())
    same = {**before, "updated_at": START + timedelta(days=1)}
    assert spans.changed_spans([same], [before]) == []
    assert spans.changed_spans([{**same, "name": "new"}], [before])
    assert spans.changed_spans([same], []) == [same]


# -- after a commit: queue what could not be written ---------------------------------


class _Task:
    name = "task"

    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[list[Any]] = []
        self.error = error

    def apply_async(self, *, args, dispatch_timeout_seconds) -> None:
        if self.error:
            raise self.error
        self.calls.append(args)


@pytest.fixture
def tasks(monkeypatch):
    """Stands in for ``tracer.tasks.span_tombstones``, which needs Temporal."""
    import sys

    module = SimpleNamespace(
        store_spans_task=_Task(),
        store_traces_task=_Task(),
        tombstone_trace_spans_task=_Task(),
        tombstone_session_spans_task=_Task(),
    )
    monkeypatch.setitem(sys.modules, "tracer.tasks", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "tracer.tasks.span_tombstones", module)
    return module


def _down(*_args, **_kwargs):
    raise TrajectDbConnectionError("refused")


def test_a_failed_write_is_queued_by_id_only(tasks, monkeypatch):
    monkeypatch.setattr(spans, "write_spans", _down)
    trace_id = new_trace()
    before = span(new_trace())
    after = {**before, "trace_id": trace_id, "input": "content"}
    gone = span(trace_id, "00000000000000a9", deleted=True)
    assert spans.store_spans([after, gone], previous=[before]) is False
    assert tasks.store_spans_task.calls == [
        [
            [after["id"], gone["id"]],
            [
                [PROJECT, str(before["trace_id"]), before["id"]],
                [PROJECT, trace_id, gone["id"]],
            ],
        ]
    ]


def test_a_write_neither_the_server_nor_the_queue_took_raises(tasks, monkeypatch):
    monkeypatch.setattr(spans, "write_spans", _down)
    tasks.store_spans_task.error = RuntimeError("no Temporal")
    with pytest.raises(TrajectDbConnectionError):
        spans.store_spans([span(new_trace())])


def test_a_programming_error_is_not_taken_for_an_outage(tasks, monkeypatch):
    def broken(*_args, **_kwargs):
        raise KeyError("id")

    monkeypatch.setattr(spans, "write_spans", broken)
    with pytest.raises(KeyError):
        spans.store_spans([span(new_trace())])
    assert tasks.store_spans_task.calls == []


def test_a_queued_job_does_not_delete_a_span_that_moved_back(tdb, monkeypatch):
    trace_id = new_trace()
    current = span(trace_id)
    monkeypatch.setattr(spans, "stored_spans", lambda _ids: [current])
    monkeypatch.setattr(spans, "get_trajectdb_client", lambda: tdb)
    monkeypatch.setattr(deletes, "get_trajectdb_client", lambda: tdb)
    assert spans.resend_spans([current["id"]], [[PROJECT, trace_id, current["id"]]]) == 1
    assert len(read(tdb, trace_id, "span_id")) == 1


# -- deletes -------------------------------------------------------------------------


def collector_sees_deleted(tdb, project_id: str, *trace_ids: str) -> set[str]:
    rows = tdb.query(
        COLLECTOR_DELETED_TRACES_SQL,
        {"project_id": project_id, "trace_ids": list(trace_ids)},
    ).rows
    return {row[0] for row in rows}


def test_a_deleted_trace_is_gone_and_the_collector_refuses_it(tdb):
    trace_id, kept = new_trace(), new_trace()
    spans.write_spans(
        [
            span(trace_id, trace_session_id=ORG),
            span(trace_id, "00000000000000a2"),
            span(kept),
        ],
        client=tdb,
    )
    tdb.upsert_scores(
        [
            {
                "trace_id": trace_id,
                "span_id": "00000000000000a1",
                "name": "q",
                "value": 1,
                "project_id": PROJECT,
            }
        ]
    )
    found: dict[str, set[str]] = {}
    # The id as a client may send it.
    asked = uuid.UUID(trace_id).hex.upper()
    assert deletes.delete_traces(PROJECT, [asked], collect=found, client=tdb) == 2
    assert found == {trace_id: {"00000000000000a1", "00000000000000a2"}}
    assert deletes.live_span_counts(PROJECT, [trace_id, kept], client=tdb) == {kept: 1}
    assert collector_sees_deleted(tdb, PROJECT, trace_id, kept) == {trace_id}
    assert collector_sees_deleted(tdb, OTHER_PROJECT, trace_id) == set()
    assert not tdb.query(
        "SELECT score_id FROM scores WHERE trace_id = {t:String}", {"t": trace_id}
    ).rows
    # Read back once the spans are gone.
    assert deletes.deleted_trace_ids(PROJECT, [trace_id, kept], client=tdb) == {trace_id}
    assert deletes.session_ids_of_traces(PROJECT, [trace_id], client=tdb) == [ORG]
    counts = deletes.span_counts(PROJECT, trace_ids=[trace_id, kept], client=tdb)
    assert counts == {trace_id: (1, 0), kept: (1, 1)}
    assert deletes.every_span_deleted([counts[trace_id]])
    assert not deletes.every_span_deleted(counts.values())
    assert not deletes.every_span_deleted([])


def test_a_delete_never_reaches_another_project(tdb):
    """PURGE TRACE takes no project, and two projects can share a trace id."""
    trace_id = new_trace()
    spans.write_spans(
        [
            span(trace_id),
            span(trace_id, project_id=OTHER_PROJECT, name="theirs"),
        ],
        client=tdb,
    )
    tdb.upsert_scores(
        [
            {
                "trace_id": trace_id,
                "span_id": "00000000000000a1",
                "name": "theirs",
                "value": 1,
                "project_id": OTHER_PROJECT,
            }
        ]
    )
    assert deletes.delete_traces(PROJECT, [trace_id], client=tdb) == 1
    assert read(tdb, trace_id, "project_id", "name") == [
        {"project_id": OTHER_PROJECT, "name": "theirs"}
    ]
    assert tdb.query(
        "SELECT name FROM scores WHERE trace_id = {t:String}", {"t": trace_id}
    ).rows == [("theirs",)]
    assert collector_sees_deleted(tdb, OTHER_PROJECT, trace_id) == set()


def test_a_trace_without_a_span_yet_is_still_recorded(tdb):
    trace_id = new_trace()
    assert deletes.delete_traces(PROJECT, [trace_id], client=tdb) == 0
    assert collector_sees_deleted(tdb, PROJECT, trace_id) == {trace_id}


def test_a_repeated_delete_is_harmless(tdb):
    trace_id = new_trace()
    spans.write_spans([span(trace_id)], client=tdb)
    assert deletes.delete_traces(PROJECT, [trace_id], client=tdb) == 1
    assert deletes.delete_traces(PROJECT, [trace_id], client=tdb) == 0
    assert collector_sees_deleted(tdb, PROJECT, trace_id) == {trace_id}


def test_the_record_is_written_before_anything_is_erased(tdb, monkeypatch):
    trace_id = new_trace()
    spans.write_spans([span(trace_id)], client=tdb)
    monkeypatch.setattr(deletes, "_held_elsewhere", _down)
    with pytest.raises(TrajectDbConnectionError):
        deletes.delete_traces(PROJECT, [trace_id], client=tdb)
    assert collector_sees_deleted(tdb, PROJECT, trace_id) == {trace_id}
    assert len(read(tdb, trace_id, "span_id")) == 1


def test_what_retention_removed_was_not_deleted_by_a_person(tdb):
    trace_id = new_trace()
    spans.write_spans([span(trace_id)], client=tdb)
    deletes.delete_traces(
        PROJECT, [trace_id], reason=deletes.REASON_RETENTION, client=tdb
    )
    assert collector_sees_deleted(tdb, PROJECT, trace_id) == {trace_id}
    assert deletes.deleted_trace_ids(PROJECT, [trace_id], client=tdb) == set()
    assert deletes.span_counts(PROJECT, trace_ids=[trace_id], client=tdb) == {}


def test_a_session_delete_takes_whole_traces_and_can_be_read_back(tdb, monkeypatch):
    session, merged = str(uuid.uuid4()), str(uuid.uuid4())
    in_session = sorted(new_trace() for _ in range(5))
    in_merged, outside = new_trace(), new_trace()
    spans.write_spans(
        [span(t, trace_session_id=session) for t in in_session]
        + [span(in_session[0], "00000000000000b2")]
        + [span(in_merged, trace_session_id=merged), span(outside)],
        client=tdb,
    )
    tdb.insert_rows(
        "trace_session_id_remap",
        [{"old_id": merged, "new_id": session, "project_id": PROJECT, "version": 1}],
    )
    monkeypatch.setattr(deletes, "_TRACE_CHUNK", 2)
    assert deletes.delete_sessions(PROJECT, [session], client=tdb) == 7
    assert deletes.live_span_counts(
        PROJECT, [*in_session, in_merged, outside], client=tdb
    ) == {outside: 1}
    assert deletes.span_counts(PROJECT, session_ids=[session], client=tdb) == {
        session: (5, 0)
    }
    # Paged, and without one that was stored again.
    spans.write_spans([span(in_session[2])], client=tdb)
    pages, after = [], ""
    while page := deletes.deleted_traces_of_sessions(
        PROJECT, [session], after=after, limit=2, client=tdb
    ):
        pages.append(page)
        after = page[-1]
    left = [t for t in in_session if t != in_session[2]]
    assert pages == [left[:2], left[2:]]


def test_spans_only_in_sessions_keeps_an_id_another_trace_also_has(tdb):
    session = str(uuid.uuid4())
    inside, outside = new_trace(), new_trace()
    own, sibling, shared = (uuid.uuid4().hex[:16] for _ in range(3))
    spans.write_spans(
        [
            span(inside, own, trace_session_id=session),
            # Without the session itself, but its trace goes as a whole.
            span(inside, sibling),
            span(inside, shared),
            span(outside, shared),
        ],
        client=tdb,
    )
    asked = [own, sibling, shared, "never-stored"]
    assert deletes.spans_only_in_sessions(PROJECT, asked, [session], client=tdb) == {
        own,
        sibling,
    }
    assert deletes.spans_only_in_sessions(PROJECT, asked, [], client=tdb) == set()


def test_cleared_traces_can_be_written_again_and_are_not_recorded(tdb):
    trace_id = new_trace()
    first = span(trace_id, "00000000000000d1")
    spans.write_spans([first, span(trace_id, "00000000000000d2")], client=tdb)
    spans.write_spans([span(trace_id, project_id=OTHER_PROJECT)], client=tdb)
    assert deletes.clear_traces(PROJECT, [trace_id], client=tdb) == 2
    assert collector_sees_deleted(tdb, PROJECT, trace_id) == set()
    spans.write_spans([first], client=tdb)
    assert read(tdb, trace_id, "project_id", "span_id") == [
        {"project_id": PROJECT, "span_id": "00000000000000d1"},
        {"project_id": OTHER_PROJECT, "span_id": "00000000000000a1"},
    ]


def test_expiry_takes_old_spans_of_one_project_only(tdb):
    project, other = str(uuid.uuid4()), str(uuid.uuid4())
    cutoff = START + timedelta(days=1)
    old, new = new_trace(), new_trace()
    late = {"start_time": cutoff, "end_time": None, "created_at": cutoff}
    spans.write_spans(
        [
            span(old, project_id=project),
            span(new, project_id=project, **late),
            span(old, project_id=other),
        ],
        client=tdb,
    )
    traces.insert_trace_rows(
        [
            adapter.trace_row(_trace(old, project_id=project), version_ns=1),
            adapter.trace_row(
                _trace(new, project_id=project, created_at=cutoff), version_ns=1
            ),
        ],
        client=tdb,
    )
    for expected in (1, 0):
        assert (
            deletes.expire_project(project, cutoff, timeout_seconds=30, client=tdb)
            == expected
        )
    assert deletes.live_span_counts(project, [old, new], client=tdb) == {new: 1}
    assert deletes.live_span_counts(other, [old], client=tdb) == {old: 1}
    rows = traces.live_trace_rows([project], [old, new], client=tdb)
    assert [row["trace_id"] for row in rows] == [new]
    assert collector_sees_deleted(tdb, project, old) == set()


def test_search_index_erasure_uses_tombstones_across_all_delete_paths(tdb, monkeypatch):
    """Every delete path hides ``span_search_index`` rows via ReplacingMergeTree
    tombstones (never ``DELETE FROM span_search_index``), handles both dashed
    and 32-digit trace ids, future-skewed versions, paged expiry, and allows a
    later re-insert with a newer ``_version``."""
    project = str(uuid.uuid4())
    other = str(uuid.uuid4())
    commands: list[str] = []

    class NoIndexDeleteClient:
        def __getattr__(self, name: str) -> Any:
            return getattr(tdb, name)

        def command(self, sql: str, *args: Any, **kwargs: Any) -> Any:
            commands.append(sql)
            assert "DELETE FROM SPAN_SEARCH_INDEX" not in sql.upper(), sql
            return tdb.command(sql, *args, **kwargs)

    checked = NoIndexDeleteClient()

    def indexed_ids(proj: str, trace_forms: list[str]) -> tuple[set[str], set[str]]:
        plain = {
            row["span_id"]
            for row in tdb.query(
                f"SELECT span_id FROM {adapter.SEARCH_INDEX_TABLE}"
                " WHERE project_id = {p:String} AND trace_id IN {t:Array(String)}",
                {"p": proj, "t": trace_forms},
            ).as_dicts()
        }
        final = {
            row["span_id"]
            for row in tdb.query(
                f"SELECT span_id FROM {adapter.SEARCH_INDEX_TABLE} FINAL"
                " WHERE project_id = {p:String} AND trace_id IN {t:Array(String)}",
                {"p": proj, "t": trace_forms},
            ).as_dicts()
        }
        return plain, final

    def ilike_hits(needle: str) -> list[str]:
        return [
            row["span_id"]
            for row in tdb.query(
                f"SELECT span_id FROM {adapter.SEARCH_INDEX_TABLE}"
                " WHERE input_text ILIKE {q:String}",
                {"q": f"%{needle}%"},
            ).as_dicts()
        ]

    # 1. delete_spans: dashed + 32-digit trace_id + future-skewed _version + re-insert
    trace_span = new_trace()
    undashed = trace_span.replace("-", "")
    secret_span = f"delspan_{uuid.uuid4().hex}"
    future_ver = time.time_ns() + 10**15
    spans.write_spans(
        [
            span(trace_span, "0000000000000101", project_id=project, input=f"{secret_span} dashed"),
            span(trace_span, "0000000000000103", project_id=project, input="keep sibling"),
            span(trace_span, "0000000000000101", project_id=other, input="keep other project"),
        ],
        client=tdb,
    )
    tdb.insert_rows(
        adapter.SEARCH_INDEX_TABLE,
        [
            {
                "project_id": project,
                "trace_id": undashed,
                "span_id": "0000000000000102",
                "start_ns": adapter.epoch_ns(START),
                "parent_span_id": "",
                "is_root": 1,
                "tags_text": "[]",
                "input_text": f"{secret_span} undashed",
                "output_text": "out",
                "_version": future_ver,
                "is_deleted": 0,
            }
        ],
    )
    deletes.delete_spans(
        [
            (project, trace_span, "0000000000000101"),
            (project, undashed, "0000000000000102"),
        ],
        client=checked,
    )
    assert indexed_ids(project, [trace_span, undashed]) == ({"0000000000000103"}, {"0000000000000103"})
    assert indexed_ids(other, [trace_span]) == ({"0000000000000101"}, {"0000000000000101"})
    assert ilike_hits(secret_span) == []

    # Re-insert deleted span with a strictly newer _version -> visible again
    reborn_span_needle = f"reborn_span_{uuid.uuid4().hex}"
    newer_ts = datetime.now(UTC) + timedelta(seconds=10)
    spans.write_spans(
        [
            span(
                trace_span,
                "0000000000000101",
                project_id=project,
                input=reborn_span_needle,
                updated_at=newer_ts,
            )
        ],
        client=tdb,
    )
    assert indexed_ids(project, [trace_span]) == (
        {"0000000000000101", "0000000000000103"},
        {"0000000000000101", "0000000000000103"},
    )
    assert ilike_hits(reborn_span_needle) == ["0000000000000101"]

    # 2. delete_traces: erases both dashed and 32-digit forms, preserves other project
    trace_del = new_trace()
    trace_del_undashed = trace_del.replace("-", "")
    secret_del = f"deltrace_{uuid.uuid4().hex}"
    spans.write_spans(
        [
            span(trace_del, "0000000000000201", project_id=project, input=f"{secret_del} a"),
            span(trace_del, "0000000000000201", project_id=other, input="keep other"),
        ],
        client=tdb,
    )
    tdb.insert_rows(
        adapter.SEARCH_INDEX_TABLE,
        [
            {
                "project_id": project,
                "trace_id": trace_del_undashed,
                "span_id": "0000000000000202",
                "start_ns": adapter.epoch_ns(START),
                "parent_span_id": "",
                "is_root": 1,
                "tags_text": "[]",
                "input_text": f"{secret_del} b",
                "output_text": "out",
                "_version": 1,
                "is_deleted": 0,
            }
        ],
    )
    deletes.delete_traces(project, [trace_del], client=checked)
    assert indexed_ids(project, [trace_del, trace_del_undashed]) == (set(), set())
    assert indexed_ids(other, [trace_del]) == ({"0000000000000201"}, {"0000000000000201"})
    assert ilike_hits(secret_del) == []

    # 3. clear_traces + re-insert with newer _version
    trace_clear = new_trace()
    secret_clear = f"cleartrace_{uuid.uuid4().hex}"
    spans.write_spans(
        [span(trace_clear, "0000000000000301", project_id=project, input=secret_clear)],
        client=tdb,
    )
    assert deletes.clear_traces(project, [trace_clear], client=checked) == 1
    assert indexed_ids(project, [trace_clear]) == (set(), set())
    assert ilike_hits(secret_clear) == []
    reborn_clear = f"reborn_clear_{uuid.uuid4().hex}"
    spans.write_spans(
        [
            span(
                trace_clear,
                "0000000000000301",
                project_id=project,
                input=reborn_clear,
                updated_at=datetime.now(UTC) + timedelta(seconds=10),
            )
        ],
        client=tdb,
    )
    assert indexed_ids(project, [trace_clear]) == ({"0000000000000301"}, {"0000000000000301"})
    assert ilike_hits(reborn_clear) == ["0000000000000301"]

    # 4. expire_project: multi-page keyset tombstoning over span_search_index
    exp_project = str(uuid.uuid4())
    cutoff = START + timedelta(days=1)
    secret_exp = f"expire_{uuid.uuid4().hex}"
    old_traces = [new_trace() for _ in range(5)]
    new_trace_id = new_trace()
    spans.write_spans(
        [
            span(tid, f"000000000000040{i}", project_id=exp_project, input=f"{secret_exp} {i}")
            for i, tid in enumerate(old_traces)
        ]
        + [
            span(
                new_trace_id,
                "0000000000000499",
                project_id=exp_project,
                input="keep fresh",
                start_time=cutoff,
                end_time=None,
                created_at=cutoff,
            )
        ],
        client=tdb,
    )
    monkeypatch.setattr(deletes, "_KEYS_PAGE", 2)
    assert deletes.expire_project(exp_project, cutoff, timeout_seconds=30, client=checked) == 5
    assert deletes.expire_project(exp_project, cutoff, timeout_seconds=30, client=checked) == 0
    assert indexed_ids(exp_project, [*old_traces, new_trace_id]) == (
        {"0000000000000499"},
        {"0000000000000499"},
    )
    assert ilike_hits(secret_exp) == []
    tdb.command(f"OPTIMIZE TABLE {adapter.SEARCH_INDEX_TABLE} FINAL")
    assert ilike_hits(secret_exp) == []
    assert commands, "expected underlying spans deletes to run through the wrapper"


# -- the shipped schema ----------------------------------------------------------------


def _written_columns(table: str) -> set[str]:
    user = dimensions.CuratedEndUser(uuid.uuid4(), uuid.uuid4(), ORG, "u")
    session = dimensions.CuratedSession(uuid.uuid4(), uuid.uuid4(), "s")
    return {
        "spans": lambda: set(adapter.span_row(span(new_trace()), ingested_at_ns=1)),
        "curated_end_users": lambda: set(dimensions.end_user_row(user, version_ns=1)),
        "curated_trace_sessions": lambda: set(
            dimensions.session_row(session, version_ns=1)
        ),
        "curated_traces": lambda: set(traces.TRACE_COLUMNS),
        "saved_tags": lambda: set(
            tags.saved_tags_row(
                project_id=PROJECT,
                entity_type=tags.ENTITY_SPAN,
                entity_id="s",
                tags=[],
                organization_id=ORG,
                version_ns=1,
            )
        ),
        "deleted_traces": lambda: {
            "project_id",
            "trace_id",
            "deleted_at",
            "reason",
            "source",
        },
    }[table]()


@pytest.mark.parametrize(
    "table",
    [
        "spans",
        "saved_tags",
        "deleted_traces",
        "curated_end_users",
        "curated_trace_sessions",
        "curated_traces",
    ],
)
def test_the_shipped_schema_has_every_column_written(tdb, table):
    # The server puts these three into ``attributes``; it does not list them.
    spread = {"attrs_string", "attrs_number", "attrs_bool"} if table == "spans" else set()
    assert _written_columns(table) - SHIPPED_COLUMNS[table] == spread


# -- traces, dimensions, tags --------------------------------------------------------


def _trace(trace_id: str, **fields) -> SimpleNamespace:
    return SimpleNamespace(
        **{
            "id": uuid.UUID(trace_id),
            "project_id": uuid.UUID(PROJECT),
            "project_version_id": None,
            "name": "checkout",
            "session_id": uuid.UUID(ORG),
            "external_id": "ext-1",
            "tags": [{"name": "red", "color": "#EF4444"}, "blue"],
            "metadata": {"k": "v"},
            "input": {"q": 1},
            "output": "text",
            "error": None,
            "error_analysis_status": None,
            "created_at": START,
            "updated_at": START,
            "deleted": False,
            **fields,
        }
    )


def test_a_traces_own_fields_are_stored_edited_and_retired(tdb):
    trace_id = new_trace()
    row = adapter.trace_row(_trace(trace_id), version_ns=100)
    assert set(row) == set(traces.TRACE_COLUMNS)
    traces.insert_trace_rows([row], client=tdb)
    traces.insert_trace_rows([{**row, "name": "older", "version": 99}], client=tdb)
    (stored,) = traces.live_trace_rows([PROJECT, OTHER_PROJECT], [trace_id], client=tdb)
    assert stored["name"] == "checkout"
    assert json.loads(stored["tags"]) == ["red", "blue"]
    assert stored["trace_session_id"] == ORG
    assert stored["external_id"] == "ext-1"

    traces.insert_trace_rows([traces.with_tags(stored, ["green"])], client=tdb)
    (edited,) = traces.live_trace_rows([PROJECT], [trace_id], client=tdb)
    assert json.loads(edited["tags"]) == ["green"]
    assert edited["name"] == "checkout" and edited["input"] == stored["input"]
    assert edited["version"] > stored["version"]

    # A row written after the deletion is of a trace that was stored again.
    deletes.retire_trace_rows(
        PROJECT, [trace_id], written_before=START, client=tdb
    )
    assert traces.live_trace_rows([PROJECT], [trace_id], client=tdb)
    deletes.retire_trace_rows(PROJECT, [trace_id], client=tdb)
    assert traces.live_trace_rows([PROJECT], [trace_id], client=tdb) == []


def _dimension(tdb, table: str, key: str, value: Any) -> dict[str, Any]:
    (row,) = tdb.query(
        f"SELECT * FROM {table} FINAL WHERE {key} = {{v:String}}", {"v": str(value)}
    ).as_dicts()
    return row


def test_end_users_and_sessions_keep_their_names(tdb):
    user = dimensions.CuratedEndUser(
        project_id=uuid.UUID(PROJECT),
        end_user_id=uuid.uuid4(),
        organization_id=uuid.UUID(ORG),
        user_id="ada@example.com",
        user_id_type="email",
        user_id_hash="h1",
        metadata={"plan": "pro"},
    )
    session = dimensions.CuratedSession(
        project_id=uuid.UUID(PROJECT),
        trace_session_id=uuid.uuid4(),
        external_session_id="chat-1",
    )
    assert dimensions.write_dimensions([user, None], [session], client=tdb) == 2
    row = _dimension(tdb, "curated_end_users", "end_user_id", user.end_user_id)
    assert (row["user_id"], row["user_id_type"]) == ("ada@example.com", "email")
    assert (row["user_id_hash"], row["org_id"]) == ("h1", ORG)
    assert json.loads(row["metadata"]) == {"plan": "pro"}
    assert isinstance(row["version"], int) and row["version"] > 0
    stored = _dimension(
        tdb, "curated_trace_sessions", "trace_session_id", session.trace_session_id
    )
    assert stored["external_session_id"] == "chat-1"

    # A later span that names the user only must not blank the rest.
    bare = dimensions.CuratedEndUser(
        project_id=user.project_id,
        end_user_id=user.end_user_id,
        organization_id=user.organization_id,
        user_id=user.user_id,
        user_id_type=user.user_id_type,
    )
    dimensions.write_dimensions([bare], client=tdb)
    row = _dimension(tdb, "curated_end_users", "end_user_id", user.end_user_id)
    assert row["user_id_hash"] == "h1"


def test_end_user_partial_hash_and_metadata_updates_merge_stored_fields(tdb):
    user_id = uuid.uuid4()
    base = dimensions.CuratedEndUser(
        project_id=uuid.UUID(PROJECT),
        end_user_id=user_id,
        organization_id=uuid.UUID(ORG),
        user_id="merge@example.com",
        user_id_type="email",
        user_id_hash="h1",
        metadata={"a": 1},
    )
    dimensions.write_dimensions([base], client=tdb)

    hash_only = dimensions.CuratedEndUser(
        project_id=base.project_id,
        end_user_id=user_id,
        organization_id=base.organization_id,
        user_id=base.user_id,
        user_id_type=base.user_id_type,
        user_id_hash="h2",
        metadata={},
    )
    dimensions.write_dimensions([hash_only], client=tdb)
    row = _dimension(tdb, "curated_end_users", "end_user_id", user_id)
    assert row["user_id_hash"] == "h2"
    assert json.loads(row["metadata"]) == {"a": 1}

    metadata_only = dimensions.CuratedEndUser(
        project_id=base.project_id,
        end_user_id=user_id,
        organization_id=base.organization_id,
        user_id=base.user_id,
        user_id_type=base.user_id_type,
        user_id_hash="",
        metadata={"b": 2},
    )
    dimensions.write_dimensions([metadata_only], client=tdb)
    row = _dimension(tdb, "curated_end_users", "end_user_id", user_id)
    assert row["user_id_hash"] == "h2"
    assert json.loads(row["metadata"]) == {"b": 2}


def test_dimension_lookup_error_is_propagated_without_partial_insert():
    class FailingLookup:
        def __init__(self):
            self.inserted = False

        def query(self, *_args, **_kwargs):
            raise TrajectDbError("lookup unavailable")

        def insert_rows(self, *_args, **_kwargs):
            self.inserted = True
            return 1

    client = FailingLookup()
    user = dimensions.CuratedEndUser(
        project_id=uuid.UUID(PROJECT),
        end_user_id=uuid.uuid4(),
        organization_id=uuid.UUID(ORG),
        user_id="lookup@example.com",
    )
    with pytest.raises(TrajectDbError):
        dimensions.write_dimensions([user], client=client)
    assert not client.inserted


def test_end_users_and_sessions_preserve_earliest_first_seen(tdb):
    dec_1 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    dec_3 = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
    dec_5 = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)
    uid = uuid.uuid4()
    sid = uuid.uuid4()

    # Initial upload at Dec 3 with hash & metadata.
    first_user = dimensions.CuratedEndUser(
        project_id=uuid.UUID(PROJECT),
        end_user_id=uid,
        organization_id=uuid.UUID(ORG),
        user_id="bob@example.com",
        user_id_type="email",
        user_id_hash="h-init",
        metadata={"tier": "gold"},
        first_seen=dec_3,
    )
    first_session = dimensions.CuratedSession(
        project_id=uuid.UUID(PROJECT),
        trace_session_id=sid,
        external_session_id="sess-b5",
        first_seen=dec_3,
    )
    assert dimensions.write_dimensions([first_user], [first_session], client=tdb) == 2

    # Later upload at Dec 5 must NOT overwrite first_seen forward.
    later_user = dimensions.CuratedEndUser(
        project_id=uuid.UUID(PROJECT),
        end_user_id=uid,
        organization_id=uuid.UUID(ORG),
        user_id="bob@example.com",
        user_id_type="email",
        user_id_hash="h-init",
        metadata={"tier": "platinum"},
        first_seen=dec_5,
    )
    later_session = dimensions.CuratedSession(
        project_id=uuid.UUID(PROJECT),
        trace_session_id=sid,
        external_session_id="sess-b5",
        first_seen=dec_5,
    )
    dimensions.write_dimensions([later_user], [later_session], client=tdb)
    u_row = _dimension(tdb, "curated_end_users", "end_user_id", uid)
    s_row = _dimension(tdb, "curated_trace_sessions", "trace_session_id", sid)
    assert str(u_row["first_seen"]).startswith("2026-12-03")
    assert str(s_row["first_seen"]).startswith("2026-12-03")
    assert json.loads(u_row["metadata"]) == {"tier": "platinum"}

    # Out-of-order earlier bare span at Dec 1 moves first_seen back without
    # wiping the stored hash or metadata.
    earlier_bare_user = dimensions.CuratedEndUser(
        project_id=uuid.UUID(PROJECT),
        end_user_id=uid,
        organization_id=uuid.UUID(ORG),
        user_id="bob@example.com",
        user_id_type="email",
        first_seen=dec_1,
    )
    earlier_session = dimensions.CuratedSession(
        project_id=uuid.UUID(PROJECT),
        trace_session_id=sid,
        external_session_id="sess-b5",
        first_seen=dec_1,
    )
    dimensions.write_dimensions([earlier_bare_user], [earlier_session], client=tdb)
    u_row = _dimension(tdb, "curated_end_users", "end_user_id", uid)
    s_row = _dimension(tdb, "curated_trace_sessions", "trace_session_id", sid)
    assert str(u_row["first_seen"]).startswith("2026-12-01")
    assert str(s_row["first_seen"]).startswith("2026-12-01")
    assert u_row["user_id_hash"] == "h-init"
    assert json.loads(u_row["metadata"]) == {"tier": "platinum"}


def test_saved_tags_the_later_edit_wins_whatever_order_they_arrive(tdb):
    trace_id = new_trace()
    edit = {
        "project_id": PROJECT,
        "entity_type": tags.ENTITY_TRACE,
        "entity_id": trace_id,
        "organization_id": ORG,
        "client": tdb,
    }

    def saved() -> dict[str, Any]:
        return tags.read_saved_tags(
            project_id=PROJECT,
            entity_type=tags.ENTITY_TRACE,
            entity_ids=[trace_id],
            client=tdb,
        )

    assert saved() == {}
    items = tags.normalize_tag_items(["it's \\ here", {"name": "x", "color": "#abc"}])
    tags.write_saved_tags(tags=items, version_ns=100, **edit)
    assert saved() == {trace_id: items}
    tags.write_saved_tags(tags=[], version_ns=300, **edit)
    tags.write_saved_tags(tags=["late"], version_ns=200, **edit)
    assert saved() == {trace_id: []}, "a cleared list is a value, not a missing row"


def test_saved_tags_find_the_project_that_holds_the_entity(tdb):
    trace_id, span_id = new_trace(), uuid.uuid4().hex[:16]
    spans.write_spans([span(trace_id, span_id)], client=tdb)
    scope = [OTHER_PROJECT, PROJECT]
    assert tags.span_project_in_scope(span_id, scope, client=tdb) == PROJECT
    assert tags.trace_project_in_scope(trace_id, scope, client=tdb) == PROJECT
    assert tags.trace_project_in_scope(trace_id, [OTHER_PROJECT], client=tdb) is None
    assert tags.trace_project_in_scope(trace_id, [], client=tdb) is None


def test_a_failed_tag_write_raises():
    closed = TrajectDbClient("http://127.0.0.1:9", timeout_seconds=1)
    with pytest.raises(tags.SavedTagsError):
        tags.write_saved_tags(
            project_id=PROJECT,
            entity_type=tags.ENTITY_SPAN,
            entity_id="s",
            tags=["a"],
            organization_id=ORG,
            version_ns=1,
            client=closed,
        )
