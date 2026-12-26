"""Live ClickHouse 25.3 proof that validator Layer B compares the logical
content of a deduplicated (items_v1) row.

A private database gets the full v2 schema and three spans that differ only
in how their input is stored: ``inline`` (the dev row), ``compact`` (items_v1:
a preview, the pointers, the promoted-input sentinel, and its items in
``trajectory_items``) and ``gone`` (items_v1 whose items were never written,
an old span: lost content, not lag). The PG side is the inline row's own
readback, so every column but the content is equal by construction.
"""

from __future__ import annotations

import json
import os
import sys
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.services.clickhouse.v2 import trajectory_hydration
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryReadState,
    payload_checksum,
    pinned_read_state,
)

_saved_path = list(sys.path)
from tracer.services.clickhouse.v2 import validate  # noqa: E402

sys.path[:] = _saved_path

pytestmark = pytest.mark.integration

READY = TrajectoryReadState.READY
KILLED = TrajectoryReadState.KILLED
NOT_READY = TrajectoryReadState.NOT_READY

CONTRACT_DIR = Path(__file__).parent / "fixtures" / "trajectory_contract"
with (CONTRACT_DIR / "spans.jsonl").open(encoding="utf-8") as _fh:
    _BASE = json.loads(_fh.readline())

PROJECT = "7a1d0000-0000-4000-8000-0000000000b1"
SCOPE = "7a1d0000-0000-4000-8000-0000000005c0"
OLD = "2026-01-01 00:00:00.000000"
PREVIEW = "[preview]"
ITEMS_TEXT = [
    '{"role":"system","content":"Be careful."}',
    '{"role":"user","content":"the full question only the store holds"}',
]
FULL = '{"messages":[' + ",".join(ITEMS_TEXT) + "]}"
IDS = {name: f"7a1d{name}".ljust(16, "0") for name in ("inline", "compact", "gone")}


def _insert(http, table, rows):
    http.raw_insert(
        table,
        insert_block="".join(json.dumps(r) + "\n" for r in rows).encode("utf-8"),
        fmt="JSONEachRow",
    )


def _rows():
    gaps, hashes, pos = [], [], 0
    for text in ITEMS_TEXT:
        start = FULL.index(text, pos)
        gaps.append(FULL[pos:start])
        hashes.append(payload_checksum(text))
        pos = start + len(text)
    gaps.append(FULL[pos:])
    envelope = json.dumps(
        {
            "v": 2,
            "in": {
                "g": gaps,
                "r": "m" * len(hashes),
                "il": len(FULL),
                "x": payload_checksum(FULL),
            },
        }
    )
    inline = {
        **{k: v for k, v in _BASE.items() if k not in ("input", "output")},
        "project_id": PROJECT,
        "trace_id": "7a1d0000-0000-4000-8000-00000000a11e",
        "parent_span_id": "",
        "trace_session_id": None,
        "created_at": OLD,
        "input": FULL,
        "output": "the answer",
        "attributes_extra": json.dumps({"input.value": FULL, "k": "v"}),
        "payload_encoding": "inline",
        "payload_envelope": "",
        "input_item_hashes": [],
        "output_item_hashes": [],
        "tool_def_hashes": [],
        "item_scope_id": "",
    }
    compact = {
        **inline,
        "input": PREVIEW,
        "attributes_extra": json.dumps(
            {"k": "v", "__fi_promoted_input_key": "input.value"}
        ),
        "payload_encoding": "items_v1",
        "payload_envelope": envelope,
        "input_item_hashes": hashes,
        "item_scope_id": SCOPE,
    }
    spans = [
        {**inline, "id": IDS["inline"]},
        {**compact, "id": IDS["compact"]},
        {**compact, "id": IDS["gone"], "item_scope_id": SCOPE + "-gone"},
    ]
    items = [
        {
            "project_id": PROJECT,
            "scope_id": SCOPE,
            "item_hash": payload_checksum(text),
            "item_type": "message",
            "role": "",
            "content": text,
            "persisted_at": OLD,
        }
        for text in ITEMS_TEXT
    ]
    return spans, items


@pytest.fixture(scope="module")
def ch():
    stack = ExitStack()
    try:
        database = stack.enter_context(_ch_test_owned_database("test_validate_b_"))
        _ch_test_apply_v2_schema(database)
        http = _open_ch_test_http_client(database=database)
        stack.callback(http.close)
    except pytest.skip.Exception as exc:
        stack.close()
        if os.environ.get("GITHUB_ACTIONS") == "true":
            pytest.fail(f"the validator tests must run in CI: {exc}", pytrace=False)
        raise
    with stack:
        spans, items = _rows()
        _insert(http, "trajectory_items", items)
        _insert(http, "spans", spans)
        yield SimpleNamespace(http=http)


