import math
from collections import deque
from contextlib import contextmanager, nullcontext
from datetime import UTC, timedelta
from datetime import datetime as dt_datetime
from typing import Any

import structlog
from django.conf import settings
from django.db import DatabaseError, connection, transaction
from django.utils import timezone

from tracer.models.monitor import (
    ComparisonOperatorChoices,
    MonitorMetricTypeChoices,
    ThresholdCalculationMethodChoices,
    UserAlertMonitor,
)
from tracer.services.clickhouse.query_service import AnalyticsQueryService
from tracer.services.clickhouse.read_budget import (
    ReadDeadline,
    ReadDeadlineExceeded,
    is_read_budget_error,
)
from tracer.utils.monitor import (
    MONITOR_CH_SETTINGS,
    anomaly_baseline,
    anomaly_baseline_values,
    build_monitor_ch_builder,
    get_baseline_bucket_seconds,
    get_evaluation_window_seconds,
    get_interval_kind,
    judge_anomaly,
    percentage_change_threshold,
)
from tracer.utils.monitor_anomaly import (
    ANOMALY,
    INSUFFICIENT_HISTORY,
    NORMAL,
    aligned_history_window,
)

logger = structlog.get_logger(__name__)

MONITOR_GRAPH_WALL_MS = settings.INTERACTIVE_READ_DEFAULT_WALL_MS
MONITOR_GRAPH_CH_TIMEOUT_CAP_MS = settings.MONITOR_GRAPH_CH_TIMEOUT_CAP_MS
MONITOR_GRAPH_METADATA_PG_TIMEOUT_CAP_MS = (
    settings.MONITOR_GRAPH_METADATA_PG_TIMEOUT_CAP_MS
)


class MonitorGraphUnavailable(RuntimeError):
    """A monitor graph could not be read exactly inside its request wall."""


def start_monitor_graph_deadline() -> ReadDeadline:
    """Create the single wall clock shared by one monitor-graph request."""

    return ReadDeadline.start(MONITOR_GRAPH_WALL_MS)


def _execute_monitor_graph_pg_query_with_deadline(
    deadline: ReadDeadline,
    timeout_cap_ms: int | None,
    execute,
    sql,
    params,
    many,
    context,
):
    """Shrink PostgreSQL's per-statement timeout against the request wall."""

    timeout_ms = deadline.remaining_ms(timeout_cap_ms, floor_ms=1)
    context["cursor"].cursor.execute(
        "SELECT set_config('statement_timeout', %s, true)",
        (str(timeout_ms),),
    )
    result = execute(sql, params, many, context)
    deadline.remaining_ms(floor_ms=1)
    return result


@contextmanager
def monitor_graph_postgres_budget(
    deadline: ReadDeadline, timeout_cap_ms: int | None = None
):
    """Bound PostgreSQL metadata reads by the remaining graph deadline."""

    def execute_with_remaining_timeout(execute, sql, params, many, context):
        return _execute_monitor_graph_pg_query_with_deadline(
            deadline,
            timeout_cap_ms,
            execute,
            sql,
            params,
            many,
            context,
        )

    try:
        transaction_context = (
            transaction.atomic() if connection.vendor == "postgresql" else nullcontext()
        )
        with transaction_context:
            if connection.vendor == "postgresql":
                with connection.execute_wrapper(execute_with_remaining_timeout):
                    yield
            else:
                yield
        deadline.remaining_ms(floor_ms=1)
    except MonitorGraphUnavailable:
        raise
    except (DatabaseError, ReadDeadlineExceeded) as exc:
        raise MonitorGraphUnavailable(
            "Monitor graph PostgreSQL metadata read exceeded its request budget"
        ) from exc


def _build_monitor_graph_ch_builder(monitor, deadline: ReadDeadline):
    """Build the shared monitor query builder within the request deadline."""

    with monitor_graph_postgres_budget(
        deadline,
        timeout_cap_ms=MONITOR_GRAPH_METADATA_PG_TIMEOUT_CAP_MS,
    ):
        return build_monitor_ch_builder(monitor)


