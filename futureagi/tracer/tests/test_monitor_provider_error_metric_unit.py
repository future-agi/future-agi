"""Service provider error rate counts providers with errors, as its name says.

A monitor still marked "earlier" (saved before the threshold update and not
converted) keeps the share of providers with no errors, the meaning its saved
numbers are in. These exercise the real SQL builder without executing a query.
"""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from tracer.models.monitor import MonitorMetricTypeChoices, ThresholdRuleChoices
from tracer.services.trajectdb.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilder,
)
from tracer.utils import monitor as alert_worker

pytestmark = pytest.mark.unit

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
START = datetime(2026, 8, 10, 10, tzinfo=UTC)
END = datetime(2026, 8, 10, 11, tzinfo=UTC)
FREQUENCY_SECONDS = 300
PROVIDER = MonitorMetricTypeChoices.SERVICE_PROVIDER_ERROR_RATES
MODES = ("value", "historical", "series")
HAS_ERROR = "countIf(status IN ('ERROR', 'error')) > 0"


def _query(
    mode: str, metric_type: str = PROVIDER, *, provider_error_free: bool = False
) -> str:
    builder = MonitorMetricsQueryBuilder(
        project_id=PROJECT_ID,
        filters={"observation_type": "llm"},
        provider_error_free=provider_error_free,
    )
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


@pytest.mark.parametrize("mode", MODES)
def test_provider_rate_counts_providers_with_any_error(mode) -> None:
    sql = _query(mode)

    # One ERROR among any number of successful spans makes that provider count.
    # The denominator is distinct providers.
    assert f"provider, if({HAS_ERROR}, 1.0, 0.0) AS unit" in sql
    assert "provider != ''" in sql
    assert "avg(unit)" in sql


@pytest.mark.parametrize("mode", MODES)
def test_earlier_rows_count_error_free_providers(mode) -> None:
    sql = _query(mode, provider_error_free=True)

    assert f"provider, 1.0 - if({HAS_ERROR}, 1.0, 0.0) AS unit" in sql


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("provider_error_free", (False, True))
def test_session_metric_still_counts_error_free_sessions(
    mode, provider_error_free
) -> None:
    sql = _query(
        mode,
        MonitorMetricTypeChoices.ERROR_FREE_SESSION_RATES,
        provider_error_free=provider_error_free,
    )

    assert f"session_id, if({HAS_ERROR}, 0.0, 1.0) AS unit" in sql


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
