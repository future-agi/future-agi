"""Integration tests: seed real rows into ClickHouse and assert the metric
VALUES the monitor path computes (and one true end-to-end alert firing).

Unlike the SQL-string tests (which assert query shape) these prove the queries
compute the RIGHT number against real data. Each test uses a fresh project_id so
rows are isolated; the test ClickHouse is ephemeral so no cleanup is needed
(the spans table has projections, which block DELETE anyway).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from tracer.models.monitor import MonitorMetricTypeChoices
from tracer.services.clickhouse.client import get_clickhouse_client
from tracer.services.clickhouse.eval_logger_table import eval_logger_source
from tracer.services.clickhouse.query_builders.monitor_metrics import (
    ZERO_ON_EMPTY_VALUE_METRICS,
)
from tracer.services.clickhouse.v2.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilderV2,
)
from tracer.utils.monitor import (
    _get_historical_stats,
    _get_metric_value,
    _metric_window_duration,
)
from tracer.utils.monitor_anomaly import (
    ROLLING_BUCKET_SECONDS,
    aligned_history_window,
    full_period_values,
)

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("ch_eval_logger_table")]

# Whole-second, tz-naive: CH DateTime64 and the builder's _parse_dt both want naive.
NOW = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
WINDOW_START = NOW - timedelta(minutes=30)
WINDOW_END = NOW + timedelta(minutes=1)

_SPAN_COLS = [
    "id",
    "trace_id",
    "project_id",
    "name",
    "observation_type",
    "status",
    "start_time",
    "created_at",
    "total_tokens",
    "cost",
    "latency_ms",
    "is_deleted",
    "trace_session_id",
    "provider",
    "attrs_string",
]


@pytest.fixture
def ch():
    return get_clickhouse_client()


@pytest.fixture
def project_id() -> str:
    return str(uuid.uuid4())


@pytest.fixture
def unmerged_spans(ch):
    """Hold off background merges of ``spans`` while a test reads the
    versions it seeded, so they stay separate parts until the builder runs."""
    ch.execute("SYSTEM STOP MERGES spans")
    try:
        yield
    finally:
        ch.execute("SYSTEM START MERGES spans")


def _span(project_id: str, **kw: Any) -> dict[str, Any]:
    row = {
        "id": str(uuid.uuid4()),
        "trace_id": str(uuid.uuid4()),
        "project_id": project_id,
        "name": "s",
        "observation_type": "llm",
        "status": "OK",
        "start_time": NOW,
        "created_at": NOW,
        "total_tokens": 0,
        "cost": 0.0,
        "latency_ms": 0,
        "is_deleted": 0,
        "trace_session_id": None,
        "provider": "",
        "attrs_string": {},
    }
    row.update(kw)
    return row


def _seed_spans(ch, rows: list[dict[str, Any]]) -> None:
    ch.execute(
        "INSERT INTO spans ({}) VALUES".format(",".join(_SPAN_COLS)),
        [{c: r[c] for c in _SPAN_COLS} for r in rows],
    )


def _seed_versions(ch, rows: list[dict[str, Any]]) -> None:
    """Insert physical span versions with explicit ``_version``s, unmerged.

    One INSERT per version number, each with ``optimize_on_insert = 0``: the
    server default (1) replaces the versions of a span that arrive in one
    block at insert time, and a test would then pass on a read that counts
    every physical row. The physical rows are counted after the inserts, so a
    test cannot pass on a table that already holds only the newest versions.
    """
    cols = [*_SPAN_COLS, "_version"]
    insert = "INSERT INTO spans ({}) VALUES".format(",".join(cols))
    for version in sorted({r["_version"] for r in rows}):
        ch.execute(
            insert,
            [{c: r[c] for c in cols} for r in rows if r["_version"] == version],
            settings={"optimize_on_insert": 0},
        )
    project_ids = sorted({r["project_id"] for r in rows})
    assert len(project_ids) == 1
    [(physical, spans)] = ch.execute(
        "SELECT count(), uniqExact(id) FROM spans WHERE project_id = %(project_id)s",
        {"project_id": project_ids[0]},
    )
    assert physical == len(rows), "versions were replaced before the read"
    assert physical > spans


def _versions(span: dict[str, Any], *changes: dict[str, Any]) -> list[dict[str, Any]]:
    """``span`` as version 1, then one newer version per ``changes`` entry."""
    rows = [{**span, "_version": 1}]
    for number, change in enumerate(changes, start=2):
        rows.append({**rows[-1], **change, "_version": number})
    return rows


def _seed_evals(ch, config_id: str, evals: list[dict[str, Any]]) -> None:
    table, _ = eval_logger_source()
    # id is part of the ReplacingMergeTree sort key — must be unique per row or
    # FINAL collapses distinct evals of the same config.
    # Shape-intersection columns only: the legacy prod table has ``deleted``,
    # v2 has ``is_deleted`` — both DEFAULT to not-deleted, so neither is
    # seeded (keeps the insert valid on a fresh CH for either shape).
    cols = [
        "id",
        "custom_eval_config_id",
        "observation_span_id",
        "trace_session_id",
        "target_type",
        "output_float",
        "output_bool",
        "output_str_list",
        "created_at",
    ]
    rows = []
    for ev in evals:
        # A session result names its session and no span.
        session_id = ev.get("session_id")
        target_type = "session" if session_id else ev.get("target_type", "span")
        rows.append(
            {
                "id": str(uuid.uuid4()),
                "custom_eval_config_id": config_id,
                "observation_span_id": None if session_id else ev["span_id"],
                "trace_session_id": session_id,
                "target_type": target_type,
                "output_float": ev.get("output_float"),
                "output_bool": ev.get("output_bool"),
                "output_str_list": ev.get("output_str_list", "[]"),
                "created_at": ev.get("created_at", NOW),
            }
        )
    ch.execute("INSERT INTO {} ({}) VALUES".format(table, ",".join(cols)), rows)


def _monitor(project_id: str, metric_type: str, **kw: Any) -> SimpleNamespace:
    base = {
        "id": uuid.uuid4(),
        "metric_type": metric_type,
        "project_id": project_id,
        "filters": None,
        "metric": None,
        "threshold_metric_value": None,
        "alert_frequency": 60,
    }
    base.update(kw)
    return SimpleNamespace(**base)


def _value(project_id: str, metric_type: str, **kw: Any) -> float | None:
    return _get_metric_value(
        _monitor(project_id, metric_type, **kw), WINDOW_START, WINDOW_END
    )


# --- Scalar metric values -----------------------------------------------------


def test_count_of_errors_value(ch, project_id):
    _seed_spans(ch, [_span(project_id, status=s) for s in ["ERROR", "ERROR", "OK"]])
    assert _value(project_id, MonitorMetricTypeChoices.COUNT_OF_ERRORS) == 2


def test_span_response_time_avg(ch, project_id):
    _seed_spans(ch, [_span(project_id, latency_ms=lm) for lm in [100, 200, 300]])
    assert _value(project_id, MonitorMetricTypeChoices.SPAN_RESPONSE_TIME) == 200.0


def test_llm_response_time_only_counts_llm(ch, project_id):
    _seed_spans(
        ch,
        [
            _span(project_id, observation_type="llm", latency_ms=100),
            _span(project_id, observation_type="llm", latency_ms=200),
            _span(project_id, observation_type="tool", latency_ms=9999),
        ],
    )
    assert _value(project_id, MonitorMetricTypeChoices.LLM_RESPONSE_TIME) == 150.0


def test_token_usage_sum(ch, project_id):
    _seed_spans(ch, [_span(project_id, total_tokens=t) for t in [10, 20, 30]])
    assert _value(project_id, MonitorMetricTypeChoices.TOKEN_USAGE) == 60


def test_token_usage_empty_window_is_none(ch, project_id):
    # No spans at all -> None (no-data), which the evaluator skips (no false alert).
    assert _value(project_id, MonitorMetricTypeChoices.TOKEN_USAGE) is None


def test_token_usage_all_zero_tokens_is_none(ch, project_id):
    # Traffic but zero tokens (v2 non-Nullable) -> None, not 0.
    _seed_spans(ch, [_span(project_id, total_tokens=0) for _ in range(3)])
    assert _value(project_id, MonitorMetricTypeChoices.TOKEN_USAGE) is None


def test_error_rates_for_function_calling(ch, project_id):
    # tool spans: 1 error of 4 -> 0.25; llm span ignored.
    _seed_spans(
        ch,
        [
            _span(project_id, observation_type="tool", status=s)
            for s in ["ERROR", "OK", "OK", "OK"]
        ]
        + [_span(project_id, observation_type="llm", status="ERROR")],
    )
    assert (
        _value(project_id, MonitorMetricTypeChoices.ERROR_RATES_FOR_FUNCTION_CALLING)
        == 0.25
    )


def test_llm_api_failure_rates(ch, project_id):
    _seed_spans(
        ch,
        [
            _span(project_id, observation_type="llm", status=s)
            for s in ["ERROR", "ERROR", "ERROR", "OK", "OK"]
        ],
    )
    assert _value(project_id, MonitorMetricTypeChoices.LLM_API_FAILURE_RATES) == 0.6


def test_service_provider_error_rate(ch, project_id):
    # provider p1 has an error, p2 does not -> share with errors = 1/2.
    _seed_spans(
        ch,
        [
            _span(project_id, provider="p1", status="ERROR"),
            _span(project_id, provider="p1", status="OK"),
            _span(project_id, provider="p2", status="OK"),
        ],
    )
    assert (
        _value(project_id, MonitorMetricTypeChoices.SERVICE_PROVIDER_ERROR_RATES) == 0.5
    )


def test_service_provider_rate_follows_the_saved_meaning(ch, project_id):
    # p1 had an error, p2 and p3 did not. A monitor read in the current meaning
    # gets the share with errors (1/3); one still marked "earlier" (saved before
    # the threshold update and not converted) the share with none (2/3).
    _seed_spans(
        ch,
        [
            _span(project_id, provider="p1", status="ERROR"),
            _span(project_id, provider="p2", status="OK"),
            _span(project_id, provider="p3", status="OK"),
        ],
    )
    provider = MonitorMetricTypeChoices.SERVICE_PROVIDER_ERROR_RATES
    assert _value(project_id, provider, threshold_rule="current") == pytest.approx(
        1 / 3
    )
    assert _value(project_id, provider, threshold_rule="earlier") == pytest.approx(
        2 / 3
    )


def test_error_free_session_rates(ch, project_id):
    s1, s2 = str(uuid.uuid4()), str(uuid.uuid4())
    _seed_spans(
        ch,
        [
            _span(project_id, trace_session_id=s1, status="ERROR"),
            _span(project_id, trace_session_id=s1, status="OK"),
            _span(project_id, trace_session_id=s2, status="OK"),
        ],
    )
    # session s1 has an error, s2 does not -> 1/2 error-free.
    assert _value(project_id, MonitorMetricTypeChoices.ERROR_FREE_SESSION_RATES) == 0.5


def test_error_free_session_rates_dedups_remap_aliases(ch, project_id):
    # Two aliases of one logical session (cross-cutover straddler) must count
    # as ONE session via the trace_session_id_remap survivor map — not two.
    old_id, new_id, other = (str(uuid.uuid4()) for _ in range(3))
    ch.execute(
        "INSERT INTO trace_session_id_remap (old_id, new_id, version) VALUES",
        [{"old_id": old_id, "new_id": new_id, "version": 1}],
    )
    _seed_spans(
        ch,
        [
            _span(project_id, trace_session_id=old_id, status="ERROR"),
            _span(project_id, trace_session_id=new_id, status="OK"),
            _span(project_id, trace_session_id=other, status="OK"),
        ],
    )
    # Straddler resolves to one session (carrying the error) + one clean
    # session -> 1/2 error-free. Without dedup this would read 2/3.
    assert _value(project_id, MonitorMetricTypeChoices.ERROR_FREE_SESSION_RATES) == 0.5


# --- Filters ------------------------------------------------------------------


def test_entity_scoping_filter_is_ignored(ch, project_id):
    # session_id is not a valid monitor filter — it must be dropped, so the
    # metric counts every matching span regardless of the stray key.
    s1, s2 = str(uuid.uuid4()), str(uuid.uuid4())
    _seed_spans(
        ch,
        [_span(project_id, trace_session_id=s1, status="ERROR") for _ in range(2)]
        + [_span(project_id, trace_session_id=s2, status="ERROR") for _ in range(5)],
    )
    assert (
        _value(
            project_id,
            MonitorMetricTypeChoices.COUNT_OF_ERRORS,
            filters={"session_id": [s1]},
        )
        == 7
    )


def test_observation_type_filter(ch, project_id):
    _seed_spans(
        ch,
        [_span(project_id, observation_type="tool", status="ERROR") for _ in range(2)]
        + [_span(project_id, observation_type="llm", status="ERROR") for _ in range(4)],
    )
    val = _value(
        project_id,
        MonitorMetricTypeChoices.COUNT_OF_ERRORS,
        filters={"observation_type": ["tool"]},
    )
    assert val == 2


# --- Historical stats ---------------------------------------------------------


def test_historical_stats_count_of_errors(ch, project_id):
    # Two hourly buckets: 4 errors then 2 errors -> mean 3, sample stddev sqrt(2).
    b1 = NOW - timedelta(hours=2)
    b2 = NOW - timedelta(hours=1)
    rows = [
        _span(project_id, status="ERROR", start_time=b1, created_at=b1)
        for _ in range(4)
    ]
    rows += [
        _span(project_id, status="ERROR", start_time=b2, created_at=b2)
        for _ in range(2)
    ]
    _seed_spans(ch, rows)
    m = _monitor(
        project_id, MonitorMetricTypeChoices.COUNT_OF_ERRORS, alert_frequency=60
    )
    mean, stddev = _get_historical_stats(m, NOW - timedelta(hours=3), NOW)
    assert mean == pytest.approx(3.0)
    assert stddev == pytest.approx(2.0**0.5, rel=1e-6)


# --- Evaluation metrics (eval-logger table) -----------------------------------


def _eval_value(
    project_id,
    cfg,
    output_type,
    threshold_metric_value=None,
    start=None,
    end=None,
    filters=None,
):
    from tracer.services.clickhouse.query_service import AnalyticsQueryService

    builder = MonitorMetricsQueryBuilderV2(
        project_id=project_id,
        filters=filters,
        eval_config_id=cfg,
        eval_output_type=output_type,
        threshold_metric_value=threshold_metric_value,
    )
    query, params = builder.build_metric_value_query(
        MonitorMetricTypeChoices.EVALUATION_METRICS,
        start or WINDOW_START,
        end or WINDOW_END,
    )
    return (
        AnalyticsQueryService()
        .execute_ch_query(query, params, timeout_ms=10000)
        .data[0]["value"]
    )


# prod uses the legacy `tracer_eval_logger`; test settings default to `_v2`. The
# two use different not-deleted predicates, so assert the value on BOTH.
@pytest.mark.parametrize("eval_table", ["tracer_eval_logger", "tracer_eval_logger_v2"])
def test_evaluation_metrics_score_avg(ch, project_id, eval_table):
    from django.test import override_settings

    with override_settings(CH25_EVAL_LOGGER_TABLE=eval_table):
        cfg = str(uuid.uuid4())
        sp1, sp2 = _span(project_id), _span(project_id)
        _seed_spans(ch, [sp1, sp2])
        _seed_evals(
            ch,
            cfg,
            [
                {"span_id": sp1["id"], "output_float": 0.4},
                {"span_id": sp2["id"], "output_float": 0.6},
            ],
        )
        assert _eval_value(project_id, cfg, "SCORE") == pytest.approx(0.5)


@pytest.mark.parametrize("eval_table", ["tracer_eval_logger", "tracer_eval_logger_v2"])
def test_evaluation_metrics_pass_fail_rate(ch, project_id, eval_table):
    from django.test import override_settings

    with override_settings(CH25_EVAL_LOGGER_TABLE=eval_table):
        cfg = str(uuid.uuid4())
        spans = [_span(project_id) for _ in range(3)]
        _seed_spans(ch, spans)
        _seed_evals(
            ch,
            cfg,
            [
                {"span_id": spans[0]["id"], "output_bool": 1},
                {"span_id": spans[1]["id"], "output_bool": 1},
                {"span_id": spans[2]["id"], "output_bool": 0},
            ],
        )
        # 2 of 3 "Passed" -> 0.666…
        assert _eval_value(
            project_id, cfg, "PASS_FAIL", threshold_metric_value="Passed"
        ) == pytest.approx(2 / 3)


@pytest.mark.parametrize("eval_table", ["tracer_eval_logger", "tracer_eval_logger_v2"])
def test_evaluation_metrics_choices_rate(ch, project_id, eval_table):
    from django.test import override_settings

    with override_settings(CH25_EVAL_LOGGER_TABLE=eval_table):
        cfg = str(uuid.uuid4())
        spans = [_span(project_id) for _ in range(3)]
        _seed_spans(ch, spans)
        _seed_evals(
            ch,
            cfg,
            [
                {"span_id": spans[0]["id"], "output_str_list": '["good"]'},
                {"span_id": spans[1]["id"], "output_str_list": '["bad"]'},
                {"span_id": spans[2]["id"], "output_str_list": '["good"]'},
            ],
        )
        # 2 of 3 contain "good" -> 0.666…
        assert _eval_value(
            project_id, cfg, "CHOICES", threshold_metric_value="good"
        ) == pytest.approx(2 / 3)


# --- Trailing-window (daily) --------------------------------------------------


def test_daily_tokens_spent_uses_trailing_day(ch, project_id):
    # _get_metric_value overrides the window to a trailing 24h for daily tokens.
    old = NOW - timedelta(days=2)
    _seed_spans(
        ch,
        [_span(project_id, total_tokens=30), _span(project_id, total_tokens=30)]
        + [_span(project_id, total_tokens=100, start_time=old, created_at=old)],
    )
    # Only the two recent spans count -> 60; the 2-day-old one is excluded.
    assert _value(project_id, MonitorMetricTypeChoices.DAILY_TOKENS_SPENT) == 60


def test_historical_stats_token_usage(ch, project_id):
    b1 = NOW - timedelta(hours=2)
    b2 = NOW - timedelta(hours=1)
    _seed_spans(
        ch,
        [_span(project_id, total_tokens=10, start_time=b1, created_at=b1)]
        + [_span(project_id, total_tokens=30, start_time=b2, created_at=b2)],
    )
    m = _monitor(project_id, MonitorMetricTypeChoices.TOKEN_USAGE, alert_frequency=60)
    mean, stddev = _get_historical_stats(m, NOW - timedelta(hours=3), NOW)
    assert mean == pytest.approx(20.0)  # buckets [10, 30]
    assert stddev == pytest.approx(200.0**0.5, rel=1e-6)  # sample stddev


def _steady_spans(
    project_id: str, end: datetime, minutes: int, **kw: Any
) -> list[dict[str, Any]]:
    """One span per minute, at ``end - j min - 30 s`` for j in 0..minutes-1."""
    rows = []
    for j in range(minutes):
        ts = end - timedelta(minutes=j, seconds=30)
        rows.append(_span(project_id, start_time=ts, created_at=ts, **kw))
    return rows


@pytest.mark.parametrize(
    ("metric_type", "span_kw", "per_minute"),
    [
        (MonitorMetricTypeChoices.COUNT_OF_ERRORS, {"status": "ERROR"}, 1.0),
        (MonitorMetricTypeChoices.TOKEN_USAGE, {"total_tokens": 100}, 100.0),
    ],
)
@pytest.mark.parametrize("alert_frequency", [5, 120])
def test_historical_stats_steady_traffic_is_per_alert_window(
    ch, project_id, metric_type, span_kw, per_minute, alert_frequency
):
    """Steady traffic: the baseline mean is one alert window's total, the
    same unit as the current value the evaluator compares with it."""
    _seed_spans(ch, _steady_spans(project_id, NOW, 60 * 26, **span_kw))
    m = _monitor(project_id, metric_type, alert_frequency=alert_frequency)
    end = NOW - timedelta(minutes=5)
    mean, stddev = _get_historical_stats(m, end - timedelta(days=1), end)
    assert mean == pytest.approx(per_minute * alert_frequency)
    assert stddev == pytest.approx(0.0, abs=1e-9)


def test_historical_stats_drops_a_partial_oldest_window(ch, project_id):
    # 60-min lookback, 45-min window: one whole window, no 15-min remainder.
    _seed_spans(ch, _steady_spans(project_id, NOW, 120, status="ERROR"))
    m = _monitor(
        project_id, MonitorMetricTypeChoices.COUNT_OF_ERRORS, alert_frequency=45
    )
    mean, stddev = _get_historical_stats(m, NOW - timedelta(minutes=60), NOW)
    assert mean == pytest.approx(45.0)
    assert stddev == pytest.approx(0.0, abs=1e-9)


@pytest.mark.parametrize(
    ("end_offset", "lookback", "alert_frequency"),
    [
        # Widened to [h+1:50, h+2:35): starts before the hour of the lookback.
        (timedelta(hours=2, minutes=35), 30, 45),
        # Widened to [h+0:30, h+2:30): two hours, starting an hour earlier.
        (timedelta(hours=2, minutes=30), 60, 120),
    ],
)
def test_historical_stats_widens_a_short_lookback_to_one_window(
    ch, project_id, end_offset, lookback, alert_frequency
):
    base = (NOW - timedelta(days=2)).replace(minute=0, second=0)
    _seed_spans(
        ch, _steady_spans(project_id, base + timedelta(hours=3), 180, status="ERROR")
    )
    m = _monitor(
        project_id,
        MonitorMetricTypeChoices.COUNT_OF_ERRORS,
        alert_frequency=alert_frequency,
    )
    end = base + end_offset
    mean, _ = _get_historical_stats(m, end - timedelta(minutes=lookback), end)
    # The scan bounds follow the widened range, so every minute of it counts.
    assert mean == pytest.approx(float(alert_frequency))


def test_historical_stats_window_buckets_end_at_the_range_end(ch, project_id):
    """A burst in the newest window stays in one bucket: the buckets end at
    the range end, like the evaluated window ends at the check time."""
    end = NOW - timedelta(minutes=1)
    burst = [end - timedelta(seconds=s) for s in range(10, 290, 28)]
    rows = [
        _span(project_id, status="ERROR", start_time=ts, created_at=ts) for ts in burst
    ]
    rows += _steady_spans(project_id, end - timedelta(minutes=30), 30, status="ERROR")
    _seed_spans(ch, rows)
    m = _monitor(
        project_id, MonitorMetricTypeChoices.COUNT_OF_ERRORS, alert_frequency=5
    )
    mean, stddev = _get_historical_stats(
        m, end - timedelta(minutes=60), end + timedelta(microseconds=250_000)
    )
    # Windows with spans: one burst window of 10 and six steady windows of 5.
    assert len(burst) == 10
    assert mean == pytest.approx((10 + 6 * 5) / 7)
    # Sample stddev of [10, 5, 5, 5, 5, 5, 5].
    assert stddev == pytest.approx((1050 / 49 / 6) ** 0.5, rel=1e-6)


# --- End-to-end: real monitor row -> real alert log ---------------------------


@pytest.mark.django_db
def test_end_to_end_static_alert_fires(ch, observe_project):
    from tracer.models.monitor import UserAlertMonitor, UserAlertMonitorLog
    from tracer.utils.monitor import process_monitor_task

    _seed_spans(ch, [_span(str(observe_project.id), status="ERROR") for _ in range(5)])
    monitor = UserAlertMonitor.objects.create(
        organization=observe_project.organization,
        project=observe_project,
        name="E2E error count",
        metric_type="count_of_errors",
        threshold_operator="greater_than",
        threshold_type="static",
        critical_threshold_value=0,
        alert_frequency=60,
    )
    process_monitor_task._original_func(
        str(monitor.id), (NOW + timedelta(seconds=30)).isoformat()
    )
    log = UserAlertMonitorLog.objects.get(alert=monitor)
    assert log.type == "critical"
    assert "5.00" in log.message


@pytest.mark.django_db
def test_end_to_end_percentage_change_fires(ch, observe_project):
    from tracer.models.monitor import UserAlertMonitor, UserAlertMonitorLog
    from tracer.utils.monitor import process_monitor_task

    pid = str(observe_project.id)
    # Historical (calendar-hour buckets, within the 1-week baseline): 1 then 3
    # errors -> mean 2, stddev ~1.41 -> critical threshold ~3.41.
    h1, h2 = NOW - timedelta(hours=4), NOW - timedelta(hours=3)
    _seed_spans(
        ch,
        [_span(pid, status="ERROR", start_time=h1, created_at=h1)]
        + [_span(pid, status="ERROR", start_time=h2, created_at=h2) for _ in range(3)]
        # Current window: 10 errors -> well over the band.
        + [_span(pid, status="ERROR") for _ in range(10)],
    )
    monitor = UserAlertMonitor.objects.create(
        organization=observe_project.organization,
        project=observe_project,
        name="E2E pct change",
        metric_type="count_of_errors",
        threshold_operator="greater_than",
        threshold_type="percentage_change",
        critical_threshold_value=0,
        alert_frequency=60,
    )
    process_monitor_task._original_func(
        str(monitor.id), (NOW + timedelta(seconds=30)).isoformat()
    )
    assert UserAlertMonitorLog.objects.get(alert=monitor).type == "critical"


@pytest.mark.django_db
def test_graph_percentage_change_marks_current_bucket_critical(ch, observe_project):
    from tracer.utils.monitor_graphs import get_percentage_change_metric_graph_data

    pid = str(observe_project.id)
    h1, h2 = NOW - timedelta(hours=4), NOW - timedelta(hours=3)
    _seed_spans(
        ch,
        [_span(pid, status="ERROR", start_time=h1, created_at=h1)]
        + [_span(pid, status="ERROR", start_time=h2, created_at=h2) for _ in range(3)]
        + [_span(pid, status="ERROR") for _ in range(10)],
    )
    monitor = SimpleNamespace(
        id=uuid.uuid4(),
        metric_type="count_of_errors",
        project_id=pid,
        filters=None,
        metric=None,
        threshold_metric_value=None,
        alert_frequency=60,
        auto_threshold_time_window=60 * 24 * 7,
        threshold_type="percentage_change",
        threshold_operator="greater_than",
        critical_threshold_value=0,
        warning_threshold_value=None,
    )
    out = get_percentage_change_metric_graph_data(monitor)
    # The alert bars use the evaluator's threshold: previous-period mean 2 and
    # 0% gives 2, so the current 10-error bucket (the last bar) is critical.
    assert out["alert_bar_data"][-1]["status"] == "critical"


@pytest.mark.django_db
def test_end_to_end_percentage_change_fires_from_a_clean_baseline(ch, observe_project):
    """Spans but no errors in the previous period (mean 0), errors now: the
    monitor fires and the chart's current bar is critical."""
    from tracer.models.monitor import UserAlertMonitor, UserAlertMonitorLog
    from tracer.utils.monitor import process_monitor_task
    from tracer.utils.monitor_graphs import get_percentage_change_metric_graph_data

    pid = str(observe_project.id)
    h1, h2 = NOW - timedelta(hours=4), NOW - timedelta(hours=3)
    _seed_spans(
        ch,
        [_span(pid, start_time=h1, created_at=h1)]
        + [_span(pid, start_time=h2, created_at=h2) for _ in range(3)]
        + [_span(pid, status="ERROR") for _ in range(5)],
    )
    monitor = UserAlertMonitor.objects.create(
        organization=observe_project.organization,
        project=observe_project,
        name="E2E pct change clean baseline",
        metric_type="count_of_errors",
        threshold_operator="greater_than",
        threshold_type="percentage_change",
        critical_threshold_value=50,
        alert_frequency=60,
    )
    process_monitor_task._original_func(
        str(monitor.id), (NOW + timedelta(seconds=30)).isoformat()
    )
    assert UserAlertMonitorLog.objects.get(alert=monitor).type == "critical"

    out = get_percentage_change_metric_graph_data(monitor)
    assert out["alert_bar_data"][-1]["status"] == "critical"


