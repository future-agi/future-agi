"""Live ClickHouse 25.3 proof of the logical-content SQL (RD-6, RD-7, RD-11).

A private database gets the full v2 schema and the Go contract fixtures,
copied into three projects:

- COMPACT: every items_v1 row keeps its pointers and items, but its stored
  ``input`` / ``output`` of each extracted side is replaced by a short
  preview that contains none of the content. Only SQL that rebuilds the
  logical text can match it.
- INLINE: the same span ids as plain dev rows: ``payload_encoding`` inline,
  no pointers, and the original payloads in ``input`` / ``output``.
- The fixture project itself (stored payloads, used by the relation tests).

Every content filter compiled for COMPACT must select exactly the span ids
the same filter selects in INLINE.

The scope gate is pinned to "compacted" (the builders' probe would ask the
default endpoint, not this private database), so INLINE runs the logical
predicate too; ``test_compacted_scope_probe_reads_trajectory_items`` drives
the probe itself against this database.
"""

from __future__ import annotations

import json
import os
import uuid
from contextlib import ExitStack
from pathlib import Path

import pytest

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_native_client,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.services.clickhouse.v2 import trajectory_hydration, trajectory_sql
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryReadState,
    payload_checksum,
    pinned_read_state,
)

pytestmark = pytest.mark.integration

CONTRACT_DIR = Path(__file__).parent / "fixtures" / "trajectory_contract"
OLD = "2026-11-01 00:00:00.000000"
PREVIEW = "[preview]"


def _jsonl(name: str) -> list[dict]:
    with (CONTRACT_DIR / name).open(encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


PAYLOADS = _jsonl("payloads.jsonl")
SPANS = {row["id"]: row for row in _jsonl("spans.jsonl")}
ITEMS = _jsonl("items.jsonl")
PROJECT_ID = PAYLOADS[0]["project_id"]
COMPACT = "7a000000-0000-4000-8000-00000000c0de"
INLINE = "7a000000-0000-4000-8000-0000000011e0"
SIDES = (("in", "input"), ("out", "output"))


def _envelope(row: dict) -> dict:
    raw = row.get("payload_envelope") or ""
    return json.loads(raw) if raw else {}


def _compacted(payload: dict, side: str) -> bool:
    return side in _envelope(SPANS[payload["span_id"]])


def _insert(http, table: str, rows: list[dict]) -> None:
    http.raw_insert(
        table,
        insert_block="".join(json.dumps(r) + "\n" for r in rows).encode("utf-8"),
        fmt="JSONEachRow",
    )


def _compact_copy(payload: dict, project_id: str) -> dict:
    row = {**SPANS[payload["span_id"]], "project_id": project_id, "created_at": OLD}
    env = _envelope(row)
    for side, column in SIDES:
        if side in env:
            row[column] = PREVIEW
    return row


def _inline_copy(payload: dict, project_id: str) -> dict:
    row = {
        **SPANS[payload["span_id"]],
        "project_id": project_id,
        "created_at": OLD,
        "input": payload["input"],
        "output": payload["output"],
        "payload_encoding": "inline",
        "payload_envelope": "",
        "input_item_hashes": [],
        "output_item_hashes": [],
        "tool_def_hashes": [],
        "item_scope_id": "",
    }
    return row


@pytest.fixture(autouse=True)
def _fresh_state_cache():
    trajectory_hydration.reset_read_state_cache()
    trajectory_sql.reset_compacted_scope_cache()
    with trajectory_sql.pinned_compacted_scope(True):
        yield
    trajectory_hydration.reset_read_state_cache()
    trajectory_sql.reset_compacted_scope_cache()


@pytest.fixture(scope="module")
def ch():
    with ExitStack() as stack:
        try:
            database = stack.enter_context(_ch_test_owned_database("test_traj_sql_"))
            _ch_test_apply_v2_schema(database)
            http = _open_ch_test_http_client(database=database)
            stack.callback(http.close)
            native = stack.enter_context(_ch_test_native_client(database=database))
        except pytest.skip.Exception as exc:
            if os.environ.get("GITHUB_ACTIONS") == "true":
                pytest.fail(
                    f"the logical SQL tests must run in CI: {exc}", pytrace=False
                )
            raise
        assert native.execute("SELECT version()")[0][0].startswith("25.3.")
        _insert(http, "trajectory_items", ITEMS)
        _insert(http, "spans", list(SPANS.values()))
        _insert(
            http,
            "trajectory_items",
            [{**item, "project_id": COMPACT} for item in ITEMS],
        )
        _insert(http, "spans", [_compact_copy(p, COMPACT) for p in PAYLOADS])
        _insert(http, "spans", [_inline_copy(p, INLINE) for p in PAYLOADS])
        yield database, http, native


def _relation(native, side, project_id: str) -> dict[str, tuple[int, str]]:
    sql = trajectory_sql.logical_content_relation_sql(
        side, project_sql="project_id = %(project_id)s"
    )
    rows = native.execute(
        f"SELECT lc_key, lc_status, lc_text FROM ({sql})", {"project_id": project_id}
    )
    return {key: (status, text) for key, status, text in rows}


# --------------------------------------------------------------------------- #
# RD-6: the SQL rebuild equals the dedup-off bytes
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "side", [trajectory_sql.INPUT_SIDE, trajectory_sql.OUTPUT_SIDE]
)
def test_logical_content_equals_contract_payloads(ch, side):
    _database, _http, native = ch
    column = side.column
    expected = {
        payload_checksum(p[column]): (0, p[column])
        for p in PAYLOADS
        if _compacted(p, side.envelope_key)
    }
    assert expected, "the fixtures compact no such side"
    for project_id in (PROJECT_ID, COMPACT):
        got = _relation(native, side, project_id)
        assert got == expected
        for _status, text in got.values():
            # Byte-exact, not merely equal after decoding.
            assert text.encode("utf-8") in {
                v.encode("utf-8") for _s, v in expected.values()
            }


