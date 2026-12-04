"""Live CH25 lane (``CH25_DATABASE``): Task preview span cursors over max-length
text stay exact under the parser limit. Default granularity: not pruning."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tracer.selectors.trace_filter_reads import read_bounded_filter_page
from tracer.services.clickhouse.list_cursor import ListCursor
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    _CLICKHOUSE_MAX_QUERY_SIZE_BYTES,
)
from tracer.services.clickhouse.query_service import QueryResult
from tracer.services.clickhouse.v2.query_builders.span_list import (
    SpanListQueryBuilderV2,
)
from tracer.tests._users_live_ch import lane_client
from tracer.tests.test_bounded_trace_filter_reads import _render_driver_sql
from tracer.tests.test_list_long_text_parser_limit import (
    _literal,
    _max_length_with_k,
    _text,
)
from tracer.views.observation_span import (
    SPAN_LIST_CARRIED_SLICE_WIDTH_CAP,
    SPAN_LIST_READ_SETTINGS,
    _span_cursor_order_for_partial_page,
)

pytestmark = pytest.mark.integration

PROJECT = str(uuid.uuid4())
KEY, OTHER_KEY = "raw_log", "raw_log_copy"
WINDOW_START = datetime(2026, 8, 12, tzinfo=UTC)
WINDOW_END = WINDOW_START + timedelta(hours=6)
KELVIN = "\N{KELVIN SIGN}"
SCAN_FIELDS = ("slice_start", "slice_end", "before_start_time", "before_id")

# The measured shapes: three "k"s (a 330,893-byte span seed before the guard),
# and two "k"s in a value of newlines (298,049 bytes). Both 16 KiB.
MAX_VALUE = _max_length_with_k(3)
PAIR_VALUE = _max_length_with_k(2, "a\n")
# Equal length, differing in the last byte: one never stored, one a near miss.
ABSENT, NEAR = MAX_VALUE[:-1] + "q", MAX_VALUE[:-1] + "z"
LONGER = MAX_VALUE + "x"  # one byte past the public maximum
FILLER = _text(len(MAX_VALUE), "a filler reply, kept apart. ")
assert len({MAX_VALUE, PAIR_VALUE, ABSENT, NEAR, LONGER, FILLER}) == 6
assert len(ABSENT) == len(NEAR) == len(MAX_VALUE)

# Minute in the window -> (key, stored value). Matches come exact, in upper
# case and with Kelvin signs; controls sit beside them.
STORED: dict[int, tuple[str, str]] = {
    10: (KEY, MAX_VALUE),
    40: (KEY, MAX_VALUE.upper()),
    70: (KEY, MAX_VALUE.replace("k", KELVIN)),
    100: (KEY, PAIR_VALUE),
    130: (KEY, PAIR_VALUE.upper()),
    160: (KEY, PAIR_VALUE.replace("k", KELVIN)),
    190: (KEY, PAIR_VALUE),
    220: (KEY, PAIR_VALUE),
    250: (KEY, PAIR_VALUE),
    20: (KEY, LONGER),
    200: (KEY, LONGER.upper()),
    30: (KEY, NEAR),
    230: (KEY, NEAR),
    55: (OTHER_KEY, MAX_VALUE),
    -30: (KEY, MAX_VALUE),  # before the window
}
for _minute in range(0, 300, 5):  # ordinary spans in the granules around them
    STORED.setdefault(_minute, (KEY, FILLER if _minute % 2 else "ok"))

# Escaped (quote, newline) values around the guard's 16 KiB of spellings:
# one "k" in 8,192 bytes is two 8 KiB spellings, kept; in 8,193 bytes it is
# two bytes over, declined. Stored after the fillers, exact/upper/Kelvin.
EDGE = _text(4096, "e'\n") + "k" + _text(4095, "e'\n")
EDGE_OVER = _text(4096, "o'\n") + "k" + _text(4096, "o'\n")
assert len(EDGE) * 2 == 16_384 and len(EDGE_OVER) * 2 == 16_386
assert EDGE.count("k") == EDGE_OVER.count("k") == 1
for _minute, _value in [(302, EDGE), (307, EDGE_OVER)]:
    STORED[_minute] = (KEY, _value)
    STORED[_minute + 10] = (KEY, _value.upper())
    STORED[_minute + 20] = (KEY, _value.replace("k", KELVIN))

SPAN_DEFAULTS: dict[str, object] = {"observation_type": "llm", "service_name": "svc"}
SPAN_DEFAULTS |= {"name": "preview", "latency_ms": 10, "status": "OK", "model": ""}
SPAN_DEFAULTS |= {"provider": "", "is_deleted": 0, "_version": 1}


def _span_id(minute: int) -> str:
    return f"span-{minute + 100:03d}"


def _start(minute: int) -> datetime:
    return WINDOW_START + timedelta(minutes=minute)


@pytest.fixture(scope="module")
def ch_client():
    with lane_client() as client:
        yield client


@pytest.fixture(scope="module")
def stored_spans(ch_client):
    project = uuid.UUID(PROJECT)
    rows = [
        {
            **SPAN_DEFAULTS,
            "project_id": project,
            "start_time": _start(minute),
            "end_time": _start(minute) + timedelta(seconds=1),
            "trace_id": str(uuid.uuid5(project, f"trace-{minute}")),
            "id": _span_id(minute),
            "attrs_string": {key: value},
        }
        for minute, (key, value) in STORED.items()
    ]
    columns = list(rows[0])
    try:
        ch_client.execute(
            f"INSERT INTO spans ({', '.join(columns)}) VALUES",
            [tuple(row[column] for column in columns) for row in rows],
        )
        yield
    finally:
        ch_client.execute(
            "ALTER TABLE spans DELETE WHERE project_id = %(project)s "
            "SETTINGS mutations_sync = 2",
            {"project": project},
        )


def _expected(values: list[str]) -> list[str]:
    """Oracle: stored whole-value matches in the window, newest first."""

    targets = {value.lower() for value in values}  # str.lower folds U+212A to "k"
    minutes = [
        minute
        for minute, (key, value) in STORED.items()
        if key == KEY
        and value.lower() in targets
        and WINDOW_START <= _start(minute) < WINDOW_END
    ]
    return [_span_id(minute) for minute in sorted(minutes, reverse=True)]


def _filters(operation: str, values: list[str]) -> list[dict]:
    config = {
        "col_type": "SPAN_ATTRIBUTE",
        "filter_type": "text",
        "filter_op": operation,
        "filter_value": values[0] if operation == "equals" else values,
    }
    if operation == "in":  # the picker's provenance shape
        config["attribute_value_types"] = ["string"] * len(values)
    window = {"filter_type": "datetime", "filter_op": "between"}
    window["filter_value"] = [WINDOW_START.isoformat(), WINDOW_END.isoformat()]
    return [
        {"column_id": "created_at", "filter_config": window},
        {"column_id": KEY, "filter_config": config},
    ]


class _LaneAnalytics:
    """Runs each statement as sent and keeps it as clickhouse-driver renders it."""

    def __init__(self, client, rendered: list[str]):
        self.client, self.rendered = client, rendered

    def execute_ch_query(self, query, params, *, timeout_ms, settings, **_options):
        self.rendered.append(_render_driver_sql(query, params or {}))
        wall = max((timeout_ms or 0) / 1000, 5.0)
        data, schema = self.client.execute(
            query,
            params or {},
            settings={**(settings or {}), "max_execution_time": wall},
            with_column_types=True,
        )
        names = [name for name, _type in schema]
        rows = [dict(zip(names, row, strict=True)) for row in data]
        return QueryResult(
            data=rows, row_count=len(rows), backend_used="clickhouse", query_time_ms=0.0
        )


def _continuation(cursor: ListCursor | None) -> dict:
    """The reader arguments observation_span.py derives from a decoded cursor."""

    if cursor is None:
        return {}
    scan = {f"continuation_{n}": getattr(cursor, f"scan_{n}") for n in SCAN_FIELDS}
    order = {"cursor_start_time": cursor.order[0]}
    return {**order, "cursor_order_token": tuple(cursor.order[1:]), **scan}


def _preview(ch_client, filters: list[dict]):
    """Every one-row hop of a Task preview, minting cursors as the view does."""

    rendered: list[str] = []
    hops = []
    cursor = None
    for _ in range(80):
        builder = SpanListQueryBuilderV2(
            project_id=PROJECT,
            filters=filters,
            page_number=0,
            page_size=1,
            eval_config_ids=[],
            annotation_label_ids=[],
            eval_count_mode=True,
            bounded_internal_scan=True,
        )
        # The bounded lane serves the preview: no other lane answers it.
        assert builder.supports_bounded_filter_scan()
        assert builder.bounded_filter_degraded_error_code() is None
        page = read_bounded_filter_page(
            builder=builder,
            analytics=_LaneAnalytics(ch_client, rendered),
            filters=filters,
            key_field="id",
            page_number=0,
            page_size=1,
            deadline_ms=20_000,  # wide: membership and flags, not timing
            read_settings=SPAN_LIST_READ_SETTINGS,
            include_incomplete_rows=True,
            bounded_continuation=True,
            carry_continuation_slice_width=True,
            carried_slice_width_cap=SPAN_LIST_CARRIED_SLICE_WIDTH_CAP,
            **_continuation(cursor),
        )
        hops.append(page)
        assert len(page.rows) <= 1
        incomplete_with_checkpoint = not page.complete and (
            page.has_more or page.continuation_slice_end is not None
        )
        if not ((page.complete and page.has_more) or incomplete_with_checkpoint):
            # Terminal: no cursor, and the read proved the rest empty.
            assert page.complete is True and page.has_more is False
            return hops, rendered
        if not page.complete:  # a checkpoint hop never stops on a failed statement
            assert all(attempt.error_code is None for attempt in page.attempts)
        order = _span_cursor_order_for_partial_page(
            rows=page.rows, bounded_page=page, cursor_state=cursor
        )
        # The scan checkpoint travels only when the page has no more of its own.
        fields = () if page.has_more else SCAN_FIELDS
        scan = {f"scan_{n}": getattr(page, f"continuation_{n}") for n in fields}
        cursor = ListCursor(
            window_start=WINDOW_START, window_end=WINDOW_END, order=tuple(order), **scan
        )
    pytest.fail("the Task preview cursor did not reach a terminal hop in 80 hops")


def _assert_within_the_parser_limit(rendered: list[str], values: list[str]) -> None:
    assert rendered
    assert max(len(s.encode()) for s in rendered) < _CLICKHOUSE_MAX_QUERY_SIZE_BYTES
    for value in values:  # not vacuous: the value is in what we measured
        assert any(_literal(value) in statement for statement in rendered)
    # No Kelvin-sign spelling is enumerated: those pushed the seed past the limit.
    assert not any(KELVIN in statement for statement in rendered)


@pytest.mark.parametrize(
    ("operation", "values", "matches"),
    [
        pytest.param("equals", [MAX_VALUE], 3, id="max-length-value"),
        pytest.param("in", [MAX_VALUE, PAIR_VALUE], 9, id="value-pair"),
        # Four spellings pass the count cap; only the byte bound declines
        # them, which kept this seed off its measured 298,049 bytes.
        pytest.param("equals", [PAIR_VALUE], 6, id="escaped-two-k-value"),
        pytest.param("equals", [LONGER], 2, id="longer-control"),
    ],
)
def test_task_preview_long_text_cursors_return_the_independent_match_set(
    ch_client, stored_spans, operation, values, matches
):
    expected = _expected(values)
    assert len(expected) == matches
    hops, rendered = _preview(ch_client, _filters(operation, values))

    ids = [row["id"] for page in hops for row in page.rows]
    assert len(ids) == len(set(ids)), "a span was previewed twice"
    assert ids == expected
    assert len(hops) >= matches  # one row a hop: matches reached through cursors
    _assert_within_the_parser_limit(rendered, values)


def test_task_preview_equal_length_absent_value_is_empty_and_terminal(
    ch_client, stored_spans
):
    assert _expected([ABSENT]) == []
    hops, rendered = _preview(ch_client, _filters("equals", [ABSENT]))

    assert all(page.rows == [] for page in hops)
    assert hops[-1].complete is True and hops[-1].has_more is False
    _assert_within_the_parser_limit(rendered, [ABSENT])


@pytest.mark.parametrize(
    ("value", "spelled"),
    [
        pytest.param(EDGE, True, id="escaped-at-the-byte-bound"),
        pytest.param(EDGE_OVER, False, id="escaped-just-over"),
    ],
)
def test_task_preview_kelvin_spellings_stop_exactly_at_the_byte_bound(
    ch_client, stored_spans, value, spelled
):
    """Negative control for the byte bound: moved either way, a row here fails."""

    expected = _expected([value])
    assert len(expected) == 3
    hops, rendered = _preview(ch_client, _filters("equals", [value]))

    assert [row["id"] for page in hops for row in page.rows] == expected
    assert rendered
    assert max(len(s.encode()) for s in rendered) < _CLICKHOUSE_MAX_QUERY_SIZE_BYTES
    assert any(_literal(value) in statement for statement in rendered)
    assert any(KELVIN in statement for statement in rendered) is spelled
