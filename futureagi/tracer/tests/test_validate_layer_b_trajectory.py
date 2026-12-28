"""Layer B of the CH25 migration validator on deduplicated (items_v1) rows.

An items_v1 span stores a short preview in ``input``/``output`` and the
promoted-content sentinels in ``attributes_extra``; the content lives in
``trajectory_items``. Layer B must compare the rebuilt (logical) content with
the PG row, never the preview, and must fail a row whose content cannot be
rebuilt as ``content_unavailable`` rather than diff or pass it. Inline rows
compare exactly as before. PG, the adapter and ClickHouse are fakes here; the
live proof is test_validate_layer_b_trajectory_ch25.py.
"""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from tracer.services.clickhouse.v2 import trajectory_hydration
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryReadState,
    payload_checksum,
    pinned_read_state,
)

# validate.py is a standalone script that puts its own directory on sys.path
# to import ``adapter``; keep that out of the rest of the session.
_saved_path = list(sys.path)
from tracer.services.clickhouse.v2 import validate  # noqa: E402

sys.path[:] = _saved_path

pytestmark = pytest.mark.unit

READY = TrajectoryReadState.READY
KILLED = TrajectoryReadState.KILLED
NOT_READY = TrajectoryReadState.NOT_READY

PROJECT = "7a1d0000-0000-4000-8000-000000000001"
SCOPE = "7a1d0000-0000-4000-8000-0000000005c0"
OLD = datetime(2026, 1, 1, tzinfo=UTC)
PREVIEW = "[preview]"
FULL = '{"messages":[{"role":"user","content":"the full question"}]}'
ITEM = '{"role":"user","content":"the full question"}'


def _base(span_id, **changes):
    row = dict.fromkeys(validate.CH_INSERT_COLUMNS, "")
    row.update(
        project_id=PROJECT,
        id=span_id,
        trace_id="trace",
        start_time=OLD,
        created_at=OLD,
        input=FULL,
        output="the answer",
        attributes_extra=json.dumps({"input.value": FULL, "k": "v"}),
        resource_attrs="{}",
        metadata="{}",
        is_deleted=0,
    )
    row.update(changes)
    return row


def _compacted(span_id, *, created_at=OLD, scope=SCOPE):
    start = FULL.index(ITEM)
    side = {
        "g": [FULL[:start], FULL[start + len(ITEM) :]],
        "r": "m",
        "il": len(FULL),
        "x": payload_checksum(FULL),
    }
    return _base(
        span_id,
        input=PREVIEW,
        attributes_extra=json.dumps(
            {"k": "v", "__fi_promoted_input_key": "input.value"}
        ),
        created_at=created_at,
        payload_encoding="items_v1",
        payload_envelope=json.dumps({"v": 2, "in": side}),
        input_item_hashes=[payload_checksum(ITEM)],
        output_item_hashes=[],
        tool_def_hashes=[],
        item_scope_id=scope,
    )


ITEMS = [{"scope_id": SCOPE, "item_hash": payload_checksum(ITEM), "content": ITEM}]


class FakeCH:
    """A clickhouse-connect style client over in-memory span and item rows."""

    def __init__(self, rows, items=(), *, items_error=None, probe_error=None):
        self.rows = {row["id"]: row for row in rows}
        self.items = list(items)
        self.items_error = items_error
        self.probe_error = probe_error
        self.statements: list[str] = []

    def query(self, sql, parameters=None, settings=None):
        self.statements.append(sql)
        if "system." in sql or "hasColumnInTable" in sql:
            raise self.probe_error or AssertionError("unexpected probe")
        if "FROM trajectory_items" in sql:
            if self.items_error is not None:
                raise self.items_error
            wanted = set(parameters["traj_pairs"])
            names = ("scope_id", "item_hash", "content")
            return SimpleNamespace(
                column_names=names,
                result_rows=[
                    tuple(item[n] for n in names)
                    for item in self.items
                    if (item["scope_id"], item["item_hash"]) in wanted
                ],
            )
        assert "FROM spans FINAL" in sql
        columns = list(validate.CH_INSERT_COLUMNS)
        if "payload_envelope" in sql:
            columns += list(trajectory_hydration.TRAJECTORY_SPAN_COLUMNS)
        out = []
        for span_id in parameters["ids"]:
            row = self.rows.get(span_id)
            if row is not None:
                inline = {
                    "payload_encoding": "inline",
                    "payload_envelope": "",
                    "input_item_hashes": [],
                    "output_item_hashes": [],
                    "tool_def_hashes": [],
                    "item_scope_id": "",
                }
                out.append(tuple({**inline, **row}[c] for c in columns))
        return SimpleNamespace(column_names=columns, result_rows=out)


class FakePG:
    @contextmanager
    def cursor(self):
        cursor = SimpleNamespace(params=None)
        cursor.execute = lambda sql, params: setattr(cursor, "params", params)
        cursor.fetchall = lambda: [{"id": span_id} for span_id in cursor.params["ids"]]
        yield cursor


@pytest.fixture
def expected(monkeypatch):
    """PG truth: every span's full content, through a pass-through adapter."""
    truth: dict[str, dict] = {}
    monkeypatch.setattr(validate, "adapt", lambda pg_row: truth[pg_row["id"]])
    monkeypatch.setattr(
        validate,
        "row_to_tuple",
        lambda row: tuple(row[c] for c in validate.CH_INSERT_COLUMNS),
    )
    return truth


def _run(ch, expected, ids, monkeypatch):
    for span_id in ids:
        expected.setdefault(span_id, _base(span_id))
    monkeypatch.setattr(validate, "_sample_pg_ids", lambda pg, **kwargs: list(ids))
    return validate.layer_b_deep_equal(
        FakePG(),
        ch,
        sample_size=len(ids),
        projects=None,
        since=None,
        until=None,
        max_diff_fields_per_row=100,
    )