@pytest.mark.django_db
def test_end_to_end_steady_errors_with_a_short_window_stay_healthy(ch, observe_project):
    """1 error a minute, 5-minute window: 5 now against a previous mean of 5
    errors per window, so no alert, no critical bar and no preview fire."""
    from tracer.models.monitor import UserAlertMonitor, UserAlertMonitorLog
    from tracer.utils.monitor import process_monitor_task
    from tracer.utils.monitor_graphs import get_percentage_change_metric_graph_data
    from tracer.utils.monitor_preview import get_threshold_preview

    pid = str(observe_project.id)
    _seed_spans(ch, _steady_spans(pid, NOW, 60 * 25, status="ERROR"))
    monitor = UserAlertMonitor.objects.create(
        organization=observe_project.organization,
        project=observe_project,
        name="E2E steady errors",
        metric_type="count_of_errors",
        threshold_operator="greater_than",
        threshold_type="percentage_change",
        critical_threshold_value=50,
        warning_threshold_value=20,
        alert_frequency=5,
        auto_threshold_time_window=60 * 24,
    )
    process_monitor_task._original_func(
        str(monitor.id), (NOW + timedelta(seconds=30)).isoformat()
    )
    assert UserAlertMonitorLog.objects.filter(alert=monitor).count() == 0

    out = get_percentage_change_metric_graph_data(monitor)
    statuses = {bar["status"] for bar in out["alert_bar_data"]}
    assert statuses and statuses <= {"healthy"}

    preview = get_threshold_preview(
        monitor, now=(NOW + timedelta(seconds=30)).replace(tzinfo=UTC)
    )
    assert preview["evaluated_count"] > 0
    assert preview["fire_count"] == 0


