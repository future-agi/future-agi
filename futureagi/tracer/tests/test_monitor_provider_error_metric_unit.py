"""Service provider error rate counts providers with errors, as its name says.

A monitor still marked "earlier" (saved before the threshold update and not
converted) keeps the share of providers with no errors, the meaning its saved
numbers are in. These exercise the real SQL builders without executing a
ClickHouse query.
"""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from tracer.models.monitor import MonitorMetricTypeChoices, ThresholdRuleChoices
from tracer.services.clickhouse.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilder,
)
from tracer.services.clickhouse.v2.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilderV2,
)
from tracer.utils import monitor as alert_worker

pytestmark = pytest.mark.unit

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
START = datetime(2026, 8, 10, 10, tzinfo=UTC)
END = datetime(2026, 8, 10, 11, tzinfo=UTC)
FREQUENCY_SECONDS = 300
PROVIDER = MonitorMetricTypeChoices.SERVICE_PROVIDER_ERROR_RATES
BUILDERS = (MonitorMetricsQueryBuilder, MonitorMetricsQueryBuilderV2)


def _query(builder, mode: str, metric_type: str = PROVIDER) -> str:
    if mode == "value":
        sql, _ = builder.build_metric_value_query(metric_type, START, END)
    elif mode == "historical":
        sql, _ = builder.build_historical_stats_query(metric_type, START, END)
    else:
        assert mode == "series"
        sql, _ = builder.build_time_series_query(
            metric_type, START, END, FREQUENCY_SECONDS
        )
    return " ".join(sql.split())


@pytest.fixture(params=BUILDERS, ids=("base", "v2"))
def builder(request):
    return request.param(project_id=PROJECT_ID, filters={"observation_type": "llm"})


@pytest.fixture(params=BUILDERS, ids=("base", "v2"))
def earlier_builder(request):
    return request.param(
        project_id=PROJECT_ID,
        filters={"observation_type": "llm"},
        provider_error_free=True,
    )


@pytest.mark.parametrize("mode", ("value", "series"))
def test_provider_rate_counts_providers_with_any_error(builder, mode) -> None:
    sql = _query(builder, mode)

    # One ERROR among any number of successful spans makes that provider count.
    # The denominator is distinct providers.
    assert "uniqIf(provider, error_count > 0) / uniq(provider)" in sql
    assert "countIf(status = 'ERROR') AS error_count" in sql
    assert "uniqIf(provider, error_count = 0)" not in sql
    assert "provider != ''" in sql


def test_provider_historical_indicator_is_one_for_errors(builder) -> None:
    sql = _query(builder, "historical")

    assert (
        "CASE WHEN countIf(status = 'ERROR') > 0 THEN 1.0 ELSE 0.0 END AS is_error"
    ) in sql
    assert "ifNotFinite(avg(is_error), NULL) AS mean" in sql
    assert "ifNotFinite(stddevPop(is_error), NULL) AS stddev" in sql
    assert "is_error_free" not in sql


@pytest.mark.parametrize("mode", ("value", "historical", "series"))
def test_earlier_rows_count_error_free_providers(earlier_builder, mode) -> None:
    sql = _query(earlier_builder, mode)

    if mode == "historical":
        assert (
            "CASE WHEN countIf(status = 'ERROR') > 0 "
            "THEN 0.0 ELSE 1.0 END AS is_error_free"
        ) in sql
        assert "ifNotFinite(avg(is_error_free), NULL) AS mean" in sql
    else:
        assert "uniqIf(provider, error_count = 0) / uniq(provider)" in sql
        assert "uniqIf(provider, error_count > 0)" not in sql


@pytest.mark.parametrize("mode", ("value", "historical", "series"))
def test_session_metric_still_counts_error_free_sessions(builder, mode) -> None:
    sql = _query(builder, mode, MonitorMetricTypeChoices.ERROR_FREE_SESSION_RATES)

    if mode == "historical":
        assert "is_error_free" in sql
    else:
        assert (
            "uniqIf(trace_session_id, error_count = 0) / uniq(trace_session_id)"
        ) in sql


def _monitor(metric_type: str = PROVIDER, **fields) -> SimpleNamespace:
    base = {
        "metric_type": metric_type,
        "project_id": PROJECT_ID,
        "filters": None,
        "metric": None,
        "threshold_metric_value": None,
        "threshold_rule": ThresholdRuleChoices.CURRENT,
    }
    base.update(fields)
    return SimpleNamespace(**base)


@pytest.mark.parametrize(
    ("fields", "error_free"),
    [
        ({"threshold_rule": ThresholdRuleChoices.EARLIER}, True),
        ({"threshold_rule": ThresholdRuleChoices.CURRENT}, False),
        # Another metric is never read on the error-free share.
        (
            {
                "metric_type": MonitorMetricTypeChoices.LLM_API_FAILURE_RATES,
                "threshold_rule": ThresholdRuleChoices.EARLIER,
            },
            False,
        ),
    ],
    ids=("earlier", "current", "other-metric"),
)
def test_worker_builder_reads_the_saved_meaning(fields, error_free) -> None:
    monitor = _monitor(**fields)

    assert alert_worker.counts_error_free_providers(monitor) is error_free
    builder = alert_worker.build_monitor_ch_builder(monitor)
    assert builder.provider_error_free is error_free


def test_monitor_without_a_rule_reads_the_share_with_errors() -> None:
    monitor = _monitor()
    del monitor.threshold_rule

    assert alert_worker.counts_error_free_providers(monitor) is False
