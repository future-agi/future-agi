"""
Sweep test: every v2 query builder produces SQL with NO legacy column refs.

Whenever a v1 builder grows a new method that touches `span_attr_*`,
`span_attributes_raw`, `metadata_map`, or `_peerdb_*`, this test fails
unless the corresponding v2 builder either overrides the new method OR
the new method goes through one of the already-overridden ones.

Cheap to run: pure-Python (no DB), exercises each v2 builder's public
build* methods with minimal valid input.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

import pytest

# v2 builders under test
from tracer.services.clickhouse.v2.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.session_list import (
    SessionListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.span_list import (
    SpanListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    TraceListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.voice_call_list import (
    VoiceCallListQueryBuilderV2,
)

PROJECT_ID = "11111111-1111-1111-1111-111111111111"

LEGACY_TOKENS = (
    "_peerdb_is_deleted",
    "_peerdb_version",
    "span_attr_str",
    "span_attr_num",
    "span_attr_bool",
    "span_attributes_raw",
    "resource_attributes_raw",
    "metadata_map",
)
# Pattern matches a legacy token AS A COLUMN REFERENCE — not as an `AS` alias
# name. The rewriter wraps legacy bare JSON columns as
# `toJSONString(v2_col) AS legacy_col` to preserve the result-row key shape
# for downstream Python callers; the legacy name in alias position is
# intentional and SHOULD NOT fail the sweep.
LEGACY_REF_RE = re.compile(
    r"(?<!\bAS\s)"  # not preceded by `AS ` (alias position)
    r"(?<!\b[Aa][Ss]\s)"  # case-insensitive AS
    r"\b(" + "|".join(LEGACY_TOKENS) + r")\b"
    r"(?![A-Za-z0-9_])"
)


def _assert_no_legacy(
    sql: str,
    label: str,
    *,
    allow_legacy_eval_cdc: bool = False,
) -> None:
    """Fail when migrated-span SQL still references a legacy column.

    Evaluation metric queries intentionally join the not-yet-migrated
    ``model_hub_eval_logger`` source.  Its qualified PeerDB CDC columns remain
    valid; the exception is deliberately limited to known eval-table aliases.
    """
    for match in LEGACY_REF_RE.finditer(sql):
        # The regex's lookbehind only checks the IMMEDIATELY preceding 3 chars;
        # also reject any token preceded by `AS <whitespace>+` (any indent).
        tail = sql[max(0, match.start() - 8) : match.start()]
        if tail.rstrip().lower().endswith(" as"):
            continue  # alias position, ignore
        qualified_tail = sql[max(0, match.start() - 32) : match.start()]
        if allow_legacy_eval_cdc and qualified_tail.endswith(
            ("eval_scan.", "latest_eval.", "raw_eval_logger.", "candidate_eval.")
        ):
            continue
        start = max(0, match.start() - 50)
        end = min(len(sql), match.end() + 50)
        raise AssertionError(
            f"{label}: legacy column '{match.group(0)}' referenced in v2 SQL\n"
            f"  context: …{sql[start:end]}…"
        )


# ─── SpanList ────────────────────────────────────────────────────────────────
def _span_list_builder():
    return SpanListQueryBuilderV2(
        project_id=PROJECT_ID,
        page_number=0,
        page_size=10,
        filters=[],
        sort_params=[],
        eval_config_ids=[],
        annotation_label_ids=[],
    )


def test_span_list_v2_build_no_legacy():
    sql, _ = _span_list_builder().build()
    _assert_no_legacy(sql, "SpanList.build")


def test_span_list_v2_count_no_legacy():
    sql, _ = _span_list_builder().build_count_query()
    _assert_no_legacy(sql, "SpanList.build_count_query")


def test_span_list_v2_content_no_legacy():
    sql, _ = _span_list_builder().build_content_query(span_ids=["sp1"])
    _assert_no_legacy(sql, "SpanList.build_content_query")


# ─── TraceList ───────────────────────────────────────────────────────────────
def _trace_list_builder():
    return TraceListQueryBuilderV2(
        project_id=PROJECT_ID,
        page_number=0,
        page_size=10,
        filters=[],
        sort_params=[],
        eval_config_ids=[],
        annotation_label_ids=[],
    )


def test_trace_list_v2_build_no_legacy():
    sql, _ = _trace_list_builder().build()
    _assert_no_legacy(sql, "TraceList.build")


def test_trace_list_v2_count_no_legacy():
    sql, _ = _trace_list_builder().build_count_query()
    _assert_no_legacy(sql, "TraceList.build_count_query")


COUNT_START = datetime(2026, 11, 1, 10, 37)
COUNT_END = datetime(2026, 11, 2, 9, 12)


def _created(op, *bounds):
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": op,
            "filter_value": [bound.isoformat() for bound in bounds],
        },
    }


def _windowed_count(*filters, **options):
    builder = TraceListQueryBuilderV2(
        project_id=PROJECT_ID,
        filters=[_created("between", COUNT_START, COUNT_END), *filters],
    )
    return builder.build_count_query(**options)


def test_trace_list_v2_quick_count_reads_the_part_hours_from_root_spans():
    sql, params = _windowed_count()
    _assert_no_legacy(sql, "TraceList.build_count_query")
    # Whole hours from the rollup, the hours the window starts and ends in
    # from the root spans inside it.
    assert "FROM trace_count_rollup" in sql and "FROM spans" in sql
    assert "toIntervalSecond(3599)" in sql and "INTERVAL 1 HOUR" not in sql
    assert params["project_id"] == PROJECT_ID
    assert (params["start_date"], params["end_date"]) == (COUNT_START, COUNT_END)


def test_trace_list_v2_exact_count_never_reads_the_rollup():
    sql, params = _windowed_count(exact=True)
    assert "trace_count_rollup" not in sql
    assert "uniqExact(trace_id)" in sql and "is_deleted = 0" in sql
    assert (params["start_date"], params["end_date"]) == (COUNT_START, COUNT_END)


def _statements(builder_class, **options):
    """A builder's count and id statements for one window."""
    made = []
    for name in ("build_count_query", "build_id_query"):
        builder = builder_class(
            project_id=PROJECT_ID,
            filters=[_created("between", COUNT_START, COUNT_END)],
        )
        builder.build()
        made.append(getattr(builder, name)(**options))
    return made