@pytest.mark.django_db
def test_end_to_end_no_data_no_alert(ch, observe_project):
    from tracer.models.monitor import UserAlertMonitor, UserAlertMonitorLog
    from tracer.utils.monitor import process_monitor_task

    monitor = UserAlertMonitor.objects.create(
        organization=observe_project.organization,
        project=observe_project,
        name="E2E quiet",
        metric_type="span_response_time",
        # less_than discriminates: a buggy 0 would fire (0 < 1), a correct
        # NULL no-data skip does not.
        threshold_operator="less_than",
        threshold_type="static",
        critical_threshold_value=1,
        alert_frequency=60,
    )
    # No spans -> avg latency is NULL -> no-data skip -> no alert.
    process_monitor_task._original_func(
        str(monitor.id), (NOW + timedelta(seconds=30)).isoformat()
    )
    assert UserAlertMonitorLog.objects.filter(alert=monitor).count() == 0


@pytest.mark.django_db
def test_end_to_end_eval_fraction_threshold_fires(ch, observe_project):
    # TH-7789: eval alert thresholds are 0-1 fractions — the same scale the
    # metric queries emit (PG parity). This pins the scale contract end to
    # end: an accidental x100 on either side breaks this test loudly.
    from model_hub.models.evals_metric import EvalTemplate
    from tracer.models.custom_eval_config import CustomEvalConfig
    from tracer.models.monitor import UserAlertMonitor, UserAlertMonitorLog
    from tracer.utils.monitor import process_monitor_task

    spans = [_span(str(observe_project.id)) for _ in range(10)]
    _seed_spans(ch, spans)
    template = EvalTemplate.objects.create(
        name="completeness",
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        config={"output": "choices", "choices": ["Complete", "Incomplete"]},
    )
    cfg = CustomEvalConfig.objects.create(
        name="completeness",
        project=observe_project,
        eval_template=template,
        config={},
        mapping={},
        filters={},
    )
    _seed_evals(
        ch,
        str(cfg.id),
        [{"span_id": spans[0]["id"], "output_str_list": '["Incomplete"]'}]
        + [{"span_id": s["id"], "output_str_list": '["Complete"]'} for s in spans[1:]],
    )
    monitor = UserAlertMonitor.objects.create(
        organization=observe_project.organization,
        project=observe_project,
        name="E2E eval fraction threshold",
        metric_type="evaluation_metrics",
        metric=str(cfg.id),
        threshold_metric_value="Incomplete",
        threshold_operator="greater_than",
        threshold_type="static",
        critical_threshold_value=0.095,  # fraction: 9.5%
        alert_frequency=60,
    )
    process_monitor_task._original_func(
        str(monitor.id), (NOW + timedelta(seconds=30)).isoformat()
    )
    # 1 of 10 "Incomplete" -> 0.1 > 0.095 -> critical.
    assert UserAlertMonitorLog.objects.get(alert=monitor).type == "critical"


