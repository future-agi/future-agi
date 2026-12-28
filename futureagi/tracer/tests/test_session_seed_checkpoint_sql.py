"""SQL unit regressions for pre-grouping session seed checkpoint placement."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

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