@pytest.mark.parametrize(
    "builder_class", [TraceListQueryBuilderV2, SpanListQueryBuilderV2]
)
def test_lists_look_for_deleted_spans_only_when_asked(builder_class):
    for sql, _ in _statements(builder_class):
        assert "is_deleted = 1" not in sql and "argMax" not in sql
    # Asking for nothing is the statement as it was.
    assert _statements(builder_class) == _statements(
        builder_class, exclude_deleted=False
    )


@pytest.mark.parametrize(
    ("builder_class", "roots"),
    [(TraceListQueryBuilderV2, True), (SpanListQueryBuilderV2, False)],
)
def test_count_and_ids_leave_out_unmerged_deletions_the_same_way(builder_class, roots):
    predicates = []
    for sql, params in _statements(builder_class, exclude_deleted=True):
        _assert_no_legacy(sql, f"{builder_class.__name__} exclude_deleted")
        assert "trace_count_rollup" not in sql and "FINAL" not in sql
        assert (params["start_date"], params["end_date"]) == (COUNT_START, COUNT_END)
        # The scan, the emptiness test, and the two lookups by key.
        assert sql.count("is_deleted = 0") == 1
        assert sql.count("is_deleted = 1") == 3
        start = sql.index("AND (\n              (SELECT count()")
        end = sql.index("HAVING argMax(is_deleted, _version) = 0", start)
        predicates.append(sql[start:end])
    count, ids = predicates
    assert count == ids
    # With no tombstone in the window the test is a constant.
    assert "(SELECT count() FROM (SELECT 1 FROM spans" in count
    assert "LIMIT 1)) = 0" in count
    # Every version of a span shares its hour, so each lookup reaches past
    # the window by one.
    assert count.count("%(start_date)s - INTERVAL 1 HOUR") == 4
    assert count.count("%(end_date)s + INTERVAL 1 HOUR") == 4
    # Versions are compared by the whole sort key.
    key = "project_id, observation_type, toStartOfHour(start_time), trace_id, id"
    assert f"GROUP BY {key}, service_name" in count
    # The trace scan names only columns of proj_root_spans; the span scan keeps
    # the newest version, so a span sent again counts once.
    assert ("parent_span_id = ''" in count) is roots
    assert (f"OR ({key}, start_time) IN (" in count) is roots
    assert (f"OR ({key}, service_name, _version) IN (" in count) is not roots