# --- Window boundary + time-series values -------------------------------------


def _run_query(query, params):
    from tracer.services.clickhouse.query_service import AnalyticsQueryService

    return (
        AnalyticsQueryService().execute_ch_query(query, params, timeout_ms=10000).data
    )


def test_half_open_window_excludes_end_boundary(ch, project_id):
    # A span whose start_time lands exactly at end_time belongs to the NEXT
    # window, never both (event-time half-open window).
    inside = _span(project_id, status="ERROR", start_time=NOW - timedelta(minutes=1))
    boundary = _span(project_id, status="ERROR", start_time=NOW)
    _seed_spans(ch, [inside, boundary])
    b = MonitorMetricsQueryBuilderV2(project_id=project_id)
    query, params = b.build_metric_value_query(
        MonitorMetricTypeChoices.COUNT_OF_ERRORS, NOW - timedelta(minutes=30), NOW
    )
    assert _run_query(query, params)[0]["value"] == 1
    # ...and the boundary span is picked up by the adjacent window.
    query, params = b.build_metric_value_query(
        MonitorMetricTypeChoices.COUNT_OF_ERRORS, NOW, NOW + timedelta(minutes=30)
    )
    assert _run_query(query, params)[0]["value"] == 1


def test_time_series_bucket_values(ch, project_id):
    # Two hourly buckets with 4 and 2 errors -> per-bucket values [4, 2].
    b1 = NOW - timedelta(hours=2)
    b2 = NOW - timedelta(hours=1)
    rows = [
        _span(project_id, status="ERROR", start_time=b1, created_at=b1)
        for _ in range(4)
    ]
    rows += [
        _span(project_id, status="ERROR", start_time=b2, created_at=b2)
        for _ in range(2)
    ]
    _seed_spans(ch, rows)
    b = MonitorMetricsQueryBuilderV2(project_id=project_id)
    query, params = b.build_time_series_query(
        MonitorMetricTypeChoices.COUNT_OF_ERRORS, NOW - timedelta(hours=3), NOW, 3600
    )
    values = [row["value"] for row in _run_query(query, params)]
    assert values == [4, 2]


