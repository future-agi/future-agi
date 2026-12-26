"""Monitor span statements read the newest live version of each span.

``spans`` is a ReplacingMergeTree(_version, is_deleted): until a merge a
re-versioned span has one row per version and a tombstone leaves its older
live row in place. Every monitor statement that counts or averages spans reads
``spans FINAL`` with only version-invariant predicates before the merge, and
judges the live, window, metric and span-attribute predicates on the row FINAL
kept, carried through an ``ARRAY JOIN`` barrier. Pure SQL-string assertions;
the count semantics against real rows are in
``test_monitor_metrics_integration.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from clickhouse_connect.driver.binding import finalize_query

from tracer.models.monitor import MonitorMetricTypeChoices
from tracer.services.clickhouse.query_builders import monitor_metrics as mm
from tracer.services.clickhouse.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilder,
)
from tracer.services.clickhouse.v2.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilderV2,
)
from tracer.services.clickhouse.v2.span_reader import _SORTING_KEY_PARTS

pytestmark = pytest.mark.unit

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
EVAL_CONFIG_ID = "22222222-2222-4222-8222-222222222222"
START = datetime(2026, 8, 1, 10, 17, 5, tzinfo=UTC)
END = datetime(2026, 8, 8, 12, 30, tzinfo=UTC)

SPAN_METRICS = [
    MonitorMetricTypeChoices.COUNT_OF_ERRORS,
    MonitorMetricTypeChoices.ERROR_RATES_FOR_FUNCTION_CALLING,
    MonitorMetricTypeChoices.ERROR_FREE_SESSION_RATES,
    MonitorMetricTypeChoices.SERVICE_PROVIDER_ERROR_RATES,
    MonitorMetricTypeChoices.LLM_API_FAILURE_RATES,
    MonitorMetricTypeChoices.SPAN_RESPONSE_TIME,
    MonitorMetricTypeChoices.LLM_RESPONSE_TIME,
    MonitorMetricTypeChoices.TOKEN_USAGE,
    MonitorMetricTypeChoices.DAILY_TOKENS_SPENT,
    MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT,
    MonitorMetricTypeChoices.DAILY_COST,
]
FAMILIES = ["value", "historical", "time_series"]
BUILDERS = [MonitorMetricsQueryBuilder, MonitorMetricsQueryBuilderV2]

ATTR_FILTER = {
    "observation_type": ["llm"],
    "span_attributes_filters": [
        {
            "column_id": "deployment.environment",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "prod",
            },
        }
    ],
}

FINAL_READ = "FROM spans FINAL"
BARRIER = "ARRAY JOIN [newest_version] AS latest_span"


def _build(builder, family: str, metric_type: str) -> tuple[str, dict]:
    if family == "value":
        return builder.build_metric_value_query(metric_type, START, END)
    if family == "historical":
        return builder.build_historical_stats_query(
            metric_type, START, END, interval_kind="hour"
        )
    return builder.build_time_series_query(metric_type, START, END, 3600)


def _flat(sql: str) -> str:
    return " ".join(sql.split())


def _before_merge(sql: str) -> str:
    """What the FINAL read filters on before its merge: its PREWHERE."""
    return sql.split(FINAL_READ, 1)[1].split(") AS final_spans", 1)[0]


def _newest(sql: str) -> str:
    """The tuple FINAL's newest version is carried out in."""
    after = sql.split("SELECT id, tuple(", 1)[1]
    return _flat(after.split(") AS newest_version", 1)[0])


def _after_barrier(sql: str) -> str:
    return sql.split(BARRIER, 1)[1]


def test_every_version_of_a_span_shares_the_hour_the_scan_is_bounded_by() -> None:
    # The whole-hour scan bounds and the per-partition FINAL rely on it.
    assert "toStartOfHour(start_time)" in _SORTING_KEY_PARTS


@pytest.mark.parametrize("builder_cls", BUILDERS)
@pytest.mark.parametrize("family", FAMILIES)
@pytest.mark.parametrize("metric_type", SPAN_METRICS)
def test_every_span_statement_reads_the_newest_version(
    builder_cls, family: str, metric_type: str
) -> None:
    sql, params = _build(builder_cls(project_id=PROJECT_ID), family, metric_type)
    assert sql.count(FINAL_READ) == 1
    assert sql.count("FROM spans") == 1, "no second span read without a filter"
    assert "argMax" not in sql
    assert "GROUP BY project_id" not in sql
    assert BARRIER in sql
    # Only version-invariant predicates run before the merge, the project first.
    before = _before_merge(sql)
    assert before.lstrip().startswith("PREWHERE project_id = %(project_id)s")
    assert "start_time >= %(final_scan_start_time)s" in before
    assert "start_time < %(final_scan_end_time)s" in before
    assert "created_at >= %(start_time)s - INTERVAL 1 DAY" in before
    assert "is_deleted" not in before
    assert "%(end_time)s" not in before
    assert "WHERE" not in before.replace("PREWHERE", "")
    # Liveness and the exact window judge the newest version, after the barrier.
    after = _after_barrier(sql)
    assert "latest_span.2 = 0" in after
    assert mm._EXACT_WINDOW in after
    assert {"final_scan_start_time", "final_scan_end_time"} <= set(params)