@pytest.mark.parametrize(
    "builder_class", [TraceListQueryBuilderV2, SpanListQueryBuilderV2]
)
def test_the_deleted_span_lookup_reads_every_project_of_a_set(builder_class):
    projects = [PROJECT_ID, "22222222-2222-2222-2222-222222222222"]
    for name in ("build_count_query", "build_id_query"):
        builder = builder_class(
            project_ids=projects,
            filters=[_created("between", COUNT_START, COUNT_END)],
        )
        builder.build()
        sql, params = getattr(builder, name)(exclude_deleted=True)
        # The scan, the three tombstone lookups and the version read.
        assert sql.count("project_id IN %(project_ids)s") == 5
        assert "%(project_id)s" not in sql
        assert params["project_ids"] == tuple(projects)


def test_trace_list_v2_count_applies_a_date_exclusion():
    hole = (COUNT_START + timedelta(hours=3), COUNT_START + timedelta(hours=5))
    sql, params = _windowed_count(_created("not_between", *hole))
    assert "trace_count_rollup" not in sql
    assert "trace_count_time_exclusion_0_start" in params
    assert "%(trace_count_time_exclusion_0_end)s" in sql


def test_trace_list_v2_content_no_legacy():
    builder = _trace_list_builder()
    sql, _ = builder.build_content_query(
        trace_ids=["t1"],
        root_identities=[
            (
                str(builder.project_id),
                "t1",
                "sp1",
                1785542400123456,
                "span",
                "fixture",
                1785542400000000,
                1,
            )
        ],
    )
    _assert_no_legacy(sql, "TraceList.build_content_query")


def test_trace_list_v2_span_attributes_no_legacy():
    sql, _ = _trace_list_builder().build_span_attributes_query(
        trace_ids=["t1"], attribute_keys=["final_status"]
    )
    _assert_no_legacy(sql, "TraceList.build_span_attributes_query")


def test_trace_list_v2_span_count_no_legacy():
    sql, _ = _trace_list_builder().build_span_count_query(trace_ids=["t1"])
    _assert_no_legacy(sql, "TraceList.build_span_count_query")


# ─── SessionList ─────────────────────────────────────────────────────────────
def _session_list_builder():
    return SessionListQueryBuilderV2(
        project_id=PROJECT_ID,
        page_number=0,
        page_size=10,
        filters=[],
        sort_params=[],
        eval_config_ids=[],
        annotation_label_ids=[],
    )


def test_session_list_v2_build_no_legacy():
    sql, _ = _session_list_builder().build()
    _assert_no_legacy(sql, "SessionList.build")


def test_session_list_v2_count_no_legacy():
    sql, _ = _session_list_builder().build_count_query()
    _assert_no_legacy(sql, "SessionList.build_count_query")


# ─── VoiceCallList ───────────────────────────────────────────────────────────
def _voice_call_builder():
    return VoiceCallListQueryBuilderV2(
        project_id=PROJECT_ID,
        page_number=0,
        page_size=10,
        filters=[],
        sort_params=[],
        eval_config_ids=[],
        annotation_label_ids=[],
    )


