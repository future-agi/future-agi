from __future__ import annotations

from temporalio.runtime import PrometheusConfig, Runtime, TelemetryConfig

from tfc.logging.temporal import get_logger

log = get_logger(__name__)

_HISTOGRAM_BUCKET_OVERRIDES: dict[str, list[float]] = {
    # Unprefixed Core SDK instrument names; TelemetryConfig.metric_prefix adds "temporal_".
    "activity_schedule_to_start_latency": [
        0.1,
        0.25,
        0.5,
        1.0,
        2.5,
        5.0,
        10.0,
        20.0,
        30.0,
        60.0,
        120.0,
        300.0,
    ],
    "workflow_task_schedule_to_start_latency": [
        0.05,
        0.1,
        0.25,
        0.5,
        1.0,
        2.5,
        5.0,
        10.0,
        20.0,
        30.0,
        60.0,
    ],
}


def build_temporal_runtime(bind_address: str | None) -> Runtime | None:
    """Build a Temporal SDK Runtime exposing Prometheus metrics, or None if disabled/invalid."""
    address = (bind_address or "").strip()
    if not address:
        return None
    try:
        return Runtime(
            telemetry=TelemetryConfig(
                metrics=PrometheusConfig(
                    bind_address=address,
                    durations_as_seconds=True,
                    counters_total_suffix=True,
                    unit_suffix=True,
                    histogram_bucket_overrides=_HISTOGRAM_BUCKET_OVERRIDES,
                )
            )
        )
    except (OSError, RuntimeError, ValueError) as exc:
        log.error(
            "temporal_metrics_prometheus_bind_failed",
            bind_address=address,
            error=str(exc),
        )
        return None
