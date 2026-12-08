"""The trace-list rollup join names each WITH scalar once in its final SELECT.

ClickHouse's analyzer resolves a ``WITH (subquery) AS name`` scalar again at
every reference: the value is cached, the analysis of the subquery is not.
``first_llm_contents`` nests ``trace_rollup_rows``, whose usage proof is a large
lambda tree, so each extra reference in the final SELECT cost a full analysis
of both. The page's content statement now reads ``first_llm_contents`` as a
column of its FROM subquery, which keeps every value; for this test's fixture
the statement resolves its scalars 3 times instead of 13.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tracer.selectors.trace_filter_reads import read_bounded_filter_page
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.tests._ch_seed import _get_ch_client
from tracer.views.trace import TRACE_LIST_READ_SETTINGS

SHAPE_PROJECT_ID = "00000000-0000-4000-8000-0000000000f1"
SHAPE_START_US = 1_772_323_200_000_000  # 2026-03-01T00:00:00Z
# The rollup join defines two WITH scalars: trace_rollup_rows and
# first_llm_contents. Each is computed exactly once per statement (one cache
# miss each); every further reference is a scalar cache hit, which ClickHouse
# still re-analyzes.
WITH_SCALARS = 2
# Scalar resolutions (misses plus local and global cache hits) of this test's
# content statement on the CI ClickHouse image, measured for this fixture:
# before this change the statement needed 13 (2 misses, 11 global hits);
# after it, 3 (2 misses, 1 global hit).
SCALAR_RESOLUTIONS_AFTER = 3


def _time_filter(start: datetime, end: datetime) -> dict[str, Any]:
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [start.isoformat(), end.isoformat()],
        },
    }


def _identifier_count(sql: str, name: str) -> int:
    return len(re.findall(rf"\b{name}\b", sql))


def _final_select(sql: str) -> str:
    """The rollup join's final SELECT: everything after the last scalar."""

    marker = ") AS first_llm_contents"
    assert sql.count(marker) == 1
    after_scalars = sql.split(marker, 1)[1]
    # The join's own alias, not the trace_rollup_* column aliases.
    parts = re.split(r"\)\s+AS\s+trace_rollup\b", after_scalars, maxsplit=1)
    assert len(parts) == 2
    return parts[0]


def test_rollup_final_select_names_each_scalar_once() -> None:
    builder = TraceListQueryBuilderV2(
        project_id=SHAPE_PROJECT_ID,
        filters=[
            _time_filter(datetime(2026, 2, 28), datetime(2026, 3, 2)),
        ],
    )
    trace_id = "00000000-0000-4000-8000-0000000000f2"
    sql, _params = builder.build_content_query(
        [trace_id],
        root_identities=[
            (
                SHAPE_PROJECT_ID,
                trace_id,
                "00000000-0000-4000-8000-0000000000f3",
                SHAPE_START_US,
                "chain",
                "svc",
                SHAPE_START_US,
                1,
            )
        ],
        include_trace_rollup=True,
    )

    final_select = _final_select(sql)
    assert _identifier_count(final_select, "first_llm_contents") == 1
    assert _identifier_count(final_select, "trace_rollup_rows") == 1
    # The definition, the content key lookup inside first_llm_contents, and
    # the final SELECT's one row source.
    assert _identifier_count(sql, "trace_rollup_rows") == 3
    assert _identifier_count(sql, "first_llm_contents") == 2


def _span(name, trace_id, span_id, parent, project_id, org_id, started, **extra):
    row = {
        "id": span_id,
        "trace_id": trace_id,
        "project_id": project_id,
        "org_id": org_id,
        "parent_span_id": parent,
        "name": name,
        "observation_type": "llm" if parent else "chain",
        "start_time": started,
        "end_time": started + timedelta(seconds=1),
        "created_at": started,
        "input": "",
        "output": "",
    }
    row.update(extra)
    return row


SCALAR_EVENTS = (
    "ScalarSubqueriesCacheMiss",
    "ScalarSubqueriesLocalCacheHit",
    "ScalarSubqueriesGlobalCacheHit",
)


def _scalar_subquery_events(project_id: str) -> tuple[int, int, int]:
    """(cache misses, local hits, global hits) of the page's content statement."""

    client = _get_ch_client()
    try:
        # query_log's ProfileEvents map omits counters that stayed at zero, so
        # a renamed counter would read as a genuine zero. Check the names
        # against the server's list of counters, including zero ones.
        known = {
            row[0]
            for row in client.query(
                "SELECT name FROM system.events WHERE name IN ("
                + ", ".join(f"'{name}'" for name in SCALAR_EVENTS)
                + ") SETTINGS system_events_show_zero_values = 1"
            ).result_rows
        }
        assert known == set(SCALAR_EVENTS), sorted(set(SCALAR_EVENTS) - known)
        client.command("SYSTEM FLUSH LOGS")
        rows = client.query(
            "SELECT ProfileEvents['ScalarSubqueriesCacheMiss'], "
            "ProfileEvents['ScalarSubqueriesLocalCacheHit'], "
            "ProfileEvents['ScalarSubqueriesGlobalCacheHit'] "
            "FROM system.query_log "
            "WHERE type = 'QueryFinish' AND event_date >= yesterday() "
            "AND is_initial_query "
            "AND position(query, 'first_llm_contents') > 0 "
            "AND position(query, {project_id:String}) > 0 "
            "ORDER BY event_time_microseconds DESC LIMIT 1",
            parameters={"project_id": project_id},
        ).result_rows
    finally:
        client.close()
    assert rows, "the content statement was not found in system.query_log"
    misses, local_hits, global_hits = (int(value) for value in rows[0])
    return misses, local_hits, global_hits