def _read_graph_rows(
    monitor: UserAlertMonitor,
    builder: Any,
    analytics: AnalyticsQueryService,
    start: dt_datetime,
    end: dt_datetime,
    bucket_seconds: int,
    deadline: ReadDeadline,
    *,
    null_on_no_spend: bool = False,
) -> list[dict[str, Any]]:
    """``{timestamp, value}`` per bucket, within the request deadline."""
    if monitor.metric_type == MonitorMetricTypeChoices.ANNOTATION_SCORE:
        with monitor_graph_postgres_budget(deadline):
            return builder.series(_as_aware(start), _as_aware(end), bucket_seconds)  # type: ignore[no-any-return]  # builder is Any
    query, params = builder.build_time_series_query(
        monitor.metric_type,
        start,
        end,
        bucket_seconds,
        **({"null_on_no_spend": True} if null_on_no_spend else {}),
    )
    result = analytics.execute_ch_query(
        query,
        params,
        timeout_ms=deadline.remaining_ms(MONITOR_GRAPH_CH_TIMEOUT_CAP_MS, floor_ms=1),
        # A result that arrives after the request wall is refused by the
        # caller, so the server stops reading there.
        server_execution_cap_ms=deadline.remaining_ms(floor_ms=1),
        settings=MONITOR_CH_SETTINGS,
    )
    return result.data  # type: ignore[no-any-return]  # untyped rows


