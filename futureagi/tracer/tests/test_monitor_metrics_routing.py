"""MONITOR_METRICS v1/v2 dispatch across routing modes."""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.test import override_settings

from tracer.services.clickhouse.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilder,
)
from tracer.services.clickhouse.v2.dispatch import get_query_builder_class
from tracer.services.clickhouse.v2.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilderV2,
)


def _routing(**overrides: Any) -> Any:
    # Preserve non-routing keys (connection config) from the real settings.
    base = {
        **settings.CLICKHOUSE_V2,
        "QUERY_TYPES_V2_PRIMARY": "",
        "QUERY_TYPES_V2_ONLY": "",
        "QUERY_TYPES_SHADOW": "",
        "QUERY_TYPES_DISABLED": "",
    }
    base.update(overrides)
    return override_settings(CLICKHOUSE_V2=base)


def test_default_routes_v1() -> None:
    with _routing():
        assert get_query_builder_class("MONITOR_METRICS") is MonitorMetricsQueryBuilder


def test_shadow_still_returns_v1() -> None:
    with _routing(QUERY_TYPES_SHADOW="monitor_metrics"):
        assert get_query_builder_class("MONITOR_METRICS") is MonitorMetricsQueryBuilder


def test_v2_primary_routes_v2() -> None:
    with _routing(QUERY_TYPES_V2_PRIMARY="monitor_metrics"):
        assert (
            get_query_builder_class("MONITOR_METRICS") is MonitorMetricsQueryBuilderV2
        )


def test_v2_only_routes_v2() -> None:
    with _routing(QUERY_TYPES_V2_ONLY="monitor_metrics"):
        assert (
            get_query_builder_class("MONITOR_METRICS") is MonitorMetricsQueryBuilderV2
        )


def test_annotation_score_monitor_raises_config_error_and_logs_misconfigured() -> None:
    import uuid
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    import pytest

    from tracer.models.monitor import (
        UNSUPPORTED_ALERT_METRIC_TYPE_MESSAGE,
        MonitorMetricTypeChoices,
    )
    from tracer.utils.monitor import (
        MonitorConfigError,
        build_monitor_ch_builder,
        process_monitor_task,
    )

    fake_monitor: Any = SimpleNamespace(
        id=uuid.uuid4(),
        name="Legacy feedback alert",
        project_id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        metric_type=MonitorMetricTypeChoices.ANNOTATION_SCORE.value,
        alert_frequency=5,
        is_mute=False,
        deleted=False,
    )

    with pytest.raises(MonitorConfigError, match=UNSUPPORTED_ALERT_METRIC_TYPE_MESSAGE):
        build_monitor_ch_builder(fake_monitor)

    fake_logger = MagicMock()
    with (
        patch(
            "tracer.utils.monitor.UserAlertMonitor.objects.get",
            return_value=fake_monitor,
        ),
        patch("tracer.utils.monitor.logger", fake_logger),
    ):
        process_monitor_task(str(fake_monitor.id), "2026-12-27T00:00:00Z")

    warning_events = [call.args[0] for call in fake_logger.warning.call_args_list]
    info_events = [call.args[0] for call in fake_logger.info.call_args_list]
    assert "monitor_misconfigured" in warning_events
    assert "monitor_no_data" not in info_events
    assert "monitor_no_data" not in warning_events