@pytest.mark.django_db
def test_rollup_content_reads_first_llm_span_on_clickhouse(ch_seed) -> None:
    project_id = str(uuid.uuid4())
    org_id = str(uuid.uuid4())
    now = datetime.now(UTC).replace(microsecond=0)
    window_start = now - timedelta(days=2)
    window_end = now - timedelta(days=1)
    empty_root_trace = str(uuid.uuid4())
    other_empty_root_trace = str(uuid.uuid4())
    content_root_trace = str(uuid.uuid4())
    empty_root = uuid.uuid4().hex[:16]
    other_empty_root = uuid.uuid4().hex[:16]
    content_root = uuid.uuid4().hex[:16]
    ch_seed(
        [
            _span(
                "empty-root",
                empty_root_trace,
                empty_root,
                None,
                project_id,
                org_id,
                window_start + timedelta(hours=2),
            ),
            _span(
                "first-generation",
                empty_root_trace,
                uuid.uuid4().hex[:16],
                empty_root,
                project_id,
                org_id,
                window_start + timedelta(hours=2, seconds=1),
                input="first question",
                output="first answer",
                model="gpt-4o",
            ),
            _span(
                "second-generation",
                empty_root_trace,
                uuid.uuid4().hex[:16],
                empty_root,
                project_id,
                org_id,
                window_start + timedelta(hours=2, seconds=5),
                input="second question",
                output="second answer",
                model="gpt-4o",
            ),
            # A second empty root whose first LLM child differs, so a lookup
            # that returned one payload for every empty root would fail.
            _span(
                "other-empty-root",
                other_empty_root_trace,
                other_empty_root,
                None,
                project_id,
                org_id,
                window_start + timedelta(hours=2, minutes=30),
            ),
            _span(
                "other-generation",
                other_empty_root_trace,
                uuid.uuid4().hex[:16],
                other_empty_root,
                project_id,
                org_id,
                window_start + timedelta(hours=2, minutes=30, seconds=1),
                input="other question",
                output="other answer",
                model="claude-sonnet",
            ),
            _span(
                "content-root",
                content_root_trace,
                content_root,
                None,
                project_id,
                org_id,
                window_start + timedelta(hours=3),
                input="root question",
                output="root answer",
            ),
            _span(
                "generation",
                content_root_trace,
                uuid.uuid4().hex[:16],
                content_root,
                project_id,
                org_id,
                window_start + timedelta(hours=3, seconds=1),
                input="child question",
                output="child answer",
            ),
        ]
    )
    request_start = window_start.replace(tzinfo=None)
    request_end = window_end.replace(tzinfo=None)
    filters = [_time_filter(request_start, request_end)]
    analytics = V2AnalyticsQueryService()
    builder = TraceListQueryBuilderV2(project_id=project_id, filters=filters)
    page = read_bounded_filter_page(
        builder=builder,
        analytics=analytics,
        filters=filters,
        key_field="trace_id",
        page_number=0,
        page_size=30,
        deadline_ms=30_000,
        read_settings=TRACE_LIST_READ_SETTINGS,
    )
    assert {str(row["trace_id"]) for row in page.rows} == {
        empty_root_trace,
        other_empty_root_trace,
        content_root_trace,
    }

    sql, params = builder.build_content_query(
        [str(row["trace_id"]) for row in page.rows],
        root_identities=builder.content_root_identities_for_rows(page.rows),
        include_trace_rollup=True,
    )
    data = analytics.execute_ch_query(sql, params, timeout_ms=30_000).data
    # One content row per requested trace, before keying by trace id hides
    # any duplicate.
    assert sorted(str(row["trace_id"]) for row in data) == sorted(
        [empty_root_trace, other_empty_root_trace, content_root_trace]
    )
    rows = {str(row["trace_id"]): row for row in data}

    empty = rows[empty_root_trace]
    assert (empty["input"], empty["output"]) == ("", "")
    assert empty["trace_rollup_present"] == 1
    assert empty["first_llm_model"] == "gpt-4o"
    assert (empty["first_llm_input"], empty["first_llm_output"]) == (
        "first question",
        "first answer",
    )
    other = rows[other_empty_root_trace]
    assert other["first_llm_model"] == "claude-sonnet"
    assert (other["first_llm_input"], other["first_llm_output"]) == (
        "other question",
        "other answer",
    )
    # A root with its own content does not read child content.
    content = rows[content_root_trace]
    assert (content["input"], content["output"]) == ("root question", "root answer")
    assert (content["first_llm_input"], content["first_llm_output"]) == ("", "")

    misses, local_hits, global_hits = _scalar_subquery_events(project_id)
    # Lower bound: both scalars were computed and counted. A missing log row
    # or a renamed profile event reads as zero and fails here.
    assert misses == WITH_SCALARS
    # Upper bound: the final SELECT no longer resolves the scalars again for
    # each use of the first_llm_content alias.
    resolutions = misses + local_hits + global_hits
    assert WITH_SCALARS <= resolutions <= SCALAR_RESOLUTIONS_AFTER, (
        misses,
        local_hits,
        global_hits,
    )