def _format_ch_time_series(data: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Format ClickHouse time-series rows to the expected output format."""
    result = []
    for row in data:
        ts = row.get("timestamp")
        value = row.get("value")
        if ts is not None:
            ts_str = ts.isoformat() if hasattr(ts, "isoformat") else str(ts)
            result.append(
                {
                    "timestamp": ts_str,
                    "value": value if value is not None else 0,
                }
            )
    return result


_STATUS_RANK = {"insufficient_data": 0, "healthy": 1, "warning": 2, "critical": 3}


def _parse_point_timestamp(value: Any) -> dt_datetime:
    if isinstance(value, dt_datetime):
        ts = value
    else:
        ts = dt_datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return _as_aware(ts)


def _display_bucket_key(timestamp: Any, display_seconds: int) -> int:
    return int(_parse_point_timestamp(timestamp).timestamp()) // display_seconds


def _peak_per_display_bucket(
    points: list[dict[str, Any]], display_seconds: int, operator: str
) -> list[int]:
    """Index of the worst evaluation window (max for greater_than, min for
    less_than) in each display bucket, in time order."""
    take_min = operator == ComparisonOperatorChoices.LESS_THAN
    best_by_bucket: dict[int, tuple[int, float]] = {}
    for idx, point in enumerate(points):
        bucket_key = _display_bucket_key(point["timestamp"], display_seconds)
        val = point["value"] if point["value"] is not None else 0
        prev = best_by_bucket.get(bucket_key)
        if prev is None or (val < prev[1] if take_min else val > prev[1]):
            best_by_bucket[bucket_key] = (idx, val)
    return [best_by_bucket[key][0] for key in sorted(best_by_bucket)]


# Visualization-only bucket adaptation. Alert evaluation continues to use the
# monitor's configured alert_frequency via _get_frequency_seconds. Averaged
# metrics (rates, latency, eval scores) query at the adapted display bucket;
# additive metrics query per evaluation window and fold into display buckets
# using each bucket's worst window (see _ADDITIVE_GRAPH_METRICS).
MONITOR_GRAPH_MAX_BUCKETS = 96
MONITOR_GRAPH_BUCKET_STEPS: tuple[int, ...] = (
    5 * 60,  # 5m
    15 * 60,  # 15m
    30 * 60,  # 30m
    60 * 60,  # 1h
    2 * 60 * 60,  # 2h
    4 * 60 * 60,  # 4h
    6 * 60 * 60,  # 6h
    12 * 60 * 60,  # 12h
    24 * 60 * 60,  # 1d
    7 * 24 * 60 * 60,  # 7d
)

# Metrics whose graph point is a sum or count over its bucket. A wider bucket
# would add up several evaluation windows and draw it against a threshold set
# for one window, so these always graph one bucket per evaluation window.
_ADDITIVE_GRAPH_METRICS: tuple[str, ...] = (
    MonitorMetricTypeChoices.COUNT_OF_ERRORS,
    MonitorMetricTypeChoices.TOKEN_USAGE,
    MonitorMetricTypeChoices.DAILY_TOKENS_SPENT,
    MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT,
    MonitorMetricTypeChoices.DAILY_COST,
)


def _as_aware(value: dt_datetime) -> dt_datetime:
    """``value`` made timezone-aware (default timezone) when it is naive."""
    return timezone.make_aware(value) if timezone.is_naive(value) else value


def _get_frequency_seconds(monitor: UserAlertMonitor) -> int:
    """Returns the frequency in seconds for a given monitor.

    DAILY/MONTHLY metrics are evaluated over a trailing day/30 days whatever
    the alert_frequency (``_get_metric_value``), so they graph per day/month.
    """
    return get_evaluation_window_seconds(monitor)


def _get_display_bucket_seconds(
    monitor: UserAlertMonitor,
    start: dt_datetime,
    end: dt_datetime,
    requested_bucket_seconds: int | None = None,
) -> int:
    """Choose a range-appropriate display bucket size without altering the
    monitor's evaluation frequency. Never shrinks below the monitor's base
    frequency, and scales up cleanly for Today (24h), 7D, 30D, and longer views.
    """
    base_frequency = _get_frequency_seconds(monitor)
    if not base_frequency:
        return 0

    # The views pass bounds as parsed (naive or aware) next to timezone.now().
    span_seconds = max(0, int((_as_aware(end) - _as_aware(start)).total_seconds()))
    adapted = base_frequency
    if span_seconds > 0:
        min_bucket = (
            span_seconds + MONITOR_GRAPH_MAX_BUCKETS - 1
        ) // MONITOR_GRAPH_MAX_BUCKETS
        chosen = None
        for step in MONITOR_GRAPH_BUCKET_STEPS:
            if step >= min_bucket:
                chosen = step
                break
        if chosen is None:
            # Beyond 96 weeks: round up to whole days so the interval stays bounded.
            day = 24 * 60 * 60
            chosen = ((min_bucket + day - 1) // day) * day
        adapted = max(base_frequency, chosen)

    if requested_bucket_seconds is not None and requested_bucket_seconds > 0:
        max_step = max(adapted, MONITOR_GRAPH_BUCKET_STEPS[-1])
        adapted = max(adapted, min(requested_bucket_seconds, max_step))

    return adapted


def _get_graph_bucket_seconds(
    monitor: UserAlertMonitor,
    start: dt_datetime,
    end: dt_datetime,
    requested_bucket_seconds: int | None = None,
) -> int:
    """Choose the ClickHouse query bucket size without altering the monitor's
    evaluation frequency.

    Additive metrics (counts, token and cost sums) always query at the base
    frequency so each queried row is one evaluation window comparable with the
    monitor's thresholds; longer ranges fold those windows into display
    buckets using each bucket's worst window.
    """
    base_frequency = _get_frequency_seconds(monitor)
    if not base_frequency:
        return 0
    if monitor.metric_type in _ADDITIVE_GRAPH_METRICS:
        return base_frequency
    return _get_display_bucket_seconds(
        monitor,
        start,
        end,
        requested_bucket_seconds=requested_bucket_seconds,
    )


def get_graph_data(
    monitor: UserAlertMonitor,
    time_window_start: dt_datetime | None = None,
    time_window_end: dt_datetime | None = None,
    *,
    bucket_seconds: int | None = None,
    deadline: ReadDeadline | None = None,
) -> list[dict[str, Any]] | dict[str, Any]:
    """Time-series graph data for a monitor, from ClickHouse."""
    deadline = deadline or start_monitor_graph_deadline()
    try:
        deadline.remaining_ms(floor_ms=1)
    except ReadDeadlineExceeded as exc:
        raise MonitorGraphUnavailable(
            "Monitor graph request deadline was exhausted"
        ) from exc

    if monitor.threshold_type == ThresholdCalculationMethodChoices.ANOMALY_DETECTION:
        return get_anomaly_metric_graph_data(
            monitor, time_window_start, time_window_end, deadline=deadline
        )
    if monitor.threshold_type == ThresholdCalculationMethodChoices.STATIC:
        return get_static_metric_graph_data(
            monitor,
            time_window_start,
            time_window_end,
            bucket_seconds=bucket_seconds,
            deadline=deadline,
        )
    elif monitor.threshold_type == ThresholdCalculationMethodChoices.PERCENTAGE_CHANGE:
        return get_percentage_change_metric_graph_data(
            monitor,
            time_window_start,
            time_window_end,
            bucket_seconds=bucket_seconds,
            deadline=deadline,
        )
    else:
        raise ValueError(f"Unsupported threshold type: {monitor.threshold_type}")


def get_static_metric_graph_data(
    monitor: UserAlertMonitor,
    time_window_start: dt_datetime | None = None,
    time_window_end: dt_datetime | None = None,
    *,
    bucket_seconds: int | None = None,
    deadline: ReadDeadline | None = None,
) -> list[dict[str, Any]]:
    """Bucketed time-series for a static-threshold monitor. Raises on CH errors."""
    deadline = deadline or start_monitor_graph_deadline()
    effective_end = time_window_end or timezone.now()
    effective_start = time_window_start or (effective_end - timedelta(days=7))
    frequency_seconds = _get_graph_bucket_seconds(
        monitor,
        effective_start,
        effective_end,
        requested_bucket_seconds=bucket_seconds,
    )
    if not frequency_seconds:
        return []
    display_seconds = _get_display_bucket_seconds(
        monitor,
        effective_start,
        effective_end,
        requested_bucket_seconds=bucket_seconds,
    )
    analytics = AnalyticsQueryService()

    try:
        builder = _build_monitor_graph_ch_builder(monitor, deadline)
        rows = _read_graph_rows(
            monitor,
            builder,
            analytics,
            effective_start,
            effective_end,
            frequency_seconds,
            deadline,
        )
        if hasattr(builder, "validate_result"):
            builder.validate_result()
        graph_data = _format_ch_time_series(rows)
        if display_seconds > frequency_seconds and graph_data:
            kept_indices = _peak_per_display_bucket(
                graph_data, display_seconds, monitor.threshold_operator
            )
            folded = []
            for idx in kept_indices:
                point = graph_data[idx]
                bucket_key = _display_bucket_key(point["timestamp"], display_seconds)
                bucket_start = dt_datetime.fromtimestamp(
                    bucket_key * display_seconds, tz=UTC
                ).isoformat()
                folded.append({"timestamp": bucket_start, "value": point["value"]})
            graph_data = folded
        deadline.remaining_ms(floor_ms=1)
        return graph_data
    except MonitorGraphUnavailable:
        raise
    except Exception as exc:
        if is_read_budget_error(exc):
            raise MonitorGraphUnavailable(
                "Monitor graph ClickHouse read exceeded its request budget"
            ) from exc
        try:
            deadline.remaining_ms(floor_ms=1)
        except ReadDeadlineExceeded as deadline_exc:
            raise MonitorGraphUnavailable(
                "Monitor graph request deadline was exhausted"
            ) from deadline_exc
        raise


def _bucket_status(
    monitor: UserAlertMonitor,
    current_value: float,
    historical_mean: float,
    sign: int,
) -> str:
    """critical/warning/healthy for a bucket against the same percentage-of-mean
    thresholds the evaluator uses (a zero mean gives a threshold of zero)."""
    warning_percent = monitor.warning_threshold_value or 0
    critical_percent = monitor.critical_threshold_value or 0
    critical_threshold = percentage_change_threshold(
        historical_mean, critical_percent, sign
    )
    warning_threshold = percentage_change_threshold(
        historical_mean, warning_percent, sign
    )
    if monitor.critical_threshold_value is not None and _compare(
        current_value, monitor.threshold_operator, critical_threshold
    ):
        return "critical"
    if monitor.warning_threshold_value is not None and _compare(
        current_value, monitor.threshold_operator, warning_threshold
    ):
        return "warning"
    return "healthy"


def _process_percentage_change_buckets(
    all_buckets: list[dict[str, Any]],
    monitor: UserAlertMonitor,
    time_window_start: dt_datetime | None,
    frequency_delta: timedelta,
    auto_threshold_time_window: timedelta,
    eval_band: tuple[float, float] | None = None,
) -> dict[str, Any]:
    """Processes aggregated buckets to generate graph and alert data.

    When ``eval_band`` (the evaluator's own mean/stddev from
    ``build_historical_stats_query``) is supplied, the alert bars use it so the
    preview matches what the evaluator would actually fire. Otherwise it falls
    back to a rolling per-bucket band (used only when the evaluator stats are
    unavailable, e.g. no history).
    """
    graph_data = []
    alert_bar_data = []
    historical_window: deque[dict[str, Any]] = deque()

    op = monitor.threshold_operator
    sign = 1 if op == ComparisonOperatorChoices.GREATER_THAN else -1

    comparison_time_window_start = _ensure_timezone_aware(time_window_start)

    for bucket in all_buckets:
        current_timestamp = bucket["timestamp"]
        current_value = bucket["value"] if bucket["value"] is not None else 0

        current_timestamp = _ensure_timezone_aware(current_timestamp)

        if eval_band is not None:
            status = _bucket_status(monitor, current_value, eval_band[0], sign)
        else:
            while (
                historical_window
                and current_timestamp - historical_window[0]["timestamp"]
                >= auto_threshold_time_window
            ):
                historical_window.popleft()

            historical_values = [
                b["value"] for b in historical_window if b["value"] is not None
            ]

            status = "insufficient_data"
            if len(historical_values) > 1:
                status = _bucket_status(
                    monitor,
                    current_value,
                    sum(historical_values) / len(historical_values),
                    sign,
                )

        # Add to results only if inside the requested time window
        if (
            comparison_time_window_start is None
            or current_timestamp >= comparison_time_window_start
        ):
            graph_data.append(
                {"timestamp": current_timestamp.isoformat(), "value": current_value}
            )
            end_timestamp = current_timestamp + frequency_delta
            alert_bar_data.append(
                {
                    "start_timestamp": current_timestamp.isoformat(),
                    "end_timestamp": end_timestamp.isoformat(),
                    "status": status,
                }
            )

        # Add current bucket to historical window for the next iteration
        historical_window.append(bucket)

    return {"graph_data": graph_data, "alert_bar_data": alert_bar_data}


def get_percentage_change_metric_graph_data(
    monitor: UserAlertMonitor,
    time_window_start: dt_datetime | None = None,
    time_window_end: dt_datetime | None = None,
    *,
    bucket_seconds: int | None = None,
    deadline: ReadDeadline | None = None,
) -> dict[str, Any]:
    """Graph + alert-bar data for a percentage-change monitor. Raises on CH errors."""
    deadline = deadline or start_monitor_graph_deadline()
    auto_threshold_time_window = timedelta(minutes=monitor.auto_threshold_time_window)

    effective_end = time_window_end or timezone.now()
    display_start = time_window_start or (effective_end - timedelta(days=7))
    frequency_seconds = _get_graph_bucket_seconds(
        monitor,
        display_start,
        effective_end,
        requested_bucket_seconds=bucket_seconds,
    )
    if not frequency_seconds:
        return {"graph_data": [], "alert_bar_data": []}
    display_seconds = _get_display_bucket_seconds(
        monitor,
        display_start,
        effective_end,
        requested_bucket_seconds=bucket_seconds,
    )
    analytics = AnalyticsQueryService()

    extended_start = None
    if time_window_start:
        extended_start = time_window_start - auto_threshold_time_window

    try:
        builder = _build_monitor_graph_ch_builder(monitor, deadline)
        ts_start = extended_start or (effective_end - timedelta(days=30))
        rows = _read_graph_rows(
            monitor,
            builder,
            analytics,
            ts_start,
            effective_end,
            frequency_seconds,
            deadline,
        )
        deadline.remaining_ms(floor_ms=1)

        all_buckets = _aware_buckets(rows)

        if not all_buckets:
            return {"graph_data": [], "alert_bar_data": []}

        frequency_delta = timedelta(seconds=frequency_seconds)
        # Use the evaluator's own band so preview and firing remain identical.
        eval_band = _evaluator_percentage_band(
            monitor,
            builder,
            analytics,
            hist_end=effective_end - frequency_delta,
            auto_threshold_time_window=auto_threshold_time_window,
            deadline=deadline,
        )
        graph_data = _process_percentage_change_buckets(
            all_buckets,
            monitor,
            time_window_start,
            frequency_delta,
            auto_threshold_time_window,
            eval_band=eval_band,
        )
        if display_seconds > frequency_seconds and graph_data["graph_data"]:
            points = graph_data["graph_data"]
            bars = graph_data["alert_bar_data"]
            kept_indices = _peak_per_display_bucket(
                points, display_seconds, monitor.threshold_operator
            )
            worst_status: dict[int, str] = {}
            for point, bar in zip(points, bars, strict=True):
                bucket_key = _display_bucket_key(point["timestamp"], display_seconds)
                status = bar["status"]
                prev_status = worst_status.get(bucket_key)
                rank = _STATUS_RANK.get(status, 0)
                if prev_status is None or rank > _STATUS_RANK.get(prev_status, 0):
                    worst_status[bucket_key] = status
            folded_points = []
            folded_bars = []
            display_delta = timedelta(seconds=display_seconds)
            for idx in kept_indices:
                point = points[idx]
                bucket_key = _display_bucket_key(point["timestamp"], display_seconds)
                bucket_start = dt_datetime.fromtimestamp(
                    bucket_key * display_seconds, tz=UTC
                )
                start_iso = bucket_start.isoformat()
                folded_points.append({"timestamp": start_iso, "value": point["value"]})
                folded_bars.append(
                    {
                        "start_timestamp": start_iso,
                        "end_timestamp": (bucket_start + display_delta).isoformat(),
                        "status": worst_status[bucket_key],
                    }
                )
            graph_data = {"graph_data": folded_points, "alert_bar_data": folded_bars}
        deadline.remaining_ms(floor_ms=1)
        return graph_data
    except MonitorGraphUnavailable:
        raise
    except Exception as exc:
        if is_read_budget_error(exc):
            raise MonitorGraphUnavailable(
                "Monitor graph ClickHouse read exceeded its request budget"
            ) from exc
        try:
            deadline.remaining_ms(floor_ms=1)
        except ReadDeadlineExceeded as deadline_exc:
            raise MonitorGraphUnavailable(
                "Monitor graph request deadline was exhausted"
            ) from deadline_exc
        raise


def _aware_buckets(rows) -> list[dict[str, Any]]:
    """The rows that have a time, with it timezone-aware."""
    buckets = []
    for row in rows:
        ts = row.get("timestamp")
        if ts is None:
            continue
        if isinstance(ts, str):
            ts = dt_datetime.fromisoformat(ts.replace("Z", "+00:00"))
        # NULL values stay None; coercion/filtering happens downstream.
        buckets.append(
            {"timestamp": _ensure_timezone_aware(ts), "value": row.get("value")}
        )
    return buckets


_ANOMALY_BAR_STATUS = {
    ANOMALY: "critical",
    NORMAL: "healthy",
    INSUFFICIENT_HISTORY: "insufficient_data",
}


def get_anomaly_metric_graph_data(
    monitor: UserAlertMonitor,
    time_window_start: dt_datetime | None = None,
    time_window_end: dt_datetime | None = None,
    *,
    deadline: ReadDeadline | None = None,
) -> dict[str, Any]:
    """One point per evaluation period, each judged against the buckets before
    it with the worker's own rule. Raises on CH errors."""
    from tracer.services.clickhouse.query_builders.monitor_metrics import (
        NULL_ON_NO_SPEND_METRICS,
    )

    deadline = deadline or start_monitor_graph_deadline()
    period_seconds = _get_frequency_seconds(monitor)
    if not period_seconds:
        return {"graph_data": [], "alert_bar_data": []}
    period = timedelta(seconds=period_seconds)
    baseline = anomaly_baseline(monitor)
    history_span = timedelta(seconds=baseline.bucket_seconds * baseline.buckets)
    end = _as_aware(time_window_end or timezone.now())
    measured_until = min(end, timezone.now())
    display_start = _as_aware(time_window_start or (end - timedelta(days=7)))
    first_period, _ = aligned_history_window(display_start, period_seconds, 0)
    read_start = first_period - history_span

    try:
        builder = _build_monitor_graph_ch_builder(monitor, deadline)
        buckets = _aware_buckets(
            _read_graph_rows(
                monitor,
                builder,
                AnalyticsQueryService(),
                read_start,
                end,
                baseline.bucket_seconds,
                deadline,
                null_on_no_spend=monitor.metric_type in NULL_ON_NO_SPEND_METRICS,
            )
        )
        deadline.remaining_ms(floor_ms=1)
    except MonitorGraphUnavailable:
        raise
    except Exception as exc:
        if is_read_budget_error(exc):
            raise MonitorGraphUnavailable(
                "Monitor graph read exceeded its request budget"
            ) from exc
        raise

    # What each period measured; a 30-day total is the sum of its days.
    measured: dict[dt_datetime, float] = {}
    for bucket in buckets:
        # A period in which nothing was measured is a gap, not a zero.
        if bucket["value"] is None:
            continue
        start, _ = aligned_history_window(bucket["timestamp"], period_seconds, 0)
        before = measured.get(start, 0) if baseline.rolling else 0
        measured[start] = before + bucket["value"]

    graph_data, alert_bar_data = [], []
    past: deque[dict[str, Any]] = deque()
    unread = deque(buckets)
    for start, value in sorted(measured.items()):
        while unread and unread[0]["timestamp"] < start:
            past.append(unread.popleft())
        while past and past[0]["timestamp"] < start - history_span:
            past.popleft()
        if start < first_period:
            continue
        status = "insufficient_data"
        # The period still running holds only part of its value.
        if start + period <= measured_until:
            history = anomaly_baseline_values(
                baseline, past, start - history_span, start
            )
            status = _ANOMALY_BAR_STATUS[judge_anomaly(monitor, value, history).state]
        graph_data.append({"timestamp": start.isoformat(), "value": value})
        alert_bar_data.append(
            {
                "start_timestamp": start.isoformat(),
                "end_timestamp": (start + period).isoformat(),
                "status": status,
            }
        )
    return {"graph_data": graph_data, "alert_bar_data": alert_bar_data}


def _evaluator_percentage_band(
    monitor: UserAlertMonitor,
    builder: Any,
    analytics: AnalyticsQueryService,
    hist_end: dt_datetime,
    auto_threshold_time_window: timedelta,
    deadline: ReadDeadline,
) -> tuple[float, float] | None:
    """The (mean, stddev) the evaluator uses for its threshold, for the
    historical window ending at ``hist_end``. Returns None when unavailable
    (no history / non-finite), so the caller falls back to the rolling band.
    """
    hist_start = hist_end - auto_threshold_time_window
    if monitor.metric_type == MonitorMetricTypeChoices.ANNOTATION_SCORE:
        with monitor_graph_postgres_budget(deadline):
            mean, stddev = builder.stats(_as_aware(hist_start), _as_aware(hist_end))
        return None if mean is None or stddev is None else (mean, stddev)
    query, params = builder.build_historical_stats_query(
        monitor.metric_type,
        hist_start,
        hist_end,
        interval_kind=get_interval_kind(monitor),
        bucket_seconds=get_baseline_bucket_seconds(monitor),
    )
    result = analytics.execute_ch_query(
        query,
        params,
        timeout_ms=deadline.remaining_ms(MONITOR_GRAPH_CH_TIMEOUT_CAP_MS, floor_ms=1),
        server_execution_cap_ms=deadline.remaining_ms(floor_ms=1),
        settings=MONITOR_CH_SETTINGS,
    )
    deadline.remaining_ms(floor_ms=1)
    if not result.data:
        return None
    mean = result.data[0].get("mean")
    stddev = result.data[0].get("stddev")
    if (
        mean is None
        or stddev is None
        or not math.isfinite(mean)
        or not math.isfinite(stddev)
    ):
        return None
    return mean, stddev


def _compare(value: float, op: str, threshold: float) -> bool:
    """Helper to perform comparison based on operator."""
    if op == ComparisonOperatorChoices.GREATER_THAN:
        return value > threshold
    if op == ComparisonOperatorChoices.LESS_THAN:
        return value < threshold
    return False


def _ensure_timezone_aware(dt: dt_datetime | None) -> dt_datetime | None:
    """Make a datetime timezone-aware if naive."""
    if dt and timezone.is_naive(dt):
        return timezone.make_aware(dt)
    return dt
