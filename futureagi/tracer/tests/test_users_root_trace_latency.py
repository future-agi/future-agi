"""Regression tests for TH-16809: Users root-trace latency and active-day/error counts."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID

import pytest

from tracer.queries.end_users import _aggregate_span_metrics, _row_for_end_user
from tracer.services.clickhouse import exact_graph_reads
from tracer.services.clickhouse.v2.query_builders.user_list import (
    UserListQueryBuilderV2,
)
from tracer.services.users_list_manager import UsersListManager
from tracer.tests.test_relational_filter_native import (
    _drop_legacy_ch_spans_mvs,  # noqa: F401
    _ensure_test_score_tenant_column,  # noqa: F401
    offline_only,  # noqa: F401
)
from tracer.tests.test_span_physical_identity_latest import (
    PROJECT,
    START,
    engine,  # noqa: F401
    time_filter,
)
from tracer.tests.test_users_physical_latest_native import (
    END,
    WINDOW,
    uid,
    users_builder,
    users_engine,  # noqa: F401
)


@pytest.mark.unit
def test_requested_page_metric_query_computes_per_trace_root_latency_without_rounding():
    queries = users_builder().build_requested_page_metric_queries(
        [uid(10)],
        {"avg_trace_latency", "num_active_days", "num_traces_with_errors"},
    )
    assert len(queries) == 1
    sql, _params, fields = queries[0]
    assert fields == (
        "avg_trace_latency",
        "num_active_days",
        "num_traces_with_errors",
    )
    assert "argMax(tuple(latency_ms), _version).1 AS latest_latency_ms" in sql
    assert (
        "argMax(tuple(parent_span_id), _version).1 AS latest_parent_span_id" in sql
    )
    assert "ifNull(latest_parent_span_id, '') = ''" in sql
    assert "GROUP BY end_user_id, trace_id" in sql
    assert "avgIf(trace_latency, isNotNull(trace_latency)) AS avg_trace_latency" in sql
    assert "uniqExactMerge(trace_active_days) AS num_active_days" in sql
    assert "countIf(trace_has_error = 1) AS num_traces_with_errors" in sql
    assert "round(" not in sql


@pytest.mark.unit
def test_page_metrics_and_candidate_first_compute_per_trace_root_latency():
    builder = users_builder(end_user_id=uid(10))
    page_sql, _ = builder.build_page_metrics_query([uid(10)])
    combined_sql, _ = builder.build()
    for sql in (page_sql, combined_sql):
        assert (
            "argMax(tuple(parent_span_id), _version).1 AS latest_parent_span_id"
            in sql
        )
        assert "GROUP BY end_user_id, trace_id" in sql
        assert "ifNull(parent_span_id, '') = ''" in sql
        assert "round(avgIf(trace_latency, isNotNull(trace_latency)), 2)" in sql


@pytest.mark.unit
def test_user_aggregate_source_computes_canonical_root_latency():
    sql, _params, _needs_eval = exact_graph_reads._user_aggregate_source_sql(
        project_id=PROJECT,
        filters=[],
        start_date=WINDOW,
        end_date=END,
        include_trace_ids=False,
        all_snapshot_users=True,
    )
    assert "is_canonical_root_latency" in sql
    assert "PARTITION BY" in sql
    assert "avgIf(" in sql
    assert "is_canonical_root_latency = 1" in sql


@pytest.mark.unit
def test_users_list_manager_hydrates_projected_active_days_and_error_counts():
    user_id = uid(10)
    manager = UsersListManager(
        organization_id=PROJECT,
        allowed_project_ids=[PROJECT],
        project_id=PROJECT,
        requested_columns=[
            "user_id",
            "avg_trace_latency",
            "num_active_days",
            "num_traces_with_errors",
        ],
    )
    assert manager.metric_keys == frozenset(
        {"avg_trace_latency", "num_active_days", "num_traces_with_errors"}
    )
    row = {
        "end_user_id": user_id,
        "avg_trace_latency": 0,
        "num_active_days": 0,
        "num_traces_with_errors": 0,
    }
    manager._apply_page_metrics(
        [row],
        {
            user_id: {
                "avg_trace_latency": 1624.544,
                "num_active_days": 2,
                "num_traces_with_errors": 1,
            }
        },
    )
    assert row["avg_trace_latency"] == 1624.54
    assert row["num_active_days"] == 2
    assert row["num_traces_with_errors"] == 1


@pytest.mark.unit
def test_pg_fallback_averages_canonical_root_trace_latency():
    user_uuid = UUID(uid(10))
    end_user = SimpleNamespace(
        id=user_uuid,
        user_id="user-alice",
        created_at=START,
        project_id=UUID(PROJECT),
        user_id_type="custom",
        user_id_hash=None,
    )
    day_one = datetime(2026, 12, 28, 23, 59, 59, tzinfo=UTC)
    day_two = datetime(2026, 12, 29, 0, 0, 5, tzinfo=UTC)
    span_rows = [
        # Trace 1: root 1500ms + fast child 50ms + second later root 200ms.
        {
            "id": "r1",
            "parent_span_id": None,
            "end_user_id": user_uuid,
            "trace_id": "t1",
            "trace__session_id": None,
            "observation_type": "agent",
            "status": "OK",
            "start_time": day_one,
            "end_time": day_one + timedelta(milliseconds=1500),
            "latency_ms": 1500,
            "cost": 0.0,
            "total_tokens": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
        },
        {
            "id": "r1-late",
            "parent_span_id": "",
            "end_user_id": user_uuid,
            "trace_id": "t1",
            "trace__session_id": None,
            "observation_type": "agent",
            "status": "OK",
            "start_time": day_one + timedelta(milliseconds=10),
            "end_time": day_one + timedelta(milliseconds=210),
            "latency_ms": 200,
            "cost": 0.0,
            "total_tokens": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
        },
        {
            "id": "c1",
            "parent_span_id": "r1",
            "end_user_id": user_uuid,
            "trace_id": "t1",
            "trace__session_id": None,
            "observation_type": "tool",
            "status": "ERROR",
            "start_time": day_two,
            "end_time": day_two + timedelta(milliseconds=50),
            "latency_ms": 50,
            "cost": 0.0,
            "total_tokens": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
        },
        # Trace 2: root 1750ms + fast child 100ms.
        {
            "id": "r2",
            "parent_span_id": "",
            "end_user_id": user_uuid,
            "trace_id": "t2",
            "trace__session_id": None,
            "observation_type": "agent",
            "status": "OK",
            "start_time": day_two,
            "end_time": day_two + timedelta(milliseconds=1750),
            "latency_ms": 1750,
            "cost": 0.0,
            "total_tokens": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
        },
        {
            "id": "c2",
            "parent_span_id": "r2",
            "end_user_id": user_uuid,
            "trace_id": "t2",
            "trace__session_id": None,
            "observation_type": "llm",
            "status": "OK",
            "start_time": day_two + timedelta(milliseconds=5),
            "end_time": day_two + timedelta(milliseconds=105),
            "latency_ms": 100,
            "cost": 0.0,
            "total_tokens": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
        },
        # Trace 3: child-only (no root span) should not skew the root average.
        {
            "id": "c3",
            "parent_span_id": "external-root",
            "end_user_id": user_uuid,
            "trace_id": "t3",
            "trace__session_id": None,
            "observation_type": "tool",
            "status": "OK",
            "start_time": day_two,
            "end_time": day_two + timedelta(milliseconds=25),
            "latency_ms": 25,
            "cost": 0.0,
            "total_tokens": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
        },
    ]
    spans_queryset = MagicMock()
    spans_queryset.values.return_value = span_rows

    metrics_by_user = _aggregate_span_metrics(spans_queryset)
    row = _row_for_end_user(end_user, metrics_by_user)

    assert row["avg_trace_latency"] == 1625.0
    assert row["num_active_days"] == 2
    assert row["num_traces_with_errors"] == 1
    assert row["num_llm_calls"] == 1


@pytest.mark.unit
@pytest.mark.integration
def test_users_avg_trace_latency_uses_root_spans_across_all_ch_paths(users_engine):
    execute, insert = users_engine
    execute("ALTER TABLE spans ADD COLUMN trace_session_id Nullable(UUID)")
    execute("""CREATE TABLE trace_session_id_remap (
        old_id UUID, new_id UUID, version DateTime64(6, 'UTC')
    ) ENGINE=ReplacingMergeTree(version) ORDER BY old_id""")

    window_start = START
    window_end = START + timedelta(days=2)
    day_one = START + timedelta(minutes=20)
    day_two = START + timedelta(days=1, minutes=20)

    # User 10: two multi-span traces across two UTC days, one child ERROR,
    # one guardrail, two LLM calls. All-span mean would be 360.91 ms; true
    # per-trace root mean is (1500 + 1750) / 2 = 1625.0 ms.
    insert(
        id="t1-root",
        trace_id="t1",
        end_user_id=uid(10),
        parent_span_id="",
        observation_type="agent",
        status="OK",
        start_time=day_one,
        end_time=(day_one + timedelta(milliseconds=1500)).isoformat(" "),
        latency_ms=1500,
    )
    for child_index, (child_latency, observation_type, span_status) in enumerate(
        [
            (100, "retriever", "OK"),
            (120, "tool", "ERROR"),
            (80, "guardrail", "OK"),
            (50, "llm", "OK"),
        ]
    ):
        insert(
            id=f"t1-child-{child_index}",
            trace_id="t1",
            end_user_id=uid(10),
            parent_span_id="t1-root",
            observation_type=observation_type,
            status=span_status,
            start_time=day_one + timedelta(milliseconds=10 + child_index),
            end_time=(
                day_one + timedelta(milliseconds=10 + child_index + child_latency)
            ).isoformat(" "),
            latency_ms=child_latency,
        )

    insert(
        id="t2-root",
        trace_id="t2",
        end_user_id=uid(10),
        parent_span_id=None,
        observation_type="agent",
        status="OK",
        start_time=day_two,
        end_time=(day_two + timedelta(milliseconds=1750)).isoformat(" "),
        latency_ms=1750,
    )
    for child_index, (child_latency, observation_type) in enumerate(
        [
            (90, "retriever"),
            (110, "tool"),
            (60, "tool"),
            (70, "chain"),
            (40, "llm"),
        ]
    ):
        insert(
            id=f"t2-child-{child_index}",
            trace_id="t2",
            end_user_id=uid(10),
            parent_span_id="t2-root",
            observation_type=observation_type,
            status="OK",
            start_time=day_two + timedelta(milliseconds=10 + child_index),
            end_time=(
                day_two + timedelta(milliseconds=10 + child_index + child_latency)
            ).isoformat(" "),
            latency_ms=child_latency,
        )

    # User 20: multiple root spans in one trace (earliest wins) + child span.
    insert(
        id="u20-r1",
        trace_id="t-multi-root",
        end_user_id=uid(20),
        parent_span_id="",
        start_time=day_one,
        end_time=(day_one + timedelta(milliseconds=1000)).isoformat(" "),
        latency_ms=1000,
    )
    insert(
        id="u20-r2",
        trace_id="t-multi-root",
        end_user_id=uid(20),
        parent_span_id="",
        start_time=day_one + timedelta(seconds=1),
        end_time=(day_one + timedelta(milliseconds=1200)).isoformat(" "),
        latency_ms=200,
    )
    insert(
        id="u20-c1",
        trace_id="t-multi-root",
        end_user_id=uid(20),
        parent_span_id="u20-r1",
        start_time=day_one + timedelta(milliseconds=5),
        end_time=(day_one + timedelta(milliseconds=55)).isoformat(" "),
        latency_ms=50,
    )

    # User 30: earlier span demoted from root to child in v2 must be excluded.
    insert(
        id="u30-root",
        trace_id="t-parent-fix",
        end_user_id=uid(30),
        parent_span_id="",
        start_time=day_one,
        end_time=(day_one + timedelta(milliseconds=800)).isoformat(" "),
        latency_ms=800,
    )
    insert(
        id="u30-demoted",
        trace_id="t-parent-fix",
        end_user_id=uid(30),
        parent_span_id="",
        start_time=day_one - timedelta(milliseconds=1),
        end_time=(day_one + timedelta(milliseconds=49)).isoformat(" "),
        latency_ms=50,
        _version=1,
    )
    insert(
        id="u30-demoted",
        trace_id="t-parent-fix",
        end_user_id=uid(30),
        parent_span_id="u30-root",
        start_time=day_one - timedelta(milliseconds=1),
        end_time=(day_one + timedelta(milliseconds=49)).isoformat(" "),
        latency_ms=50,
        _version=2,
    )

    # User 60: child-only (no root spans) must return NULL/0, never NaN.
    insert(
        id="u60-child",
        trace_id="t-rootless",
        end_user_id=uid(60),
        parent_span_id="external-parent",
        start_time=day_one,
        end_time=(day_one + timedelta(milliseconds=40)).isoformat(" "),
        latency_ms=40,
    )

    # User 70: root latency cleared to NULL in v2 must NOT fall back to child.
    insert(
        id="u70-root",
        trace_id="t-null-root",
        end_user_id=uid(70),
        parent_span_id="",
        start_time=day_one,
        end_time=(day_one + timedelta(milliseconds=500)).isoformat(" "),
        latency_ms=500,
        _version=1,
    )
    insert(
        id="u70-root",
        trace_id="t-null-root",
        end_user_id=uid(70),
        parent_span_id="",
        start_time=day_one,
        end_time=(day_one + timedelta(milliseconds=500)).isoformat(" "),
        latency_ms=None,
        _version=2,
    )
    insert(
        id="u70-child",
        trace_id="t-null-root",
        end_user_id=uid(70),
        parent_span_id="u70-root",
        start_time=day_one + timedelta(milliseconds=5),
        end_time=(day_one + timedelta(milliseconds=55)).isoformat(" "),
        latency_ms=50,
    )

    date_filter = [time_filter(window_start, window_end)]
    builder = UserListQueryBuilderV2(
        organization_id=PROJECT,
        project_id=PROJECT,
        filters=date_filter,
    )
    target_ids = [uid(10), uid(20), uid(30), uid(60), uid(70)]
    requested_fields = {
        "avg_trace_latency",
        "num_llm_calls",
        "num_guardrails_triggered",
        "num_active_days",
        "num_traces_with_errors",
    }

    # 1) build_requested_page_metric_queries (UI /tracer/users/ path)
    requested_metrics: dict[str, dict] = {}
    for sql, params, _fields in builder.build_requested_page_metric_queries(
        target_ids, requested_fields
    ):
        for row in execute(sql, params):
            requested_metrics.setdefault(row["end_user_id"], {}).update(row)

    assert requested_metrics[uid(10)]["avg_trace_latency"] == pytest.approx(1625.0)
    assert requested_metrics[uid(10)]["num_active_days"] == 2
    assert requested_metrics[uid(10)]["num_traces_with_errors"] == 1
    assert requested_metrics[uid(10)]["num_llm_calls"] == 2
    assert requested_metrics[uid(10)]["num_guardrails_triggered"] == 1
    assert requested_metrics[uid(20)]["avg_trace_latency"] == pytest.approx(1000.0)
    assert requested_metrics[uid(30)]["avg_trace_latency"] == pytest.approx(800.0)
    assert requested_metrics[uid(60)]["avg_trace_latency"] is None
    assert requested_metrics[uid(70)]["avg_trace_latency"] is None

    # 2) build_page_metrics_query
    page_sql, page_params = builder.build_page_metrics_query(target_ids)
    page_metrics = {
        str(row["end_user_id"]): row for row in execute(page_sql, page_params)
    }
    assert page_metrics[uid(10)]["avg_trace_latency"] == pytest.approx(1625.0)
    assert page_metrics[uid(10)]["num_active_days"] == 2
    assert page_metrics[uid(10)]["num_traces_with_errors"] == 1
    assert page_metrics[uid(10)]["num_llm_calls"] == 2
    assert page_metrics[uid(10)]["num_guardrails_triggered"] == 1
    assert page_metrics[uid(20)]["avg_trace_latency"] == pytest.approx(1000.0)
    assert page_metrics[uid(30)]["avg_trace_latency"] == pytest.approx(800.0)
    assert page_metrics[uid(60)]["avg_trace_latency"] == 0
    assert page_metrics[uid(70)]["avg_trace_latency"] == 0

    # 3) _build_candidate_first (get_user_metrics / detail cards path)
    detail_builder = UserListQueryBuilderV2(
        organization_id=PROJECT,
        project_id=PROJECT,
        end_user_id=uid(10),
        filters=date_filter,
    )
    detail_sql, detail_params = detail_builder.build()
    detail_rows = execute(detail_sql, detail_params)
    assert len(detail_rows) == 1
    assert detail_rows[0]["avg_trace_latency"] == pytest.approx(1625.0)
    assert detail_rows[0]["num_active_days"] == 2
    assert detail_rows[0]["num_traces_with_errors"] == 1

    # 4) exact_graph_reads._user_aggregate_source_sql (filter/graph parity)
    aggregate_sql, aggregate_params, _ = exact_graph_reads._user_aggregate_source_sql(
        project_id=PROJECT,
        filters=[],
        start_date=window_start,
        end_date=window_end,
        include_trace_ids=False,
        all_snapshot_users=True,
    )
    aggregate_metrics = {
        str(row["end_user_id"]): row
        for row in execute(aggregate_sql, aggregate_params)
    }
    assert aggregate_metrics[uid(10)]["avg_trace_latency"] == pytest.approx(1625.0)
    assert aggregate_metrics[uid(10)]["num_active_days"] == 2
    assert aggregate_metrics[uid(10)]["num_traces_with_errors"] == 1
    assert aggregate_metrics[uid(20)]["avg_trace_latency"] == pytest.approx(1000.0)
    assert aggregate_metrics[uid(30)]["avg_trace_latency"] == pytest.approx(800.0)
    assert aggregate_metrics[uid(60)]["avg_trace_latency"] == 0
    assert aggregate_metrics[uid(70)]["avg_trace_latency"] == 0

    # 5) UsersListManager._apply_page_metrics handles None safely as 0 (never NaN)
    manager = UsersListManager(
        organization_id=PROJECT,
        allowed_project_ids=[PROJECT],
        project_id=PROJECT,
        requested_columns=list(requested_fields),
    )
    rows = [{"end_user_id": user_id} for user_id in target_ids]
    manager._apply_page_metrics(rows, requested_metrics)
    rows_by_user = {row["end_user_id"]: row for row in rows}
    assert rows_by_user[uid(10)]["avg_trace_latency"] == 1625.0
    assert rows_by_user[uid(60)]["avg_trace_latency"] == 0
    assert rows_by_user[uid(70)]["avg_trace_latency"] == 0