def test_items_v1_row_compares_its_rebuilt_content(expected, monkeypatch):
    ch = FakeCH([_compacted("c1"), _base("i1")], ITEMS)
    with pinned_read_state(READY):
        report = _run(ch, expected, ["c1", "i1"], monkeypatch)
    assert report["status"] == "pass", report
    assert (report["matched"], report["compacted_compared"]) == (2, 1)
    assert report["content_unavailable"] == 0
    assert any("FROM trajectory_items" in sql for sql in ch.statements)


def test_items_v1_rebuilt_content_that_differs_is_a_diff_not_a_preview(
    expected, monkeypatch
):
    expected["c1"] = _base("c1", input=FULL.replace("full", "other"))
    ch = FakeCH([_compacted("c1")], ITEMS)
    with pinned_read_state(READY):
        report = _run(ch, expected, ["c1"], monkeypatch)
    assert report["status"] == "fail"
    (row,) = report["diff_examples"]
    (diff,) = [d for d in row["diffs"] if d["field"] == "input"]
    assert "full question" in diff["actual"] and PREVIEW not in diff["actual"]


def test_items_v1_lost_item_fails_as_content_unavailable(expected, monkeypatch):
    ch = FakeCH([_compacted("c1"), _base("i1")], items=[])
    with pinned_read_state(READY):
        report = _run(ch, expected, ["c1", "i1"], monkeypatch)
    assert report["status"] == "fail"
    assert report["content_unavailable_examples"] == [
        {"span_id": "c1", "sides": ["input"], "reason": "content_unavailable"}
    ]
    # The preview is never compared, so it is neither a diff nor a match.
    assert (report["diff_rows"], report["matched"]) == (0, 1)


def test_items_v1_under_the_kill_switch_fails_without_reading_items(
    expected, monkeypatch
):
    ch = FakeCH([_compacted("c1")], ITEMS)
    with pinned_read_state(KILLED):
        report = _run(ch, expected, ["c1"], monkeypatch)
    assert report["status"] == "fail"
    assert report["content_unavailable"] == 1
    assert not any("FROM trajectory_items" in sql for sql in ch.statements)


def test_items_query_failure_fails_every_compacted_row(expected, monkeypatch):
    ch = FakeCH(
        [_compacted("c1"), _base("i1")], ITEMS, items_error=RuntimeError("down")
    )
    with pinned_read_state(READY):
        report = _run(ch, expected, ["c1", "i1"], monkeypatch)
    assert report["status"] == "fail"
    assert report["content_unavailable_examples"] == [
        {"span_id": "c1", "sides": ["input", "output"], "reason": "items_query_failed"}
    ]
    assert report["matched"] == 1


def test_inline_rows_compare_exactly_as_before(expected, monkeypatch):
    reports = {}
    for state in (NOT_READY, READY):
        ch = FakeCH([_base("i1"), _base("i2", output="changed")])
        with pinned_read_state(state):
            reports[state] = _run(ch, expected, ["i1", "i2"], monkeypatch)
        if state is NOT_READY:
            (span_sql,) = ch.statements
            assert "payload_encoding" not in span_sql
    for report in reports.values():
        assert report["status"] == "fail"
        assert report["matched"] == 1
        assert [d["field"] for d in report["diff_examples"][0]["diffs"]] == ["output"]
    keep = ("status", "matched", "diff_rows", "diff_examples", "missing_in_ch")
    assert {k: reports[READY][k] for k in keep} == {
        k: reports[NOT_READY][k] for k in keep
    }


def test_unknown_read_state_fails_layer_b(expected, monkeypatch, settings):
    settings.FI_TRAJECTORY_STORE_READ_ENABLED = None
    trajectory_hydration.reset_read_state_cache()
    try:
        ch = FakeCH([_compacted("c1")], ITEMS, probe_error=RuntimeError("down"))
        report = _run(ch, expected, ["c1"], monkeypatch)
    finally:
        trajectory_hydration.reset_read_state_cache()
    assert report["status"] == "fail"
    assert (
        report["reason"] == "trajectory_read_state_unavailable:read_state_probe_failed"
    )
    assert not any("FROM spans" in sql for sql in ch.statements)


# ── Layer A ─────────────────────────────────────────────────────────────────


def test_layer_a_lists_buckets_with_missing_spans_before_extra_ones():
    """ch25_doctor --fix heals only the short buckets it finds in diff_examples,
    so 60 earlier days with extra spans must not push the short day out."""
    from tracer.management.commands.ch25_doctor import Command as Doctor

    days = [OLD + timedelta(days=n) for n in range(61)]
    extra_days, short_day = days[:-1], days[-1]

    class CountPG:
        @contextmanager
        def cursor(self):
            yield SimpleNamespace(
                execute=lambda sql, params: None,
                fetchall=lambda: [
                    {"project_id": PROJECT, "day": day, "n": 2} for day in days
                ],
            )

    class CountCH:
        def query(self, sql, parameters=None):
            rows = [(PROJECT, day, 3) for day in extra_days]
            return SimpleNamespace(result_rows=[*rows, (PROJECT, short_day, 1)])

    report = validate.layer_a_counts(
        CountPG(), CountCH(), projects=None, since=None, until=None
    )

    assert (report["status"], report["buckets_diff"]) == ("fail", 61)
    first, *others = report["diff_examples"]
    assert (first["day"], first["delta"]) == (short_day.isoformat(), -1)
    # The list keeps its cap, and the rest keeps its day order.
    assert [d["day"] for d in others] == [day.isoformat() for day in days[:49]]
    assert Doctor()._short_buckets({"layers": {"counts": report}}) == [first]