def test_logical_length_equals_lengthUTF8_of_original(ch):
    _database, _http, native = ch
    rows = native.execute(
        f"SELECT id, {trajectory_sql.logical_length_sql(trajectory_sql.INPUT_SIDE)}, "
        f"{trajectory_sql.logical_length_sql(trajectory_sql.OUTPUT_SIDE)}, "
        "input_length, output_length "
        "FROM spans WHERE project_id = %(project_id)s",
        {"project_id": COMPACT},
    )
    by_id = {p["span_id"]: p for p in PAYLOADS}
    assert len(rows) == len(PAYLOADS)
    stale = 0
    for span_id, logical_in, logical_out, stored_in, stored_out in rows:
        payload = by_id[span_id]
        assert (logical_in, logical_out) == (
            len(payload["input"]),
            len(payload["output"]),
        ), payload["case"]
        stale += (stored_in, stored_out) != (logical_in, logical_out)
    # The stored lengths measure previews: without the envelope they differ.
    assert stale > 0


def test_logical_content_with_refreshed_duplicate_item_rows(ch):
    """A refreshed key has two physical rows until a merge. A raw join would
    emit the item twice; the relation collapses them first."""
    _database, http, native = ch
    project_id = str(uuid.uuid4())
    payload = next(
        p for p in PAYLOADS if p["case"] == "long_history_over_preview_limit"
    )
    _insert(http, "spans", [_compact_copy(payload, project_id)])
    copies = [{**item, "project_id": project_id} for item in ITEMS]
    _insert(http, "trajectory_items", copies)
    _insert(
        http,
        "trajectory_items",
        [{**item, "persisted_at": "2026-11-21 00:00:00.000000"} for item in copies],
    )
    duplicated = native.execute(
        "SELECT count() FROM trajectory_items WHERE project_id = %(p)s",
        {"p": project_id},
    )[0][0]
    assert duplicated == 2 * len(ITEMS)
    got = _relation(native, trajectory_sql.INPUT_SIDE, project_id)
    assert got == {payload_checksum(payload["input"]): (0, payload["input"])}


@pytest.mark.parametrize(
    ("created_at", "marker"),
    [
        (OLD, trajectory_sql.LOGICAL_CONTENT_UNAVAILABLE),
        (None, trajectory_sql.LOGICAL_CONTENT_NOT_YET_VISIBLE),
    ],
    ids=["old_span_gone", "fresh_span_lag"],
)
@pytest.mark.parametrize("op", ["contains", "not_contains"])
def test_logical_content_missing_item_raises_not_empty_match(
    ch, created_at, marker, op
):
    """A span whose items were never written fails the statement, for a
    positive and a negated predicate alike; it never matches as ''."""
    _database, http, native = ch
    project_id = str(uuid.uuid4())
    payload = next(
        p for p in PAYLOADS if p["case"] == "long_history_over_preview_limit"
    )
    row = _compact_copy(payload, project_id)
    if created_at is None:
        row.pop("created_at")
    _insert(http, "spans", [row])
    with pinned_read_state(TrajectoryReadState.READY):
        builder = ClickHouseFilterBuilderV2(
            project_id=project_id, query_mode=ClickHouseFilterBuilderV2.QUERY_MODE_SPAN
        )
        where, params = builder.translate([_content_filter("input", op, "anything")])
    with pytest.raises(Exception) as caught:
        native.execute(
            f"SELECT id FROM spans WHERE project_id = %(project_id)s AND {where}",
            {**params, "project_id": project_id},
        )
    assert marker in str(caught.value)
    typed = trajectory_sql.logical_content_error(caught.value)
    assert typed is not None
    assert typed.code == trajectory_sql.LOGICAL_CONTENT_ERROR_CODES[marker]