@pytest.mark.parametrize("builder_cls", BUILDERS)
@pytest.mark.parametrize("family", FAMILIES)
def test_error_status_is_judged_on_the_newest_version(builder_cls, family) -> None:
    sql, _ = _build(
        builder_cls(project_id=PROJECT_ID),
        family,
        MonitorMetricTypeChoices.COUNT_OF_ERRORS,
    )
    # Only the newest version's status leaves FINAL; no older one is counted.
    assert "status" not in _before_merge(sql)
    assert _newest(sql) == "start_time, is_deleted, status"
    assert "latest_span.3 AS status" in sql
    assert "status = 'ERROR'" in sql


def test_mutable_metric_predicates_follow_the_barrier() -> None:
    b = MonitorMetricsQueryBuilder(project_id=PROJECT_ID)
    for metric_type, predicate in (
        (MonitorMetricTypeChoices.SERVICE_PROVIDER_ERROR_RATES, "provider != ''"),
        (
            MonitorMetricTypeChoices.ERROR_FREE_SESSION_RATES,
            "trace_session_id IS NOT NULL",
        ),
    ):
        for family in FAMILIES:
            sql, _ = _build(b, family, metric_type)
            assert predicate not in _before_merge(sql)
            assert sql.index(predicate) > sql.index(BARRIER)


@pytest.mark.parametrize("family", FAMILIES)
def test_observation_type_is_a_key_predicate_before_the_merge(family) -> None:
    # observation_type is a sorting-key column: every version shares it, so it
    # may prune the read.
    b = MonitorMetricsQueryBuilder(
        project_id=PROJECT_ID, filters={"observation_type": ["llm"]}
    )
    sql, _ = _build(b, family, MonitorMetricTypeChoices.COUNT_OF_ERRORS)
    assert "observation_type IN %(mf_obs_type)s" in _before_merge(sql)
    assert "cityHash64" not in sql
    sql, params = _build(b, family, MonitorMetricTypeChoices.LLM_API_FAILURE_RATES)
    # The time-series builder binds the type as a parameter; render it first.
    rendered = finalize_query(sql, params)
    assert "observation_type = 'llm'" in _before_merge(rendered)


@pytest.mark.parametrize("builder_cls", BUILDERS)
@pytest.mark.parametrize("family", FAMILIES)
def test_attribute_filter_is_judged_on_the_newest_version(builder_cls, family):
    # The attribute filter never runs before the merge (a newer version that
    # stopped matching would let an older matching one count). It runs as its
    # own non-FINAL scan, keeping its index pruning, and the tuple carries
    # whether the row FINAL kept is one of the matching rows.
    b = builder_cls(project_id=PROJECT_ID, filters=ATTR_FILTER)
    assert b._key_filter_clause == "observation_type IN %(mf_obs_type)s"
    assert b._row_filter_clause.startswith("(")
    sql, params = _build(b, family, MonitorMetricTypeChoices.COUNT_OF_ERRORS)
    rendered = finalize_query(sql, params)
    assert "deployment.environment" not in _before_merge(rendered)
    assert "observation_type IN %(mf_obs_type)s" in _before_merge(sql)
    assert sql.count(FINAL_READ) == 1
    newest = _newest(sql)
    assert newest.startswith(
        "start_time, is_deleted, status, cityHash64(trace_id, id, _version) IN ( "
        "SELECT cityHash64(trace_id, id, _version) FROM spans WHERE "
        "project_id = %(project_id)s"
    )
    assert "observation_type IN %(mf_obs_type)s" in newest
    assert "start_time >= %(final_scan_start_time)s" in newest
    assert "deployment.environment" in _newest(rendered)
    assert "latest_span.4 = 1" in _after_barrier(sql)


def test_eval_membership_reads_the_newest_live_version() -> None:
    b = MonitorMetricsQueryBuilder(
        project_id=PROJECT_ID,
        filters=ATTR_FILTER,
        eval_config_id=EVAL_CONFIG_ID,
        eval_output_type="SCORE",
    )
    for family in FAMILIES:
        sql, params = _build(b, family, MonitorMetricTypeChoices.EVALUATION_METRICS)
        membership = sql.split("INNER JOIN (", 1)[1].split(") AS sp", 1)[0]
        assert FINAL_READ in membership
        assert BARRIER in membership
        assert "latest_span.2 = 0" in membership
        assert "latest_span.3 = 1" in membership
        assert {"final_scan_start_time", "final_scan_end_time"} <= set(params)