def test_eval_windows_on_span_time_not_eval_time(ch, project_id):
    # THE semantic contract: the monitor window means "spans that ran in the
    # window", not "evals computed in the window" (evals run async, later).
    # A late-computed eval for an in-window span must count; an eval computed
    # now for an out-of-window span must not.
    cfg = str(uuid.uuid4())
    ws, we = NOW - timedelta(hours=3), NOW - timedelta(hours=2)
    in_win = _span(
        project_id,
        start_time=NOW - timedelta(minutes=150),
        created_at=NOW - timedelta(minutes=150),
    )
    out_win = _span(
        project_id,
        start_time=NOW - timedelta(days=3),
        created_at=NOW - timedelta(days=3),
    )
    _seed_spans(ch, [in_win, out_win])
    _seed_evals(
        ch,
        cfg,
        [
            # eval computed NOW — hours after the window closed
            {"span_id": in_win["id"], "output_float": 1.0, "created_at": NOW},
            {"span_id": out_win["id"], "output_float": 0.0, "created_at": NOW},
        ],
    )
    # Only the in-window span's eval counts, even though BOTH evals were
    # computed now (outside the window): 1.0, not 0.5 and not None.
    assert _eval_value(project_id, cfg, "SCORE", start=ws, end=we) == 1.0


def test_eval_excludes_spans_outside_window(ch, project_id):
    # A 20-day-old span's eval must NOT count toward the current 30-min
    # window (pre-fix, a 30-day lookback wrongly included it).
    cfg = str(uuid.uuid4())
    recent = _span(project_id)
    old = _span(
        project_id,
        start_time=NOW - timedelta(days=20),
        created_at=NOW - timedelta(days=20),
    )
    _seed_spans(ch, [recent, old])
    _seed_evals(
        ch,
        cfg,
        [
            {"span_id": recent["id"], "output_float": 1.0},
            {"span_id": old["id"], "output_float": 0.0, "created_at": NOW},
        ],
    )
    assert _eval_value(project_id, cfg, "SCORE") == 1.0


# --- span-attribute filter: windowed trace membership -------------------------


def test_attr_filter_is_span_scoped_and_windowed(ch, project_id):
    # Span-scoped attr filters (PG parity): only ERROR spans that THEMSELVES
    # carry the attribute count — not siblings of a matching trace — and only
    # inside the event-time window.
    t1 = str(uuid.uuid4())
    rows = [
        # attr + ERROR, in window -> the only counted span
        _span(
            project_id,
            trace_id=t1,
            status="ERROR",
            attrs_string={"llm.model_name": "gpt-4o"},
        ),
        # attr but OK -> not counted
        _span(project_id, trace_id=t1, attrs_string={"llm.model_name": "gpt-4o"}),
        # ERROR without the attr, same trace -> not counted (span scope,
        # unlike the dashboard's trace scoping)
        _span(project_id, trace_id=t1, status="ERROR"),
        # attr + ERROR but outside the window -> not counted
        _span(
            project_id,
            status="ERROR",
            attrs_string={"llm.model_name": "gpt-4o"},
            start_time=NOW - timedelta(days=3),
            created_at=NOW - timedelta(days=3),
        ),
    ]
    _seed_spans(ch, rows)
    from tracer.services.clickhouse.query_service import AnalyticsQueryService

    builder = MonitorMetricsQueryBuilderV2(
        project_id=project_id,
        filters={
            "span_attributes_filters": [
                {
                    "column_id": "llm.model_name",
                    "filter_config": {
                        "col_type": "SPAN_ATTRIBUTE",
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "gpt-4o",
                    },
                }
            ]
        },
    )
    query, params = builder.build_metric_value_query(
        MonitorMetricTypeChoices.COUNT_OF_ERRORS, WINDOW_START, WINDOW_END
    )
    value = (
        AnalyticsQueryService()
        .execute_ch_query(query, params, timeout_ms=10000)
        .data[0]["value"]
    )
    assert value == 1  # only the in-window ERROR span carrying the attr


# --- Newest live version only (ReplacingMergeTree rows before a merge) --------

_PROD_FILTER = {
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
    ]
}


def _v2_value(project_id: str, metric_type: str, filters=None) -> Any:
    builder = MonitorMetricsQueryBuilderV2(project_id=project_id, filters=filters)
    query, params = builder.build_metric_value_query(
        metric_type, WINDOW_START, WINDOW_END
    )
    return _run_query(query, params)[0]["value"]


def _versioned_error_spans(project_id: str) -> list[dict[str, Any]]:
    """Unmerged versions; the newest live version of 2 spans is an ERROR."""
    prod = {"deployment.environment": "prod"}
    return [
        # Re-versioned, ERROR in both versions: counts once.
        *_versions(_span(project_id, status="ERROR", attrs_string=prod), {}),
        # Tombstoned after an ERROR: counts zero.
        *_versions(
            _span(project_id, status="ERROR", attrs_string=prod), {"is_deleted": 1}
        ),
        # OK, then updated to ERROR: counts once.
        *_versions(_span(project_id, attrs_string=prod), {"status": "ERROR"}),
        # ERROR, then updated to OK: counts zero.
        *_versions(
            _span(project_id, status="ERROR", attrs_string=prod), {"status": "OK"}
        ),
    ]


@pytest.mark.usefixtures("unmerged_spans")
def test_count_of_errors_counts_the_newest_live_version_once(ch, project_id):
    # 8 physical rows: 7 with is_deleted = 0, 5 of those ERROR; 2 live ERROR
    # spans. Counting physical live rows would give 5.
    _seed_versions(ch, _versioned_error_spans(project_id))
    assert _v2_value(project_id, MonitorMetricTypeChoices.COUNT_OF_ERRORS) == 2
    b = MonitorMetricsQueryBuilderV2(project_id=project_id)
    query, params = b.build_time_series_query(
        MonitorMetricTypeChoices.COUNT_OF_ERRORS, WINDOW_START, WINDOW_END, 3600
    )
    assert sum(row["value"] for row in _run_query(query, params)) == 2
    query, params = b.build_historical_stats_query(
        MonitorMetricTypeChoices.COUNT_OF_ERRORS,
        WINDOW_START,
        WINDOW_END,
        interval_kind="day",
    )
    assert _run_query(query, params)[0]["mean"] == pytest.approx(2.0)


