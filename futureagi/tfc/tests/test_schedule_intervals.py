"""Unit tests for E2E-overridable Temporal and CDC schedule intervals."""

from __future__ import annotations

import importlib

import pytest
from django.core.exceptions import ImproperlyConfigured

from tfc.temporal.schedules import outbox_cdc, tracer
from tracer.services.clickhouse import oss_cdc_setup


def _tracer_intervals() -> dict[str, int | None]:
    reloaded = importlib.reload(tracer)
    return {
        item.schedule_id: item.interval_seconds for item in reloaded.TRACER_SCHEDULES
    }


def test_tracer_schedule_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "FI_SCHEDULE_PROCESS_INLINE_EVALS_SECONDS",
        "FI_SCHEDULE_CHECK_ALERTS_SECONDS",
        "FI_SCHEDULE_DRAIN_FEED_ALERTS_SECONDS",
        "FI_SCHEDULE_RUN_EVALS_ON_SPANS_SECONDS",
        "FI_SCHEDULE_DISPATCH_DERIVED_METRICS_SECONDS",
    ):
        monkeypatch.delenv(var, raising=False)
    intervals = _tracer_intervals()
    assert intervals["process-inline-evals"] == 10
    assert intervals["check-alerts"] == 60
    assert intervals["drain-feed-alerts"] == 30
    assert intervals["run-evals-on-spans"] == 10
    assert intervals["dispatch-derived-metrics"] == 60


def test_tracer_schedule_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FI_SCHEDULE_PROCESS_INLINE_EVALS_SECONDS", "3")
    monkeypatch.setenv("FI_SCHEDULE_CHECK_ALERTS_SECONDS", "10")
    monkeypatch.setenv("FI_SCHEDULE_DRAIN_FEED_ALERTS_SECONDS", "3")
    monkeypatch.setenv("FI_SCHEDULE_RUN_EVALS_ON_SPANS_SECONDS", "3")
    monkeypatch.setenv("FI_SCHEDULE_DISPATCH_DERIVED_METRICS_SECONDS", "10")
    try:
        intervals = _tracer_intervals()
        assert intervals["process-inline-evals"] == 3
        assert intervals["check-alerts"] == 10
        assert intervals["drain-feed-alerts"] == 3
        assert intervals["run-evals-on-spans"] == 3
        assert intervals["dispatch-derived-metrics"] == 10
    finally:
        for var in (
            "FI_SCHEDULE_PROCESS_INLINE_EVALS_SECONDS",
            "FI_SCHEDULE_CHECK_ALERTS_SECONDS",
            "FI_SCHEDULE_DRAIN_FEED_ALERTS_SECONDS",
            "FI_SCHEDULE_RUN_EVALS_ON_SPANS_SECONDS",
            "FI_SCHEDULE_DISPATCH_DERIVED_METRICS_SECONDS",
        ):
            monkeypatch.delenv(var, raising=False)
        importlib.reload(tracer)


@pytest.mark.parametrize("bad", ["0", "-5", "abc"])
def test_tracer_schedule_rejects_invalid_interval(
    monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    monkeypatch.setenv("FI_SCHEDULE_DRAIN_FEED_ALERTS_SECONDS", bad)
    try:
        with pytest.raises(ImproperlyConfigured):
            importlib.reload(tracer)
    finally:
        monkeypatch.delenv("FI_SCHEDULE_DRAIN_FEED_ALERTS_SECONDS", raising=False)
        importlib.reload(tracer)


def test_outbox_cdc_drain_default_and_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FI_OUTBOX_CDC_DRAIN_SECONDS", raising=False)
    drain = next(
        s
        for s in outbox_cdc.outbox_cdc_schedules()
        if s.schedule_id == outbox_cdc.DRAIN_SCHEDULE_ID
    )
    assert drain.interval_seconds == 10

    monkeypatch.setenv("FI_OUTBOX_CDC_DRAIN_SECONDS", "2")
    drain_fast = next(
        s
        for s in outbox_cdc.outbox_cdc_schedules()
        if s.schedule_id == outbox_cdc.DRAIN_SCHEDULE_ID
    )
    assert drain_fast.interval_seconds == 2

    monkeypatch.setenv("FI_OUTBOX_CDC_DRAIN_SECONDS", "0")
    with pytest.raises(ImproperlyConfigured):
        outbox_cdc.outbox_cdc_schedules()


def test_peerdb_idle_timeout_default_and_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PEERDB_IDLE_TIMEOUT_SECONDS", raising=False)
    assert oss_cdc_setup._idle_timeout_seconds() == "10"

    monkeypatch.setenv("PEERDB_IDLE_TIMEOUT_SECONDS", "2")
    assert oss_cdc_setup._idle_timeout_seconds() == "2"

    for bad in ("0", "-1", "2s", "abc"):
        monkeypatch.setenv("PEERDB_IDLE_TIMEOUT_SECONDS", bad)
        with pytest.raises(oss_cdc_setup.SetupError):
            oss_cdc_setup._idle_timeout_seconds()