@pytest.mark.parametrize(
    ("created_at", "code"),
    [
        (OLD, "logical_content_unavailable"),
        (None, "logical_content_not_yet_visible"),
    ],
    ids=["old_span_gone", "fresh_span_lag"],
)
@pytest.mark.parametrize("op", ["contains", "not_contains"])
def test_compacted_row_in_scope_without_items_fails_not_preview_match(
    ch, op, created_at, code
):
    """The scope gate finds no item for a project whose compacted span lost
    them all (or whose first items this replica does not have yet); the
    dev predicate it keeps still fails on that row instead of matching the
    preview, and passes on the project's inline rows. A span written within
    the fresh window can be replica lag, so it fails with the retryable
    marker; an older one with the marker for content that is gone."""
    _database, http, native = ch
    project_id = str(uuid.uuid4())
    payload = next(
        p for p in PAYLOADS if p["case"] == "long_history_over_preview_limit"
    )
    compacted = _compact_copy(payload, project_id)
    if created_at is None:
        compacted.pop("created_at")
    inline = {**_inline_copy(payload, project_id), "id": "i" + payload["span_id"][1:]}
    _insert(http, "spans", [compacted, inline])
    with (
        pinned_read_state(TrajectoryReadState.READY),
        trajectory_sql.pinned_compacted_scope(False),
    ):
        where, params = ClickHouseFilterBuilderV2(
            project_id=project_id, query_mode=ClickHouseFilterBuilderV2.QUERY_MODE_SPAN
        ).translate([_content_filter("input", op, PREVIEW)])
    assert "trajectory_items" not in where
    bound = {**params, "project_id": project_id}
    rows = native.execute(
        "SELECT id FROM spans PREWHERE project_id = %(project_id)s "
        f"AND id = %(inline)s WHERE {where}",
        {**bound, "inline": inline["id"]},
    )
    assert {r[0] for r in rows} == (set() if op == "contains" else {inline["id"]})
    with pytest.raises(Exception) as caught:
        native.execute(
            f"SELECT id FROM spans WHERE project_id = %(project_id)s AND {where}",
            bound,
        )
    typed = trajectory_sql.logical_content_error(caught.value)
    assert typed is not None, str(caught.value)[:500]
    assert typed.code == code
    assert typed.retryable is (created_at is None)


@pytest.mark.parametrize("join_use_nulls", [0, 1])
def test_joined_text_of_an_unmatched_compacted_row_is_unavailable(ch, join_use_nulls):
    """A compacted row whose key the joined relation does not hold fails the
    statement as unavailable, never reads as '': an unmatched row's
    lc_found is 0 by default and NULL under join_use_nulls, and both fail."""
    _database, http, native = ch
    project_id = str(uuid.uuid4())
    payload = next(
        p for p in PAYLOADS if p["case"] == "long_history_over_preview_limit"
    )
    _insert(http, "spans", [_compact_copy(payload, project_id)])
    # The relation admits another project only, so it holds no row for this
    # span's key: the join leaves the span unmatched.
    join, text = trajectory_sql.logical_text_join_sql(
        trajectory_sql.INPUT_SIDE, project_sql="project_id = %(other)s", alias="s"
    )
    with pytest.raises(Exception) as caught:
        native.execute(
            f"SELECT {text} FROM spans AS s {join} WHERE s.project_id = %(p)s",
            {"p": project_id, "other": str(uuid.uuid4())},
            settings={"join_use_nulls": join_use_nulls},
        )
    typed = trajectory_sql.logical_content_error(caught.value)
    assert typed is not None, str(caught.value)[:500]
    assert typed.code == "logical_content_unavailable"


@pytest.mark.parametrize("op", ["contains", "not_contains"])
def test_inline_scope_guard_ignores_compacted_rows_of_other_projects(ch, op):
    """The guard fails a statement only on a compacted row of the statement's
    own scope: another project's compacted row, written in the same part and
    granule, never fails a read of an inline project."""
    _database, http, native = ch
    inline_project, other_project = str(uuid.uuid4()), str(uuid.uuid4())
    payload = next(
        p for p in PAYLOADS if p["case"] == "long_history_over_preview_limit"
    )
    old = _compact_copy(payload, other_project)
    fresh = {**_compact_copy(payload, other_project), "id": "f" + old["id"][1:]}
    fresh.pop("created_at")
    inline = _inline_copy(payload, inline_project)
    _insert(http, "spans", [old, fresh, inline])
    with (
        pinned_read_state(TrajectoryReadState.READY),
        trajectory_sql.pinned_compacted_scope(False),
    ):
        where, params = ClickHouseFilterBuilderV2(
            project_id=inline_project,
            query_mode=ClickHouseFilterBuilderV2.QUERY_MODE_SPAN,
        ).translate([_content_filter("input", op, PREVIEW)])
    rows = native.execute(
        f"SELECT id FROM spans WHERE project_id = %(project_id)s AND {where}",
        {**params, "project_id": inline_project},
    )
    assert {r[0] for r in rows} == (set() if op == "contains" else {inline["id"]})