@pytest.mark.usefixtures("unmerged_spans")
def test_rates_and_latency_read_the_newest_version(ch, project_id):
    # One span, first OK at 100 ms, then ERROR at 300 ms: the rate is 1/1 and
    # the latency 300, never 1/2 and 200.
    _seed_versions(
        ch,
        _versions(
            _span(project_id, latency_ms=100), {"status": "ERROR", "latency_ms": 300}
        ),
    )
    rate = _v2_value(project_id, MonitorMetricTypeChoices.LLM_API_FAILURE_RATES)
    assert rate == 1.0
    latency = _v2_value(project_id, MonitorMetricTypeChoices.LLM_RESPONSE_TIME)
    assert latency == 300.0


@pytest.mark.usefixtures("unmerged_spans")
def test_attribute_filter_judges_the_newest_version(ch, project_id):
    # The filter decides on the newest version: a span whose attribute moved
    # away from the value no longer counts, one that moved to it does.
    prod = {"deployment.environment": "prod"}
    dev = {"deployment.environment": "dev"}
    rows = _versioned_error_spans(project_id)
    rows += _versions(
        _span(project_id, status="ERROR", attrs_string=prod), {"attrs_string": dev}
    )
    rows += _versions(
        _span(project_id, status="ERROR", attrs_string=dev), {"attrs_string": prod}
    )
    _seed_versions(ch, rows)
    errors = _v2_value(
        project_id, MonitorMetricTypeChoices.COUNT_OF_ERRORS, filters=_PROD_FILTER
    )
    assert errors == 3


@pytest.mark.usefixtures("unmerged_spans")
def test_eval_membership_skips_a_tombstoned_span(ch, project_id):
    cfg = str(uuid.uuid4())
    live = _span(project_id)
    deleted = _span(project_id)
    _seed_versions(ch, _versions(live, {}) + _versions(deleted, {"is_deleted": 1}))
    _seed_evals(
        ch,
        cfg,
        [
            {"span_id": live["id"], "output_float": 1.0},
            {"span_id": deleted["id"], "output_float": 0.0},
        ],
    )
    # The re-versioned live span admits its eval once; the tombstoned one none.
    assert _eval_value(project_id, cfg, "SCORE") == 1.0


@pytest.mark.usefixtures("unmerged_spans")
def test_eval_membership_filters_the_newest_version(ch, project_id):
    # Both reads of an attribute filter, the FINAL one and the scan for the
    # matching rows, are narrowed to the evaluated spans. The filter still
    # judges the newest version, and another eval's rows still add nothing.
    cfg = str(uuid.uuid4())
    prod = {"deployment.environment": "prod"}
    dev = {"deployment.environment": "dev"}
    to_prod = _span(project_id, attrs_string=dev)
    to_dev = _span(project_id, attrs_string=prod)
    other_eval = _span(project_id, attrs_string=prod)
    _seed_versions(
        ch,
        _versions(to_prod, {"attrs_string": prod})
        + _versions(to_dev, {"attrs_string": dev})
        + _versions(other_eval, {}),
    )
    _seed_evals(
        ch,
        cfg,
        [
            {"span_id": to_prod["id"], "output_float": 1.0},
            {"span_id": to_dev["id"], "output_float": 0.0},
        ],
    )
    _seed_evals(
        ch,
        str(uuid.uuid4()),
        [{"span_id": other_eval["id"], "output_float": 0.0}],
    )
    assert _eval_value(project_id, cfg, "SCORE", filters=_PROD_FILTER) == 1.0


@pytest.mark.usefixtures("unmerged_spans")
def test_window_judges_the_newest_start_time(ch, project_id):
    # A span whose newest version moved its start just before the window, in
    # the same hour, is outside the window, though its older version is
    # inside. Each version is its own part, so a window predicate that reached
    # the FINAL read could prune the newest version's part and count the
    # older one.
    hour = NOW.replace(minute=0, second=0) - timedelta(hours=2)
    window_start = hour + timedelta(minutes=30)
    window_end = window_start + timedelta(minutes=10)
    inside = window_start + timedelta(minutes=1)
    outside = window_start - timedelta(minutes=1)
    span = _span(project_id, status="ERROR", start_time=inside, created_at=hour)
    _seed_versions(ch, _versions(span, {"start_time": outside}))
    builder = MonitorMetricsQueryBuilderV2(project_id=project_id)
    query, params = builder.build_metric_value_query(
        MonitorMetricTypeChoices.COUNT_OF_ERRORS, window_start, window_end
    )
    assert _run_query(query, params)[0]["value"] == 0
    query, params = builder.build_metric_value_query(
        MonitorMetricTypeChoices.COUNT_OF_ERRORS, hour, window_start
    )
    assert _run_query(query, params)[0]["value"] == 1


# --- Anomaly history agrees with the value query ------------------------------

# Metrics whose value query gives no value for a window with no spend. The
# monthly one reads daily buckets instead (test below).
_SPEND_METRICS = [
    MonitorMetricTypeChoices.TOKEN_USAGE.value,
    MonitorMetricTypeChoices.DAILY_TOKENS_SPENT.value,
    MonitorMetricTypeChoices.DAILY_COST.value,
]
# Every metric the anomaly check fills periods for (read from the set), the
# spend metrics, and the span-based rate and latency metrics.
_PERIOD_RULE_METRICS = [
    *sorted(ZERO_ON_EMPTY_VALUE_METRICS),
    *_SPEND_METRICS,
    MonitorMetricTypeChoices.LLM_API_FAILURE_RATES.value,
    MonitorMetricTypeChoices.SPAN_RESPONSE_TIME.value,
    MonitorMetricTypeChoices.LLM_RESPONSE_TIME.value,
    MonitorMetricTypeChoices.ERROR_FREE_SESSION_RATES.value,
    MonitorMetricTypeChoices.SERVICE_PROVIDER_ERROR_RATES.value,
]


