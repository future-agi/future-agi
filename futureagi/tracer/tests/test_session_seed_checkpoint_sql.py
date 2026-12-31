"""SQL unit regressions for pre-grouping session seed checkpoint placement."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from tracer.selectors.trace_filter_reads import read_bounded_filter_page
from tracer.services.clickhouse.query_service import QueryResult
from tracer.services.clickhouse.v2.query_builders.session_list import (
    SessionListQueryBuilderV2,
)

PROJECT = "11111111-1111-4111-8111-111111111111"
START = datetime(2026, 8, 8)
END = START + timedelta(days=1)
CHECKPOINT_TIME = datetime(2026, 8, 8, 12, 0, 0, 123456)
CHECKPOINT_ID = "00000000-0000-4000-8000-000000000002"


def _status_filters() -> list[dict[str, Any]]:
    return [
        {
            "column_id": "created_at",
            "filter_config": {
                "filter_type": "datetime",
                "filter_op": "between",
                "filter_value": [START, END],
            },
        },
        {
            "column_id": "status",
            "property_id": "system_attribute:sessions:status",
            "filter_config": {
                "filter_type": "text",
                "filter_op": "in",
                "filter_value": ["ERROR"],
                "col_type": "SYSTEM_METRIC",
            },
        },
    ]


def test_raw_seed_applies_checkpoint_before_group_by() -> None:
    builder = SessionListQueryBuilderV2(
        project_id=PROJECT,
        filters=_status_filters(),
    )
    sql, params = builder.build_filter_seed_page(
        slice_start=START,
        slice_end=END,
        limit=50,
        before_start_time=CHECKPOINT_TIME,
        before_id=CHECKPOINT_ID,
    )
    assert params["filter_before_session_id"] == CHECKPOINT_ID
    assert "seed_spans.start_time < fromUnixTimestamp64Micro(" in sql
    assert "toString(seed_spans.trace_session_id) < %(filter_before_session_id)s" in sql
    keyset_pos = sql.index("seed_spans.start_time < fromUnixTimestamp64Micro(")
    group_pos = sql.index("GROUP BY seed_spans.trace_session_id")
    assert keyset_pos < group_pos

    outer_part = sql.split("FROM seed_sessions", 1)[1]
    assert "filter_before_start_time_us" not in outer_part


def test_sampled_seed_applies_remapped_checkpoint_before_group_by() -> None:
    builder = SessionListQueryBuilderV2(
        project_id=PROJECT,
        filters=_status_filters(),
        bounded_sampling_rate=50.0,
        bounded_sampling_salt="salt-1",
    )
    sql, params = builder.build_filter_seed_page(
        slice_start=START,
        slice_end=END,
        limit=50,
        before_start_time=CHECKPOINT_TIME,
        before_id=CHECKPOINT_ID,
    )
    assert params["filter_before_session_id"] == CHECKPOINT_ID
    assert "raw_roots.start_time < fromUnixTimestamp64Micro(" in sql
    keyset_pos = sql.index("raw_roots.start_time < fromUnixTimestamp64Micro(")
    remap_join_pos = sql.index("AS seed_ts_remap")
    group_pos = sql.index("GROUP BY session_id")
    assert remap_join_pos < keyset_pos < group_pos

    outer_part = sql.split("FROM seed_sessions", 1)[1]
    assert "filter_before_start_time_us" not in outer_part
    assert "cityHash64(%(bounded_sampling_salt)s" in outer_part


def test_seed_without_checkpoint_omits_keyset_predicates() -> None:
    builder = SessionListQueryBuilderV2(
        project_id=PROJECT,
        filters=_status_filters(),
    )
    sql, params = builder.build_filter_seed_page(
        slice_start=START,
        slice_end=END,
        limit=50,
    )
    assert "filter_before_start_time_us" not in params
    assert "filter_before_start_time_us" not in sql


@pytest.mark.parametrize("sampled", [False, True])
def test_seed_applies_checkpoint_after_group_by_while_newer_seeds_are_held(
    sampled: bool,
) -> None:
    builder = SessionListQueryBuilderV2(
        project_id=PROJECT,
        filters=_status_filters(),
        **(
            {"bounded_sampling_rate": 50.0, "bounded_sampling_salt": "salt-1"}
            if sampled
            else {}
        ),
    )
    sql, params = builder.build_filter_seed_page(
        slice_start=START,
        slice_end=END,
        limit=50,
        before_start_time=CHECKPOINT_TIME,
        before_id=CHECKPOINT_ID,
        newer_seeds_are_held=True,
    )
    raw_part, outer_part = sql.split("FROM seed_sessions", 1)

    assert params["filter_before_session_id"] == CHECKPOINT_ID
    assert "filter_before_start_time_us" not in raw_part
    assert "WHERE (start_time < fromUnixTimestamp64Micro(" in outer_part
    assert "toString(session_id) < %(filter_before_session_id)s" in outer_part
    assert ("cityHash64(%(bounded_sampling_salt)s" in outer_part) is sampled


class _SessionsOfSeveralTraces:
    """``count`` sessions with two root spans each inside the newest hour.

    The seed answers as ClickHouse does: a checkpoint inside the grouping
    removes newer roots, one after it removes whole sessions. The classifier
    ranks a session by its oldest root; every tenth session matches.
    """

    # As the application's own query service: no optional probe comes first.
    supports_bounded_speculative_reads = False

    def __init__(self, count: int):
        self.roots = {
            f"00000000-0000-4000-8000-{index:012d}": (
                END - timedelta(seconds=1 + index),
                END - timedelta(seconds=1 + count + index),
            )
            for index in range(count)
        }
        self.matching = set(list(self.roots)[::10])
        self.seeded: list[str] = []

    def execute_ch_query(self, query, params, *, timeout_ms=None, settings=None):
        del timeout_ms, settings
        rows = (
            self._seed(query, params)
            if "seed_sessions AS" in query
            else self._classify(params)
        )
        rows.sort(key=lambda row: (row["start_time"], row["session_id"]), reverse=True)
        if "seed_sessions AS" in query:
            rows = rows[: params["filter_seed_limit"]]
            self.seeded.extend(row["session_id"] for row in rows)
        return QueryResult(rows, len(rows), "clickhouse", 1.0)

    def _seed(self, query, params):
        before = params.get("filter_before_start_time")
        boundary = (before, params.get("filter_before_session_id"))
        raw_part = query.split("FROM seed_sessions", 1)[0]
        raw_keyset = "filter_before_start_time_us" in raw_part
        rows = []
        for session_id, roots in self.roots.items():
            seen = [
                root
                for root in roots
                if params["filter_slice_start"] <= root < params["filter_slice_end"]
                and (not raw_keyset or (root, session_id) < boundary)
            ]
            if seen and (before is None or (max(seen), session_id) < boundary):
                rows.append({"session_id": session_id, "start_time": max(seen)})
        return rows

    def _classify(self, params):
        asked = {
            str(value)
            for bound in params.values()
            if isinstance(bound, list | tuple)
            for value in bound
        }
        return [
            {"session_id": session_id, "start_time": min(self.roots[session_id])}
            for session_id in sorted(asked & self.matching)
        ]


def _read_sessions(world: _SessionsOfSeveralTraces, **kwargs: Any):
    builder = SessionListQueryBuilderV2(
        project_id=PROJECT,
        filters=[
            _status_filters()[0],
            {
                "column_id": "service.version",
                "filter_config": {
                    "col_type": "SPAN_ATTRIBUTE",
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": "v2.1",
                },
            },
        ],
        page_size=10,
        bounded_internal_scan=True,
    )
    return read_bounded_filter_page(
        builder=builder,
        analytics=world,
        filters=builder.filters,
        key_field="session_id",
        page_number=0,
        page_size=10,
        deadline_ms=60_000,
        max_candidates=200,
        classify_batch_size=builder.recommended_filter_classify_batch_size(),
        **kwargs,
    )


def test_numbered_page_seeds_a_session_of_several_traces_once() -> None:
    world = _SessionsOfSeveralTraces(600)

    # Three full seed pages, the one that ends the slice, and four classifier
    # batches for each full page.
    page = _read_sessions(world, max_query_count=16)

    assert page.complete is True
    assert len(world.seeded) == len(set(world.seeded)) == 600
    assert [row["session_id"] for row in page.rows] == sorted(world.matching)[:10]


def test_cursor_page_keeps_older_roots_below_its_checkpoint() -> None:
    world = _SessionsOfSeveralTraces(600)

    _read_sessions(
        world,
        max_query_count=48,
        bounded_continuation=True,
        include_incomplete_rows=True,
    )

    assert len(world.seeded) > len(set(world.seeded))