def _broken_copy(payload: dict, project_id: str, how: str) -> dict:
    """A compacted copy whose input side cannot be rebuilt: its checksum does
    not match, or its envelope is a version this reader does not know."""
    row = _compact_copy(payload, project_id)
    row.pop("created_at")  # fresh: a deterministic failure is not lag
    env = _envelope(row)
    if how == "checksum":
        env["in"]["x"] = "0" * 32
    else:
        # Its own key: a valid template with the same checksum elsewhere in
        # the project would (rightly) supply the content.
        env["v"] = 3
        env["in"]["x"] = "1" * 32
    row["payload_envelope"] = json.dumps(env, separators=(",", ":"))
    row["id"] = f"b{how[:4]}{payload['span_id'][5:]}"
    row["trace_id"] = str(uuid.uuid4())
    return row


@pytest.mark.parametrize("how", ["checksum", "envelope_v3"])
@pytest.mark.parametrize("op", ["contains", "not_contains"])
def test_unrebuildable_row_fails_only_statements_that_read_it(ch, how, op):
    """One broken compacted span in a project fails a statement that reads
    it, at once and with the non-retryable marker (an invalid side is not
    lag, even when fresh), and never a statement over other rows of the
    same project."""
    _database, http, native = ch
    project_id = str(uuid.uuid4())
    payload = next(
        p for p in PAYLOADS if p["case"] == "long_history_over_preview_limit"
    )
    good = _compact_copy(payload, project_id)
    bad = _broken_copy(payload, project_id, how)
    _insert(http, "spans", [good, bad])
    _insert(
        http, "trajectory_items", [{**item, "project_id": project_id} for item in ITEMS]
    )
    text = payload["input"]
    needle = text[len(text) // 2 : len(text) // 2 + 10]
    with pinned_read_state(TrajectoryReadState.READY):
        where, params = ClickHouseFilterBuilderV2(
            project_id=project_id, query_mode=ClickHouseFilterBuilderV2.QUERY_MODE_SPAN
        ).translate([_content_filter("input", op, needle)])
    bound = {**params, "project_id": project_id}
    rows = native.execute(
        "SELECT id FROM spans PREWHERE project_id = %(project_id)s "
        f"AND id = %(good)s WHERE {where}",
        {**bound, "good": good["id"]},
    )
    assert {r[0] for r in rows} == ({good["id"]} if op == "contains" else set())
    with pytest.raises(Exception) as caught:
        native.execute(
            f"SELECT id FROM spans WHERE project_id = %(project_id)s AND {where}",
            bound,
        )
    typed = trajectory_sql.logical_content_error(caught.value)
    assert typed is not None, str(caught.value)[:500]
    assert typed.code == "logical_content_unavailable"
    assert not typed.retryable


def test_fresh_unreadable_row_the_gate_missed_is_not_lag(ch):
    """In a scope the gate found without items, a compacted span written
    moments ago whose envelope this reader cannot read is not waiting for its
    items: the inline-scope guard fails it with the non-retryable marker at
    once, not with the replica-lag one."""
    _database, http, native = ch
    project_id = str(uuid.uuid4())
    payload = next(
        p for p in PAYLOADS if p["case"] == "long_history_over_preview_limit"
    )
    _insert(http, "spans", [_broken_copy(payload, project_id, "envelope_v3")])
    with (
        pinned_read_state(TrajectoryReadState.READY),
        trajectory_sql.pinned_compacted_scope(False),
    ):
        where, params = ClickHouseFilterBuilderV2(
            project_id=project_id, query_mode=ClickHouseFilterBuilderV2.QUERY_MODE_SPAN
        ).translate([_content_filter("input", "contains", PREVIEW)])
    assert "trajectory_items" not in where
    with pytest.raises(Exception) as caught:
        native.execute(
            f"SELECT id FROM spans WHERE project_id = %(project_id)s AND {where}",
            {**params, "project_id": project_id},
        )
    typed = trajectory_sql.logical_content_error(caught.value)
    assert typed is not None, str(caught.value)[:500]
    assert typed.code == "logical_content_unavailable"
    assert not typed.retryable


def test_compacted_scope_probe_reads_trajectory_items(ch):
    _database, _http, native = ch
    probe = trajectory_hydration.ReadStateProbe(
        f"live:{_database}",
        lambda sql, params, _names: [tuple(r) for r in native.execute(sql, params)],
    )
    token = trajectory_sql._pinned_compacted.set(None)
    try:
        ready = TrajectoryReadState.READY
        for scope, expected in (
            ([COMPACT], True),
            ([PROJECT_ID], True),
            ([INLINE], False),
            ([str(uuid.uuid4())], False),
            ([INLINE, COMPACT], True),
        ):
            assert (
                trajectory_sql.scope_has_compacted_content(
                    scope, state=ready, probe=probe
                )
                is expected
            ), scope
    finally:
        trajectory_sql._pinned_compacted.reset(token)


def test_logical_extra_keys_only_on_items_v1_rows(ch):
    """items_v1: the four sentinels go and the key they name comes back. A
    legacy row whose customer key is named like a sentinel keeps it."""
    _database, http, native = ch
    project_id = str(uuid.uuid4())
    customer = {
        trajectory_hydration.SENTINEL_PROMOTED_INPUT_KEY: "customer value",
        "custom.key": "v",
    }
    legacy = {
        **_inline_copy(PAYLOADS[0], project_id),
        "id": "legacy00000000001",
        "attributes_extra": customer,
    }
    json_case = next(p for p in PAYLOADS if p["case"] == "map_valued_input_attribute")
    compact = _compact_copy(json_case, project_id)
    _insert(http, "spans", [legacy, compact])
    rows = dict(
        native.execute(
            f"SELECT id, arraySort({trajectory_sql.logical_extra_keys_sql()}) "
            "FROM spans WHERE project_id = %(p)s",
            {"p": project_id},
        )
    )
    assert rows[legacy["id"]] == sorted(customer)
    stored = SPANS[json_case["span_id"]]["attributes_extra"]
    expected = sorted(
        {k for k in stored if k not in trajectory_sql.SENTINEL_KEYS}
        | {
            stored[k]
            for k in (
                trajectory_hydration.SENTINEL_PROMOTED_INPUT_KEY,
                trajectory_hydration.SENTINEL_PROMOTED_OUTPUT_KEY,
            )
            if k in stored
        }
    )
    assert rows[compact["id"]] == expected
    assert "input.value" in expected


# --------------------------------------------------------------------------- #
# RD-7 / RD-11: compiled filters select exactly the inline rows
# --------------------------------------------------------------------------- #
def _content_filter(column: str, op: str, value) -> dict:
    return {
        "column_id": column,
        "filter_config": {
            "col_type": "NORMAL",
            "filter_type": "number" if column.endswith("_length") else "text",
            "filter_op": op,
            "filter_value": value,
        },
    }


def _matching_ids(native, project_id: str, item: dict) -> set[str]:
    with pinned_read_state(TrajectoryReadState.READY):
        builder = ClickHouseFilterBuilderV2(
            project_id=project_id, query_mode=ClickHouseFilterBuilderV2.QUERY_MODE_SPAN
        )
        where, params = builder.translate([item])
    rows = native.execute(
        "SELECT id FROM spans WHERE project_id = %(project_id)s AND is_deleted = 0 "
        f"AND {where}",
        {**params, "project_id": project_id},
    )
    return {span_id for (span_id,) in rows}


def _needles(column: str) -> list[tuple[str, str]]:
    """(op, value) pairs taken from content a preview does not hold: the
    middle of the text, a span across a gap/item boundary, the whole text,
    its prefix and suffix, and envelope tokens that are not content."""
    side = "in" if column == "input" else "out"
    cases: list[tuple[str, str]] = []
    for payload in PAYLOADS:
        if not _compacted(payload, side):
            continue
        text = payload[column]
        middle = text[len(text) // 3 : len(text) // 3 + 8]
        gap0 = _envelope(SPANS[payload["span_id"]])[side]["g"][0]
        cases += [("contains", middle), ("not_contains", middle)]
        if 3 <= len(gap0) < len(text) - 3:
            cases.append(("contains", text[len(gap0) - 3 : len(gap0) + 3]))
        cases += [
            ("equals", text),
            ("not_equals", text),
            ("starts_with", text[:12]),
            ("ends_with", text[-12:]),
        ]
        x = _envelope(SPANS[payload["span_id"]])[side]["x"]
        for token in ('"r":"', x[:12], '"il":'):
            if token not in text:
                cases.append(("contains", token))
    return list(dict.fromkeys(cases))


@pytest.mark.parametrize("column", ["input", "output"])
def test_content_filters_items_v1_equal_inline(ch, column):
    _database, _http, native = ch
    needles = _needles(column)
    assert {op for op, _v in needles} >= {
        "contains",
        "not_contains",
        "equals",
        "not_equals",
        "starts_with",
        "ends_with",
    }
    beyond_preview = 0
    for op, value in needles:
        item = _content_filter(column, op, value)
        inline = _matching_ids(native, INLINE, item)
        assert _matching_ids(native, COMPACT, item) == inline, (op, value)
        beyond_preview += op == "contains" and bool(inline)
    # The proof is not vacuous: content-only needles do match.
    assert beyond_preview > 0


def test_in_filter_items_v1_equals_inline(ch):
    _database, _http, native = ch
    values = [p["input"] for p in PAYLOADS[:3]] + ["absent"]
    item = _content_filter("input", "in", values)
    inline = _matching_ids(native, INLINE, item)
    assert inline
    assert _matching_ids(native, COMPACT, item) == inline


@pytest.mark.parametrize("column", ["input_length", "output_length"])
@pytest.mark.parametrize("op", ["greater_than", "less_than_or_equal", "between"])
def test_input_length_filter_items_v1_equals_inline(ch, column, op):
    _database, _http, native = ch
    value = [40, 200] if op == "between" else 100
    item = _content_filter(column, op, value)
    inline = _matching_ids(native, INLINE, item)
    assert _matching_ids(native, COMPACT, item) == inline


def test_emptiness_filters_unchanged_and_equal_inline(ch):
    _database, _http, native = ch
    for op in ("is_null", "is_not_null"):
        item = _content_filter("input", op, None)
        with pinned_read_state(TrajectoryReadState.READY):
            where, _params = ClickHouseFilterBuilderV2(
                project_id=COMPACT,
                query_mode=ClickHouseFilterBuilderV2.QUERY_MODE_SPAN,
            ).translate([item])
        assert "payload_envelope" not in where
        assert _matching_ids(native, COMPACT, item) == _matching_ids(
            native, INLINE, item
        )


# --------------------------------------------------------------------------- #
# Through a real list builder: the filter lands in the latest-state collapse,
# which must pack the pointer columns the predicate names.
# --------------------------------------------------------------------------- #
_WINDOW = {
    "column_id": "start_time",
    "filter_config": {
        "filter_type": "datetime",
        "filter_op": "between",
        "filter_value": ["2026-11-19T00:00:00.000000Z", "2026-11-22T00:00:00.000000Z"],
    },
}


def _span_list_ids_and_count(native, project_id: str, item: dict):
    from tracer.services.clickhouse.v2.query_builders.span_list import (
        SpanListQueryBuilderV2,
    )

    with pinned_read_state(TrajectoryReadState.READY):
        builder = SpanListQueryBuilderV2(
            project_id=project_id,
            page_number=0,
            page_size=50,
            filters=[_WINDOW, item],
            sort_params=[],
            eval_config_ids=[],
            annotation_label_ids=[],
        )
        sql, params = builder.build()
        count_sql, count_params = builder.build_count_query()
    rows, columns = native.execute(sql, params, with_column_types=True)
    names = [name for name, _type in columns]
    position = names.index("span_id") if "span_id" in names else names.index("id")
    count = native.execute(count_sql, count_params)[0][0]
    return {row[position] for row in rows}, count


@pytest.mark.parametrize("op", ["contains", "not_contains"])
def test_span_list_builder_content_filter_items_v1_equals_inline(ch, op):
    _database, _http, native = ch
    payload = next(
        p for p in PAYLOADS if p["case"] == "long_history_over_preview_limit"
    )
    text = payload["input"]
    item = _content_filter("input", op, text[len(text) // 2 : len(text) // 2 + 10])
    expected = _matching_ids(native, INLINE, item)
    assert payload["span_id"] in expected if op == "contains" else expected
    inline_ids, inline_count = _span_list_ids_and_count(native, INLINE, item)
    compact_ids, compact_count = _span_list_ids_and_count(native, COMPACT, item)
    assert inline_ids == expected
    assert compact_ids == expected
    assert compact_count == inline_count == len(expected)


def test_trace_list_builder_content_filter_items_v1_equals_inline(ch):
    from tracer.services.clickhouse.v2.query_builders.trace_list import (
        TraceListQueryBuilderV2,
    )

    _database, _http, native = ch
    payload = next(
        p for p in PAYLOADS if p["case"] == "long_history_over_preview_limit"
    )
    text = payload["input"]
    item = _content_filter(
        "input", "contains", text[len(text) // 2 : len(text) // 2 + 10]
    )
    trace_of = {p["span_id"]: p["trace_id"] for p in PAYLOADS}
    expected = {trace_of[s] for s in _matching_ids(native, INLINE, item)}
    assert payload["trace_id"] in expected

    def trace_ids(project_id):
        with pinned_read_state(TrajectoryReadState.READY):
            sql, params = TraceListQueryBuilderV2(
                project_id=project_id,
                page_number=0,
                page_size=50,
                filters=[_WINDOW, item],
                sort_params=[],
                eval_config_ids=[],
                annotation_label_ids=[],
            ).build()
        rows, columns = native.execute(sql, params, with_column_types=True)
        position = [name for name, _type in columns].index("trace_id")
        return {row[position] for row in rows}

    assert trace_ids(INLINE) == expected
    assert trace_ids(COMPACT) == expected


# --------------------------------------------------------------------------- #
# A scope the gate found without items: the list builders keep the dev
# predicate under the inline-scope guard, which reads each row's write time.
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("op", ["contains", "not_contains"])
def test_span_list_builder_runs_the_inline_scope_guard(ch, op):
    from tracer.services.clickhouse.v2.query_builders.span_list import (
        SpanListQueryBuilderV2,
    )

    _database, _http, native = ch
    payload = next(
        p for p in PAYLOADS if p["case"] == "long_history_over_preview_limit"
    )
    text = payload["input"]
    item = _content_filter("input", op, text[len(text) // 2 : len(text) // 2 + 10])
    expected = _matching_ids(native, INLINE, item)
    with (
        pinned_read_state(TrajectoryReadState.READY),
        trajectory_sql.pinned_compacted_scope(False),
    ):
        builder = SpanListQueryBuilderV2(
            project_id=INLINE,
            page_number=0,
            page_size=50,
            filters=[_WINDOW, item],
            sort_params=[],
            eval_config_ids=[],
            annotation_label_ids=[],
        )
        sql, params = builder.build()
        count_sql, count_params = builder.build_count_query()
    for statement in (sql, count_sql):
        assert trajectory_sql.LOGICAL_CONTENT_NOT_YET_VISIBLE in statement
        assert "trajectory_items" not in statement
    rows, columns = native.execute(sql, params, with_column_types=True)
    names = [name for name, _type in columns]
    position = names.index("span_id") if "span_id" in names else names.index("id")
    assert {row[position] for row in rows} == expected
    assert native.execute(count_sql, count_params)[0][0] == len(expected)


def test_trace_list_builder_runs_the_inline_scope_guard(ch):
    from tracer.services.clickhouse.v2.query_builders.trace_list import (
        TraceListQueryBuilderV2,
    )

    _database, _http, native = ch
    payload = next(
        p for p in PAYLOADS if p["case"] == "long_history_over_preview_limit"
    )
    text = payload["input"]
    item = _content_filter(
        "input", "contains", text[len(text) // 2 : len(text) // 2 + 10]
    )
    trace_of = {p["span_id"]: p["trace_id"] for p in PAYLOADS}
    expected = {trace_of[s] for s in _matching_ids(native, INLINE, item)}
    assert payload["trace_id"] in expected
    with (
        pinned_read_state(TrajectoryReadState.READY),
        trajectory_sql.pinned_compacted_scope(False),
    ):
        sql, params = TraceListQueryBuilderV2(
            project_id=INLINE,
            page_number=0,
            page_size=50,
            filters=[_WINDOW, item],
            sort_params=[],
            eval_config_ids=[],
            annotation_label_ids=[],
        ).build()
    assert trajectory_sql.LOGICAL_CONTENT_NOT_YET_VISIBLE in sql
    assert "trajectory_items" not in sql
    rows, columns = native.execute(sql, params, with_column_types=True)
    position = [name for name, _type in columns].index("trace_id")
    assert {row[position] for row in rows} == expected


@pytest.mark.parametrize("builder_name", ["span_list", "trace_list"])
def test_list_builders_run_the_system_metric_content_guard(ch, builder_name):
    """The input system-metric filter in a scope the gate found without items
    runs under the inline-scope guard (in trace mode inside the trace
    subquery) and selects what the dev SQL selects."""
    from tracer.services.clickhouse.v2.query_builders.span_list import (
        SpanListQueryBuilderV2,
    )
    from tracer.services.clickhouse.v2.query_builders.trace_list import (
        TraceListQueryBuilderV2,
    )

    _database, _http, native = ch
    builder_class = (
        SpanListQueryBuilderV2
        if builder_name == "span_list"
        else TraceListQueryBuilderV2
    )
    key = "trace_id" if builder_name == "trace_list" else None
    payload = next(
        p for p in PAYLOADS if p["case"] == "long_history_over_preview_limit"
    )
    text = payload["input"]
    item = {
        "column_id": "input",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": "contains",
            "filter_value": text[len(text) // 2 : len(text) // 2 + 10],
        },
    }

    def ids(state):
        with (
            pinned_read_state(state),
            trajectory_sql.pinned_compacted_scope(False),
        ):
            sql, params = builder_class(
                project_id=INLINE,
                page_number=0,
                page_size=50,
                filters=[_WINDOW, item],
                sort_params=[],
                eval_config_ids=[],
                annotation_label_ids=[],
            ).build()
        assert (trajectory_sql.LOGICAL_CONTENT_NOT_YET_VISIBLE in sql) is (
            state is TrajectoryReadState.READY
        )
        rows, columns = native.execute(sql, params, with_column_types=True)
        names = [name for name, _type in columns]
        position = names.index(key or ("span_id" if "span_id" in names else "id"))
        return {row[position] for row in rows}

    dev = ids(TrajectoryReadState.NOT_READY)
    assert dev
    assert ids(TrajectoryReadState.READY) == dev


# --------------------------------------------------------------------------- #
# Statements that run on every request once the store is readable
# --------------------------------------------------------------------------- #
def _evidence_identity(native, project_id: str) -> dict[str, dict]:
    from ee.agenthub.insights.evidence import EvidenceQueryBuilder

    with pinned_read_state(TrajectoryReadState.READY):
        sql, params = EvidenceQueryBuilder(project_id=project_id).identity_query(
            [p["trace_id"] for p in PAYLOADS], limit=100
        )
    rows, columns = native.execute(sql, params, with_column_types=True)
    names = [name for name, _type in columns]
    return {
        row[names.index("span_id")]: dict(zip(names, row, strict=True)) for row in rows
    }


def test_evidence_identity_chars_items_v1_equal_inline(ch):
    _database, _http, native = ch
    compact = _evidence_identity(native, COMPACT)
    inline = _evidence_identity(native, INLINE)
    assert set(compact) == set(inline) == {p["span_id"] for p in PAYLOADS}
    by_id = {p["span_id"]: p for p in PAYLOADS}
    for span_id, row in compact.items():
        assert (
            (row["input_chars"], row["output_chars"])
            == (
                inline[span_id]["input_chars"],
                inline[span_id]["output_chars"],
            )
            == (len(by_id[span_id]["input"]), len(by_id[span_id]["output"]))
        )
        stored = SPANS[span_id]["attributes_extra"]
        if (
            SPANS[span_id].get("payload_encoding") == "items_v1"
            and stored.get(trajectory_hydration.SENTINEL_PROMOTED_INPUT_KEY)
            == "input.value"
        ):
            # The promoted input.value is charged at its logical length.
            assert row["input_value_chars"] == len(by_id[span_id]["input"])


def test_evidence_identity_charges_stored_attributes_of_compacted_spans(ch):
    """``_cost_parts`` takes a promoted value back out of ``extra_bytes``; on
    a compacted span the identity query adds it first, so its attributes
    are charged like those of an inline copy of the same stored row (whose
    ``attributes_extra`` holds no promoted copy), never 0."""
    from ee.agenthub.insights.evidence import _cost_parts

    _database, _http, native = ch
    compact = _evidence_identity(native, COMPACT)
    inline = _evidence_identity(native, INLINE)
    promoted = 0
    for span_id, row in compact.items():
        _fixed, columns, _status, sizes = _cost_parts(row)
        _ifixed, inline_columns, _istatus, inline_sizes = _cost_parts(inline[span_id])
        # columns = [input, (value), output, (value), extra, attrs, events, metadata]
        assert columns[-4] == inline_columns[-4], span_id
        assert sizes["attributes"] == inline_sizes["attributes"], span_id
        stored = SPANS[span_id]["attributes_extra"]
        if SPANS[span_id].get("payload_encoding") == "items_v1" and "input.value" in (
            stored.get(trajectory_hydration.SENTINEL_PROMOTED_INPUT_KEY),
            stored.get(trajectory_hydration.SENTINEL_PROMOTED_OUTPUT_KEY),
        ):
            assert row["extra_bytes"] > inline[span_id]["extra_bytes"], span_id
            assert columns[-4] > 0, span_id
            promoted += 1
    assert promoted > 0, "no compacted span carries a promoted value"


def test_evidence_content_extra_rest_hides_sentinels_on_items_v1_rows(ch):
    from datetime import UTC, datetime

    from ee.agenthub.insights.evidence import EvidenceQueryBuilder
    from tracer.services.clickhouse.v2.trace_detail_reads import (
        PhysicalSpanIdentity,
    )

    _database, _http, native = ch
    identities = [
        PhysicalSpanIdentity(
            project_id=COMPACT,
            trace_id=p["trace_id"],
            span_id=p["span_id"],
            start_time=datetime.fromisoformat(
                SPANS[p["span_id"]]["start_time"]
            ).replace(tzinfo=UTC),
        )
        for p in PAYLOADS
    ]
    with pinned_read_state(TrajectoryReadState.READY):
        sql, params = EvidenceQueryBuilder(project_id=COMPACT).content_query(
            identities, heavy_chars=100_000, status_chars=100
        )
    rows, columns = native.execute(sql, params, with_column_types=True)
    names = [name for name, _type in columns]
    assert len(rows) == len(PAYLOADS)
    for row in rows:
        record = dict(zip(names, row, strict=True))
        extra = json.loads(record["attributes_extra"] or "{}")
        assert not set(extra) & set(trajectory_sql.SENTINEL_KEYS), record["id"]
        stored = SPANS[record["id"]]["attributes_extra"]
        kept = {
            k
            for k in stored
            if k not in trajectory_sql.SENTINEL_KEYS
            and k not in ("input.value", "output.value")
        }
        assert set(extra) == kept, record["id"]


def test_voice_call_list_span_attributes_hide_sentinels_only_on_items_v1_rows(ch):
    from tracer.services.clickhouse.v2.query_builders.voice_call_list import (
        _VoiceTraceReplayBuilder,
    )

    _database, http, native = ch
    project_id = str(uuid.uuid4())
    customer = {trajectory_hydration.SENTINEL_PROMOTED_OUTPUT_KEY: "mine", "k": "v"}
    legacy = {
        **_inline_copy(PAYLOADS[0], project_id),
        "id": "legacy00000000002",
        "attributes_extra": customer,
    }
    _insert(http, "spans", [legacy, *(_compact_copy(p, project_id) for p in PAYLOADS)])
    builder = _VoiceTraceReplayBuilder.__new__(_VoiceTraceReplayBuilder)
    with pinned_read_state(TrajectoryReadState.READY):
        expression = {
            alias: expr for expr, alias in builder._root_replay_content_fields()
        }["span_attributes"]
    rows = native.execute(
        f"SELECT id, {expression} FROM spans WHERE project_id = %(p)s",
        {"p": project_id},
    )
    for span_id, raw in rows:
        keys = set(json.loads(raw))
        if span_id == legacy["id"]:
            assert keys == set(customer)
            continue
        stored = SPANS[span_id]["attributes_extra"]
        assert keys == set(stored) - set(trajectory_sql.SENTINEL_KEYS), span_id