class _RecordingCH:
    """The real clickhouse-connect client, with every statement recorded."""

    def __init__(self, http):
        self.http = http
        self.statements: list[str] = []

    def query(self, sql, parameters=None, settings=None):
        self.statements.append(sql)
        return self.http.query(sql, parameters=parameters, settings=settings)


class _PG:
    @contextmanager
    def cursor(self):
        cursor = SimpleNamespace(params=None)
        cursor.execute = lambda sql, params: setattr(cursor, "params", params)
        cursor.fetchall = lambda: [{"id": i} for i in cursor.params["ids"]]
        yield cursor


@pytest.fixture(autouse=True)
def _fresh_state_cache():
    trajectory_hydration.reset_read_state_cache()
    yield
    trajectory_hydration.reset_read_state_cache()


@pytest.fixture
def run(ch, monkeypatch):
    """Layer B over ``names``; PG truth is the inline row's own readback
    under each span's id (the content PG holds for every one of them)."""
    result = ch.http.query(
        f"SELECT {validate._CH_SELECT_COLUMNS_SQL} FROM spans FINAL WHERE id = %(id)s",
        parameters={"id": IDS["inline"]},
    )
    (truth_tuple,) = result.result_rows
    truth = dict(zip(validate.CH_INSERT_COLUMNS, truth_tuple, strict=True))
    monkeypatch.setattr(validate, "adapt", lambda pg_row: {**truth, "id": pg_row["id"]})
    monkeypatch.setattr(
        validate,
        "row_to_tuple",
        lambda row: tuple(row[c] for c in validate.CH_INSERT_COLUMNS),
    )

    def layer_b(names):
        ids = [IDS[name] for name in names]
        monkeypatch.setattr(validate, "_sample_pg_ids", lambda pg, **kwargs: ids)
        client = _RecordingCH(ch.http)
        report = validate.layer_b_deep_equal(
            _PG(),
            client,
            sample_size=len(ids),
            projects=None,
            since=None,
            until=None,
            max_diff_fields_per_row=100,
        )
        return report, client

    return layer_b


def test_items_v1_row_matches_pg_by_its_rebuilt_content(run):
    with pinned_read_state(READY):
        report, client = run(["inline", "compact"])
    assert report["status"] == "pass", report
    assert (report["matched"], report["compacted_compared"]) == (2, 1)
    assert any("FROM trajectory_items" in sql for sql in client.statements)


def test_items_v1_with_the_probed_read_state(run, settings):
    settings.FI_TRAJECTORY_STORE_READ_ENABLED = None
    report, _client = run(["compact"])
    assert report["trajectory_read_state"] == "ready"
    assert report["status"] == "pass", report


def test_preview_is_never_compared_as_content(run):
    """Read as the dev statement would, the items_v1 row's preview and
    sentinel show up as content diffs; the hydrated read has none."""
    with pinned_read_state(NOT_READY):
        raw, _client = run(["compact"])
    fields = {d["field"] for d in raw["diff_examples"][0]["diffs"]}
    assert {"input", "attributes_extra"} <= fields
    with pinned_read_state(READY):
        logical, _client = run(["compact"])
    assert logical["diff_rows"] == 0 and logical["status"] == "pass"


def test_lost_content_fails_as_content_unavailable(run):
    with pinned_read_state(READY):
        report, _client = run(["inline", "gone"])
    assert report["status"] == "fail"
    assert report["content_unavailable_examples"] == [
        {"span_id": IDS["gone"], "sides": ["input"], "reason": "content_unavailable"}
    ]
    assert (report["matched"], report["diff_rows"]) == (1, 0)


def test_kill_switch_fails_compacted_rows_without_reading_items(run):
    with pinned_read_state(KILLED):
        report, client = run(["inline", "compact"])
    assert report["status"] == "fail"
    assert report["content_unavailable"] == 1 and report["matched"] == 1
    assert not any("FROM trajectory_items" in sql for sql in client.statements)


def test_inline_row_reads_the_dev_statement_unchanged(run):
    with pinned_read_state(NOT_READY):
        dev, dev_client = run(["inline"])
    with pinned_read_state(READY):
        ready, _client = run(["inline"])
    assert dev["status"] == ready["status"] == "pass"
    (span_sql,) = dev_client.statements
    assert "payload_encoding" not in span_sql
