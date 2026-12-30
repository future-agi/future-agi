"""Which bound a confident monitor compares with its threshold."""

from types import SimpleNamespace

import pytest

from tracer.services.derived_metrics.integrations import monitor_comparison_value


def row(value=0.8, low=0.7, high=0.9, status="ok"):
    return {
        "value": value,
        "uncertainty": {"status": status, "ci_low": low, "ci_high": high},
    }


@pytest.mark.parametrize(
    "operator,expected", [("less_than", 0.9), ("greater_than", 0.7), ("equals", None)]
)
def test_confidence_uses_the_nearest_bound(operator, expected):
    monitor = SimpleNamespace(alert_when="confident", threshold_operator=operator)
    assert monitor_comparison_value(monitor, row()) == expected
    for invalid in (
        row(status="not_estimable"),
        row(low=None),
        row(low=float("nan")),
        row(low=1, high=0),
        row(value=None),
    ):
        assert monitor_comparison_value(monitor, invalid) is None
    monitor.alert_when = "point"
    assert monitor_comparison_value(monitor, row(status="not_estimable")) == 0.8