@pytest.mark.parametrize("builder_cls", BUILDERS)
@pytest.mark.parametrize("filters", [None, ATTR_FILTER], ids=["plain", "attribute"])
def test_eval_membership_holds_only_spans_the_scanned_evals_name(builder_cls, filters):
    # The join's table is built from the span side, so it is narrowed to the
    # ids of the very eval rows the join scans, before the merge: ``id`` is a
    # sorting-key column. Any other predicate would change what joins.
    assert "id" in _SORTING_KEY_PARTS
    b = builder_cls(
        project_id=PROJECT_ID,
        filters=filters,
        eval_config_id=EVAL_CONFIG_ID,
        eval_output_type="SCORE",
    )
    for family in FAMILIES:
        sql, params = _build(b, family, MonitorMetricTypeChoices.EVALUATION_METRICS)
        before = _flat(_before_merge(sql))
        ids = before.split("AND id IN ( SELECT candidate_eval.observation_span_id ")[1]
        narrowed_by = ids.split("PREWHERE ", 1)[1].split(" )", 1)[0]
        joined = _flat(sql).split("ON eval_scan.observation_span_id = sp.id ", 1)[1]
        scanned_by = joined.split("PREWHERE ", 1)[1].split(" ORDER BY", 1)[0]
        assert narrowed_by == scanned_by.replace("eval_scan.", "candidate_eval.")
        table = _flat(sql).split(" AS eval_scan", 1)[0].rsplit(" ", 1)[1]
        assert ids.startswith(f"FROM {table} AS candidate_eval ")
        assert params["eval_config_id"] == EVAL_CONFIG_ID


def test_final_scan_reads_whole_hours_around_the_window() -> None:
    # Every version of a span shares its key's toStartOfHour(start_time).
    _, params = MonitorMetricsQueryBuilder(
        project_id=PROJECT_ID
    ).build_metric_value_query(MonitorMetricTypeChoices.COUNT_OF_ERRORS, START, END)
    assert params["final_scan_start_time"] == datetime(2026, 8, 1, 10, 0)
    assert params["final_scan_end_time"] == datetime(2026, 8, 8, 13, 0)
    on_the_hour = mm._final_scan_params(
        {
            "start_time": datetime(2026, 8, 1, 10, 0),
            "end_time": datetime(2026, 8, 1, 23, 0),
        }
    )
    assert on_the_hour == {
        "final_scan_start_time": datetime(2026, 8, 1, 10, 0),
        "final_scan_end_time": datetime(2026, 8, 1, 23, 0),
    }
    # The bounds never reach into the next day's partition.
    late = mm._final_scan_params(
        {
            "start_time": datetime(2026, 8, 1, 0, 30),
            "end_time": datetime(2026, 8, 1, 23, 30),
        }
    )
    assert late["final_scan_end_time"] == datetime(2026, 8, 2, 0, 0)


def _every_statement(builder) -> list[str]:
    statements = []
    for metric_type in [
        *SPAN_METRICS,
        MonitorMetricTypeChoices.EVALUATION_METRICS,
        "unknown_metric",
    ]:
        for family in FAMILIES:
            statements.append(_build(builder, family, metric_type)[0])
    return statements


def test_legacy_statements_end_with_the_final_settings() -> None:
    builder = MonitorMetricsQueryBuilder(
        project_id=PROJECT_ID,
        eval_config_id=EVAL_CONFIG_ID,
        eval_output_type="SCORE",
    )
    for sql in _every_statement(builder):
        assert sql.endswith(mm._LIVE_SPANS_SETTINGS)
        assert sql.count("SETTINGS") == 1


def test_v2_statements_merge_their_settings_into_one_clause() -> None:
    builder = MonitorMetricsQueryBuilderV2(
        project_id=PROJECT_ID,
        eval_config_id=EVAL_CONFIG_ID,
        eval_output_type="SCORE",
    )
    for sql in _every_statement(builder):
        assert sql.count("SETTINGS") == 1
        clause = sql.rsplit("SETTINGS", 1)[1]
        assert "do_not_merge_across_partitions_select_final = 1" in clause
        assert "optimize_move_to_prewhere_if_final = 0" in clause
        assert "use_skip_indexes_if_final = 0" in clause
        assert "optimize_aggregation_in_order = 1" in clause


def test_unknown_newest_version_column_is_refused() -> None:
    b = MonitorMetricsQueryBuilder(project_id=PROJECT_ID)
    with pytest.raises(ValueError, match="attrs_string"):
        b._live_spans_source(("attrs_string",))