def test_voice_call_list_v2_build_no_legacy():
    sql, _ = _voice_call_builder().build()
    _assert_no_legacy(sql, "VoiceCallList.build")


def test_voice_call_list_v2_count_no_legacy():
    sql, _ = _voice_call_builder().build_count_query()
    _assert_no_legacy(sql, "VoiceCallList.build_count_query")


def test_voice_call_list_v2_content_no_legacy():
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryReadState,
        pinned_read_state,
    )

    root_identity = (
        PROJECT_ID,
        "trace-1",
        "sp1",
        1_785_369_600_123_456,
        "conversation",
        "svc",
        1_785_369_600_000_000,
        2,
    )
    # The dev statement, built with no read-state probe (no database here).
    with pinned_read_state(TrajectoryReadState.NOT_READY):
        sql, params = _voice_call_builder().build_content_query(
            span_ids=["sp1"], root_identities=[root_identity]
        )
    assert "FROM spans" in sql
    assert params["content_root_identities"] == (root_identity,)
    _assert_no_legacy(sql, "VoiceCallList.build_content_query")


# ─── MonitorMetrics ──────────────────────────────────────────────────────────
_MONITOR_ATTR_FILTER = {
    "span_attributes_filters": [
        {
            "column_id": "my.attr",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": "x",
            },
        }
    ]
}
_MONITOR_METRIC_TYPES = [
    "count_of_errors",
    "error_rates_for_function_calling",
    "error_free_session_rates",
    "service_provider_error_rates",
    "llm_api_failure_rates",
    "span_response_time",
    "llm_response_time",
    "token_usage",
    "daily_tokens_spent",
    "monthly_tokens_spent",
    "evaluation_metrics",
]


def _monitor_builder():
    return MonitorMetricsQueryBuilderV2(
        project_id=PROJECT_ID,
        filters=_MONITOR_ATTR_FILTER,
        eval_config_id="22222222-2222-2222-2222-222222222222",
        eval_output_type="SCORE",
    )


@pytest.mark.parametrize("metric_type", _MONITOR_METRIC_TYPES)
def test_monitor_metrics_v2_value_no_legacy(metric_type):
    from datetime import datetime

    sql, _ = _monitor_builder().build_metric_value_query(
        metric_type, datetime(2026, 8, 1), datetime(2026, 8, 8)
    )
    _assert_no_legacy(
        sql,
        f"MonitorMetrics.value[{metric_type}]",
        allow_legacy_eval_cdc=metric_type == "evaluation_metrics",
    )
    assert "SETTINGS" in sql, f"v2 settings missing on value[{metric_type}]"


@pytest.mark.parametrize("metric_type", _MONITOR_METRIC_TYPES)
def test_monitor_metrics_v2_historical_no_legacy(metric_type):
    from datetime import datetime

    sql, _ = _monitor_builder().build_historical_stats_query(
        metric_type, datetime(2026, 8, 1), datetime(2026, 8, 8), interval_kind="hour"
    )
    _assert_no_legacy(
        sql,
        f"MonitorMetrics.historical[{metric_type}]",
        allow_legacy_eval_cdc=metric_type == "evaluation_metrics",
    )
    assert "SETTINGS" in sql, f"v2 settings missing on historical[{metric_type}]"


@pytest.mark.parametrize("metric_type", _MONITOR_METRIC_TYPES)
def test_monitor_metrics_v2_time_series_no_legacy(metric_type):
    from datetime import datetime

    sql, _ = _monitor_builder().build_time_series_query(
        metric_type, datetime(2026, 8, 1), datetime(2026, 8, 8), 3600
    )
    _assert_no_legacy(
        sql,
        f"MonitorMetrics.time_series[{metric_type}]",
        allow_legacy_eval_cdc=metric_type == "evaluation_metrics",
    )
    assert "SETTINGS" in sql, f"v2 settings missing on time_series[{metric_type}]"