def _anomaly_periods(
    project_id: str, metric_type: str
) -> tuple[int, datetime, datetime, datetime, datetime, datetime]:
    """``(period, history_start, start, end, before, at)``: the checked period
    ``[start, end)``, the period before it, and a time inside each (naive)."""
    period = int(
        _metric_window_duration(_monitor(project_id, metric_type)).total_seconds()
    )
    start, end = aligned_history_window(NOW.replace(tzinfo=UTC), period, 1)
    # A period with data before the checked one, so a count's empty period
    # comes after the first data and is filled.
    history_start = start - timedelta(seconds=period)
    before = (history_start + timedelta(seconds=period // 2)).replace(tzinfo=None)
    at = (start + timedelta(seconds=period // 2)).replace(tzinfo=None)
    return period, history_start, start, end, before, at


def _checked_period(
    builder: MonitorMetricsQueryBuilderV2,
    metric_type: str,
    period: int,
    history_start: datetime,
    start: datetime,
    end: datetime,
) -> Any:
    """The value query's value for ``[start, end)``, asserted equal to what
    the anomaly check reads for that period from the time series."""
    query, params = builder.build_metric_value_query(metric_type, start, end)
    value = _run_query(query, params)[0]["value"]
    query, params = builder.build_time_series_query(
        metric_type, history_start, end, period, null_on_no_spend=True
    )
    history = full_period_values(
        _run_query(query, params),
        history_start,
        end,
        period,
        zero_fill=metric_type in ZERO_ON_EMPTY_VALUE_METRICS,
    )
    # history[0] is the earlier period; the checked period follows it, as a
    # value, as None (a NULL bucket), or not at all (no row, no fill).
    assert history[0] is not None
    checked = history[1:] or [None]
    assert len(checked) == 1
    if value is None:
        assert checked == [None]
    else:
        assert checked[0] == pytest.approx(value)
    return value


# The checked period's value for the "spend" seed below: 2 ERROR spans in
# session s1 / provider p1, 1 OK span in s2 / p2.
_SPEND_CASE_VALUES = {
    MonitorMetricTypeChoices.COUNT_OF_ERRORS.value: 2,
    MonitorMetricTypeChoices.TOKEN_USAGE.value: 40,
    MonitorMetricTypeChoices.DAILY_TOKENS_SPENT.value: 40,
    MonitorMetricTypeChoices.DAILY_COST.value: 1.0,
    MonitorMetricTypeChoices.LLM_API_FAILURE_RATES.value: 2 / 3,
    MonitorMetricTypeChoices.SPAN_RESPONSE_TIME.value: 500 / 3,
    MonitorMetricTypeChoices.LLM_RESPONSE_TIME.value: 500 / 3,
    MonitorMetricTypeChoices.ERROR_FREE_SESSION_RATES.value: 0.5,
    MonitorMetricTypeChoices.SERVICE_PROVIDER_ERROR_RATES.value: 0.5,
}


@pytest.mark.parametrize("case", ["spend", "empty", "zero_spend"])
@pytest.mark.parametrize("metric_type", _PERIOD_RULE_METRICS)
def test_anomaly_history_period_matches_the_value_query(
    ch, project_id, metric_type: str, case: str
):
    """One period read through the time series and the anomaly check's period
    rules has the value the value query gives for that period."""
    period, history_start, start, end, before, at = _anomaly_periods(
        project_id, metric_type
    )
    rows = [
        _span(
            project_id,
            status="ERROR",
            total_tokens=5,
            cost=0.5,
            latency_ms=50,
            trace_session_id=str(uuid.uuid4()),
            provider="p1",
            start_time=before,
            created_at=before,
        )
    ]
    if case == "spend":
        s1, s2 = str(uuid.uuid4()), str(uuid.uuid4())
        rows += [
            _span(
                project_id,
                status="ERROR",
                total_tokens=10,
                cost=0.25,
                latency_ms=100,
                trace_session_id=s1,
                provider="p1",
                start_time=at,
                created_at=at,
            )
            for _ in range(2)
        ]
        rows.append(
            _span(
                project_id,
                total_tokens=20,
                cost=0.5,
                latency_ms=300,
                trace_session_id=s2,
                provider="p2",
                start_time=at,
                created_at=at,
            )
        )
    elif case == "zero_spend":
        rows += [_span(project_id, start_time=at, created_at=at) for _ in range(2)]
    _seed_spans(ch, rows)

    builder = MonitorMetricsQueryBuilderV2(project_id=project_id)
    value = _checked_period(builder, metric_type, period, history_start, start, end)
    if case == "spend":
        assert value == pytest.approx(_SPEND_CASE_VALUES[metric_type])
    if case == "empty" and metric_type in ZERO_ON_EMPTY_VALUE_METRICS:
        assert value == 0
    if case != "spend" and metric_type in _SPEND_METRICS:
        assert value is None


@pytest.mark.parametrize("case", ["spend", "empty", "zero_spend"])
def test_monthly_anomaly_days_sum_to_the_value_query(ch, project_id, case: str):
    """The daily buckets the monthly anomaly check reads (zero-filled, no spend
    as NULL) total, over 30 days, what the value query gives for them."""
    monthly = MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT.value
    day = ROLLING_BUCKET_SECONDS
    start, end = aligned_history_window(NOW.replace(tzinfo=UTC), day, 30)

    def at(offset: timedelta) -> datetime:
        return (start + offset).replace(tzinfo=None)

    # Spend the day before the 30 days is in neither.
    rows = [
        _span(
            project_id,
            total_tokens=7,
            start_time=at(-timedelta(hours=12)),
            created_at=at(-timedelta(hours=12)),
        )
    ]
    if case == "spend":
        rows += [
            _span(
                project_id,
                total_tokens=tokens,
                start_time=at(timedelta(days=offset, hours=6)),
                created_at=at(timedelta(days=offset, hours=6)),
            )
            for offset, tokens in ((0, 10), (3, 20), (17, 5), (29, 40))
        ]
    elif case == "zero_spend":
        rows += [
            _span(
                project_id,
                start_time=at(timedelta(days=offset, hours=6)),
                created_at=at(timedelta(days=offset, hours=6)),
            )
            for offset in (2, 20)
        ]
    _seed_spans(ch, rows)

    builder = MonitorMetricsQueryBuilderV2(project_id=project_id)
    query, params = builder.build_metric_value_query(monthly, start, end)
    value = _run_query(query, params)[0]["value"]
    query, params = builder.build_time_series_query(
        monthly, start, end, day, null_on_no_spend=True
    )
    days = full_period_values(
        _run_query(query, params), start, end, day, zero_fill=True
    )
    assert len(days) <= 30
    total = sum(spent for spent in days if spent) or None
    if case == "spend":
        assert value == pytest.approx(75)
        assert total == pytest.approx(value)
    else:
        assert value is None
        assert total is None


# Per eval output type: the monitored value, the earlier period's eval, and
# the checked period's evals with the value they give.
_EVAL_PERIOD_CASES = {
    "SCORE": (
        None,
        {"output_float": 0.9},
        [{"output_float": 0.4}, {"output_float": 0.6}],
        0.5,
    ),
    "PASS_FAIL": (
        "Passed",
        {"output_bool": 1},
        [{"output_bool": 1}, {"output_bool": 1}, {"output_bool": 0}],
        2 / 3,
    ),
    "CHOICES": (
        "good",
        {"output_str_list": '["good"]'},
        [
            {"output_str_list": '["good"]'},
            {"output_str_list": '["bad"]'},
            {"output_str_list": '["good"]'},
        ],
        2 / 3,
    ),
}


@pytest.mark.parametrize("case", ["evaluated", "empty"])
@pytest.mark.parametrize("output_type", sorted(_EVAL_PERIOD_CASES))
def test_anomaly_eval_history_period_matches_the_value_query(
    ch, project_id, output_type: str, case: str
):
    metric_type = MonitorMetricTypeChoices.EVALUATION_METRICS.value
    choice, earlier, checked_evals, expected = _EVAL_PERIOD_CASES[output_type]
    period, history_start, start, end, before, at = _anomaly_periods(
        project_id, metric_type
    )
    cfg = str(uuid.uuid4())
    earlier_span = _span(project_id, start_time=before, created_at=before)
    spans = [earlier_span]
    evals = [{"span_id": earlier_span["id"], **earlier}]
    if case == "evaluated":
        for output in checked_evals:
            span = _span(project_id, start_time=at, created_at=at)
            spans.append(span)
            evals.append({"span_id": span["id"], **output})
    _seed_spans(ch, spans)
    _seed_evals(ch, cfg, evals)

    builder = MonitorMetricsQueryBuilderV2(
        project_id=project_id,
        eval_config_id=cfg,
        eval_output_type=output_type,
        threshold_metric_value=choice,
    )
    value = _checked_period(builder, metric_type, period, history_start, start, end)
    if case == "evaluated":
        assert value == pytest.approx(expected)
    else:
        assert value is None


# --- Session results (no span; matched by the session's activity) -------------


def _session_span(project_id: str, session_id: str, **kw: Any) -> dict[str, Any]:
    return _span(project_id, trace_session_id=session_id, **kw)


@pytest.mark.parametrize("eval_table", ["tracer_eval_logger", "tracer_eval_logger_v2"])
def test_session_results_reach_every_eval_statement(ch, project_id, eval_table):
    from django.test import override_settings

    with override_settings(CH25_EVAL_LOGGER_TABLE=eval_table):
        cfg = str(uuid.uuid4())
        s1, s2 = str(uuid.uuid4()), str(uuid.uuid4())
        # Three spans in s1 and one in s2: each result still counts once.
        _seed_spans(ch, [_session_span(project_id, s) for s in (s1, s1, s1, s2)])
        _seed_evals(
            ch,
            cfg,
            [
                {"session_id": s1, "output_float": 0.2},
                {"session_id": s2, "output_float": 0.6},
            ],
        )
        assert _eval_value(project_id, cfg, "SCORE") == pytest.approx(0.4)

        builder = MonitorMetricsQueryBuilderV2(
            project_id=project_id, eval_config_id=cfg, eval_output_type="SCORE"
        )
        metric_type = MonitorMetricTypeChoices.EVALUATION_METRICS
        [stats] = _run_query(
            *builder.build_historical_stats_query(metric_type, WINDOW_START, WINDOW_END)
        )
        assert stats["mean"] == pytest.approx(0.4)
        assert stats["stddev"] == pytest.approx(0.2)
        [bucket] = _run_query(
            *builder.build_time_series_query(
                metric_type, WINDOW_START, WINDOW_END, 3600
            )
        )
        assert bucket["value"] == pytest.approx(0.4)


@pytest.mark.parametrize("eval_table", ["tracer_eval_logger", "tracer_eval_logger_v2"])
def test_span_trace_and_session_results_each_count_once(ch, project_id, eval_table):
    from django.test import override_settings

    with override_settings(CH25_EVAL_LOGGER_TABLE=eval_table):
        cfg = str(uuid.uuid4())
        session = str(uuid.uuid4())
        spans = [_session_span(project_id, session) for _ in range(2)]
        _seed_spans(ch, spans)
        span_results = [
            {"span_id": spans[0]["id"], "output_float": 1.0},
            {
                "span_id": spans[1]["id"],
                "target_type": "trace",
                "output_float": 0.7,
            },
        ]
        _seed_evals(ch, cfg, span_results)
        assert _eval_value(project_id, cfg, "SCORE") == pytest.approx(0.85)
        _seed_evals(ch, cfg, [{"session_id": session, "output_float": 0.1}])
        assert _eval_value(project_id, cfg, "SCORE") == pytest.approx(0.6)


@pytest.mark.parametrize("evaluated", ["old", "new"])
def test_session_result_matches_either_id_of_its_session(ch, project_id, evaluated):
    # Spans hold both ids of one session and the result holds one of them: the
    # result counts once beside the other session's.
    cfg = str(uuid.uuid4())
    old_id, new_id, other = (str(uuid.uuid4()) for _ in range(3))
    ch.execute(
        "INSERT INTO trace_session_id_remap (old_id, new_id, version) VALUES",
        [{"old_id": old_id, "new_id": new_id, "version": 1}],
    )
    _seed_spans(ch, [_session_span(project_id, s) for s in (old_id, new_id, other)])
    _seed_evals(
        ch,
        cfg,
        [
            {
                "session_id": old_id if evaluated == "old" else new_id,
                "output_float": 0.0,
            },
            {"session_id": other, "output_float": 1.0},
        ],
    )
    assert _eval_value(project_id, cfg, "SCORE") == pytest.approx(0.5)


@pytest.mark.parametrize("span_holds", ["old", "new"])
def test_session_result_matches_spans_that_hold_the_other_id(
    ch, project_id, span_holds
):
    cfg = str(uuid.uuid4())
    old_id, new_id = str(uuid.uuid4()), str(uuid.uuid4())
    ch.execute(
        "INSERT INTO trace_session_id_remap (old_id, new_id, version) VALUES",
        [{"old_id": old_id, "new_id": new_id, "version": 1}],
    )
    held, evaluated = (old_id, new_id) if span_holds == "old" else (new_id, old_id)
    _seed_spans(ch, [_session_span(project_id, held)])
    _seed_evals(ch, cfg, [{"session_id": evaluated, "output_float": 0.3}])
    assert _eval_value(project_id, cfg, "SCORE") == pytest.approx(0.3)


def test_session_results_follow_the_project_and_the_window(ch, project_id):
    cfg = str(uuid.uuid4())
    active, elsewhere, idle = (str(uuid.uuid4()) for _ in range(3))
    three_days_ago = NOW - timedelta(days=3)
    _seed_spans(
        ch,
        [
            _session_span(project_id, active),
            _session_span(str(uuid.uuid4()), elsewhere),
            _session_span(
                project_id, idle, start_time=three_days_ago, created_at=three_days_ago
            ),
        ],
    )
    _seed_evals(
        ch,
        cfg,
        [
            {"session_id": active, "output_float": 1.0},
            {"session_id": elsewhere, "output_float": 0.0},
            {"session_id": idle, "output_float": 0.0},
        ],
    )
    assert _eval_value(project_id, cfg, "SCORE") == 1.0


@pytest.mark.usefixtures("unmerged_spans")
def test_session_membership_reads_the_newest_span_version(ch, project_id):
    # The newest version decides a span's session, its filter match and
    # whether it is live.
    cfg = str(uuid.uuid4())
    prod = {"deployment.environment": "prod"}
    dev = {"deployment.environment": "dev"}
    left, joined, deleted, unmatched = (str(uuid.uuid4()) for _ in range(4))
    _seed_versions(
        ch,
        _versions(
            _session_span(project_id, left, attrs_string=prod),
            {"trace_session_id": joined},
        )
        + _versions(
            _session_span(project_id, deleted, attrs_string=prod), {"is_deleted": 1}
        )
        + _versions(
            _session_span(project_id, unmatched, attrs_string=prod),
            {"attrs_string": dev},
        ),
    )
    _seed_evals(
        ch,
        cfg,
        [
            {"session_id": left, "output_float": 0.0},
            {"session_id": joined, "output_float": 1.0},
            {"session_id": deleted, "output_float": 0.0},
            {"session_id": unmatched, "output_float": 0.0},
        ],
    )
    assert _eval_value(project_id, cfg, "SCORE", filters=_PROD_FILTER) == 1.0
    # Without the filter the unmatched session is active too.
    assert _eval_value(project_id, cfg, "SCORE") == pytest.approx(0.5)


def test_session_series_period_matches_the_value_query(ch, project_id):
    # A session active in both periods has its result in both. A result from
    # more than a day before a period is not read for it, by either statement.
    metric_type = MonitorMetricTypeChoices.EVALUATION_METRICS.value
    period, history_start, start, end, before, at = _anomaly_periods(
        project_id, metric_type
    )
    cfg = str(uuid.uuid4())
    both, checked_only, stale = (str(uuid.uuid4()) for _ in range(3))
    _seed_spans(
        ch,
        [
            _session_span(project_id, session, start_time=when, created_at=when)
            for session, when in (
                (both, before),
                (both, at),
                (checked_only, at),
                (stale, before),
                (stale, at),
            )
        ],
    )
    stale_at = start.replace(tzinfo=None) - timedelta(days=1, seconds=period // 4)
    _seed_evals(
        ch,
        cfg,
        [
            {"session_id": both, "output_float": 0.9},
            {"session_id": checked_only, "output_float": 0.4},
            {"session_id": stale, "output_float": 0.1, "created_at": stale_at},
        ],
    )
    builder = MonitorMetricsQueryBuilderV2(
        project_id=project_id, eval_config_id=cfg, eval_output_type="SCORE"
    )
    value = _checked_period(builder, metric_type, period, history_start, start, end)
    assert value == pytest.approx(0.65)
    rows = _run_query(
        *builder.build_time_series_query(metric_type, history_start, end, period)
    )
    assert [row["value"] for row in rows] == pytest.approx([0.5, 0.65])


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("second_result", "expected_logs"),
    [("Incomplete", ["critical"]), ("Complete", [])],
    ids=["breach", "within-threshold"],
)
def test_end_to_end_session_eval_alert(
    ch, observe_project, second_result, expected_logs
):
    from model_hub.models.evals_metric import EvalTemplate
    from tracer.models.custom_eval_config import CustomEvalConfig
    from tracer.models.monitor import UserAlertMonitor, UserAlertMonitorLog
    from tracer.utils.monitor import process_monitor_task

    s1, s2 = str(uuid.uuid4()), str(uuid.uuid4())
    _seed_spans(ch, [_session_span(str(observe_project.id), s) for s in (s1, s1, s2)])
    template = EvalTemplate.objects.create(
        name="session-completeness",
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        config={"output": "choices", "choices": ["Complete", "Incomplete"]},
    )
    cfg = CustomEvalConfig.objects.create(
        name="session-completeness",
        project=observe_project,
        eval_template=template,
        config={},
        mapping={},
        filters={},
    )
    _seed_evals(
        ch,
        str(cfg.id),
        [
            {"session_id": s1, "output_str_list": '["Complete"]'},
            {"session_id": s2, "output_str_list": f'["{second_result}"]'},
        ],
    )
    monitor = UserAlertMonitor.objects.create(
        organization=observe_project.organization,
        project=observe_project,
        name="E2E session eval threshold",
        metric_type="evaluation_metrics",
        metric=str(cfg.id),
        threshold_metric_value="Incomplete",
        threshold_operator="greater_than",
        threshold_type="static",
        critical_threshold_value=0.4,
        alert_frequency=60,
    )
    process_monitor_task._original_func(
        str(monitor.id), (NOW + timedelta(seconds=30)).isoformat()
    )
    logs = UserAlertMonitorLog.objects.filter(alert=monitor)
    assert [log.type for log in logs] == expected_logs
