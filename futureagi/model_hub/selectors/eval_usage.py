from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any
from uuid import UUID

from django.utils import timezone

from model_hub.selectors.usage_ledger import (
    CONFIG_JSON,
    CREATED_NS,
    USAGE_TABLE,
    is_ledger_budget_error,
    ledger_scope,
)
from tfc.constants.api_calls import APICallStatusChoices
from tracer.services.exact_aggregation_cache import exact_refresh_state
from tracer.services.read_deadlines import ReadDeadline
from tracer.services.trajectdb import TrajectDbQueryService, is_read_unavailable_error
from tracer.services.trajectdb.query_builders.base import datetime_to_ns
from tracer.services.trajectdb.trace_project_scope import live_trace_project_sets_sql

if TYPE_CHECKING:
    from accounts.models.organization import Organization

READ_TIMEOUT_MS = 9_500
MAX_PAGE_SIZE = 100
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_NS_PER_MINUTE = 60 * 10**9


@dataclass(frozen=True)
class EvalUsageLog:
    log_id: str
    config: dict[str, Any]
    status: str
    created_at: datetime | None


@dataclass(frozen=True)
class EvalUsageChartBucket:
    bucket: datetime
    calls: int
    avg_duration: float | None
    avg_score: float | None
    pass_count: int
    fail_count: int


class EvalUsageReadCompleteness(StrEnum):
    """Whether returned fields are exact and unsampled.

    ``COMPLETE`` does not say that the total, the chart and the page are of one
    snapshot: they are separate statements, and a run can land between them.
    """

    COMPLETE = "complete"
    DEGRADED = "degraded"


class EvalUsageReadErrorCode(StrEnum):
    DEADLINE_EXCEEDED = "deadline_exceeded"
    QUERY_FAILED = "query_failed"


class EvalUsageReadError(RuntimeError):
    """Sanitized, typed failure for a bounded eval-usage read."""

    def __init__(
        self,
        code: EvalUsageReadErrorCode,
        *,
        operations: tuple[str, ...] = (),
    ) -> None:
        self.code = code
        self.operations = operations
        super().__init__(code.value)


@dataclass(frozen=True)
class EvalUsageRead:
    total_runs: int
    runs_period: int
    chart: list[EvalUsageChartBucket]
    logs: list[EvalUsageLog]
    completeness: EvalUsageReadCompleteness
    unavailable_fields: tuple[str, ...]


def _decode_config(value: Any) -> dict[str, Any]:
    decoded = value
    # Historical rows hold a JSON object or a JSON string that contains one. Decode at
    # most twice; anything else is malformed input, not a reason to fail the whole
    # usage page.
    for _ in range(2):
        if not isinstance(decoded, str):
            break
        try:
            decoded = json.loads(decoded)
        except (TypeError, ValueError):
            return {}
    return decoded if isinstance(decoded, dict) else {}


def _average(total: Any, count: int) -> float | None:
    """The mean of ``count`` values, or None when there is none to report."""
    if not count or total is None:
        return None
    mean = float(total) / count
    return mean if math.isfinite(mean) else None


def _moment(epoch_ns: Any) -> datetime | None:
    if epoch_ns is None:
        return None
    seconds, nanoseconds = divmod(int(epoch_ns), 10**9)
    return datetime.fromtimestamp(seconds, UTC) + timedelta(
        microseconds=nanoseconds // 1000
    )


def _period_rows_sql(scope: str) -> str:
    """The template's runs of the period: ``run_id``, ``created_ns``, ``run_config``
    (JSON text of the object) and the ``eval_trace`` the run was attached to."""
    return f"""
        SELECT run_id, created_ns, run_config,
            lower(ifNull(JSONExtractString(run_config, 'trace_id'), '')) AS eval_trace
        FROM (
            SELECT id AS run_id, {CREATED_NS} AS created_ns, {CONFIG_JSON} AS run_config
            FROM {USAGE_TABLE}
            WHERE {scope}
        ) AS template_runs
        WHERE created_ns >= {{start_ns:Int64}} AND created_ns < {{end_ns:Int64}}
    """  # noqa: S608 - fragments built in code; values are bound


def _listed_rows_sql(scope: str) -> str:
    """``_period_rows_sql`` without the trace logs that the caller may not list.

    A trace-attached log belongs to the source it ran on, never to the eval config
    (whose project can change, or which can be deleted, after the run). ``project_ids``
    are the projects the caller may read. A log that recorded its project is listed
    only while that project is readable and holds the trace live. An older log recorded
    no project, so nothing can name its source; it keeps the rule Usage had before
    sources were recorded, limited to readable projects: ``configured_project_ids`` are
    the readable projects running this eval now, and the log is listed when its trace is
    held by exactly one of them.
    """
    rows = _period_rows_sql(scope)
    trace_projects = live_trace_project_sets_sql(
        candidate_trace_ids_sql=f"""
            SELECT DISTINCT eval_trace AS trace_id
            FROM ({rows}) AS candidate_runs
            WHERE eval_trace != ''
        """,  # noqa: S608 - as above
        configured_project_ids_param="configured_project_ids",
    )
    return f"""
        SELECT runs.run_id AS run_id, runs.created_ns AS created_ns,
            runs.run_config AS run_config
        FROM (
            SELECT run_id, created_ns, run_config, eval_trace,
                lower(ifNull(JSONExtractString(run_config, 'project_id'), ''))
                    AS source_project
            FROM ({rows}) AS period_runs
        ) AS runs
        LEFT JOIN ({trace_projects}) AS trace_projects
            ON trace_projects.trace_id = runs.eval_trace
        WHERE runs.eval_trace = ''
           OR if(
                runs.source_project = '',
                ifNull(trace_projects.configured_live, 0) = 1,
                has(trace_projects.live_project_ids, runs.source_project)
            )
    """  # noqa: S608 - as above


def _chart_sql(listed_rows: str) -> str:
    text = "lowerUTF8(ifNull(JSONExtractString(run_config, 'output', 'output'), ''))"
    label = (
        "lowerUTF8(ifNull("
        "JSONExtractString(run_config, 'output', 'output', 'label'), ''))"
    )
    return f"""
        SELECT
            intDiv(created_ns, {{bucket_ns:Int64}}) * {{bucket_ns:Int64}} AS bucket_ns,
            count() AS calls,
            sum(duration) AS duration_sum,
            countIf(duration IS NOT NULL) AS duration_count,
            sum(score) AS score_sum,
            countIf(score IS NOT NULL) AS score_count,
            countIf(aggregate_pass = 'true' OR label IN ('passed', 'pass')
                OR answer IN ('passed', 'pass')) AS pass_count,
            countIf(aggregate_pass = 'false' OR label IN ('failed', 'fail')
                OR answer IN ('failed', 'fail')) AS fail_count
        FROM (
            SELECT
                created_ns, answer, label, aggregate_pass,
                if(JSONHas(run_config, 'duration'),
                    ifNull(JSONExtractFloat(run_config, 'duration'), 0),
                    if(JSONHas(run_config, 'response_time'),
                        ifNull(JSONExtractFloat(run_config, 'response_time'), 0),
                        NULL)
                ) AS duration,
                multiIf(
                    toFloat64OrNull(raw_answer) IS NOT NULL, toFloat64OrNull(raw_answer),
                    JSONHas(run_config, 'output', 'output', 'score'),
                    ifNull(JSONExtractFloat(run_config, 'output', 'output', 'score'), 0),
                    answer IN ('passed', 'pass'), 1.0,
                    answer IN ('failed', 'fail'), 0.0,
                    NULL
                ) AS score
            FROM (
                SELECT
                    created_ns, run_config,
                    JSONExtractRaw(run_config, 'output', 'output') AS raw_answer,
                    {text} AS answer,
                    {label} AS label,
                    JSONExtractRaw(run_config, 'output', 'aggregate_pass')
                        AS aggregate_pass
                FROM ({listed_rows}) AS listed_runs
            ) AS answered_runs
        ) AS scored_runs
        GROUP BY bucket_ns
        ORDER BY bucket_ns
    """  # noqa: S608 - as above


def read_eval_usage(
    *,
    organization_id: str,
    workspace_id: str | None,
    project_ids: list[str] | tuple[str, ...],
    configured_project_ids: list[str] | tuple[str, ...],
    template_id: str,
    start_date: datetime,
    end_date: datetime,
    bucket_minutes: int,
    page: int,
    page_size: int,
) -> EvalUsageRead:
    """Read one eval template's stats, chart, and page of logs from TrajectDB.

    Usage counts only successful runs; every run, failed or not, stays in the eval
    logs. The period is half-open: a calendar-day pick ends at the next day's midnight,
    which is not part of it.
    """

    if page < 0:
        raise ValueError("page must be non-negative")
    if not 1 <= page_size <= MAX_PAGE_SIZE:
        raise ValueError(f"page_size must be between 1 and {MAX_PAGE_SIZE}")

    predicates, params = ledger_scope(
        organization_id=organization_id, workspace_id=workspace_id
    )
    scope = " AND ".join(
        [*predicates, "source_id = {template_id:String}", "status = {success:String}"]
    )
    params |= {
        "template_id": template_id,
        "success": APICallStatusChoices.SUCCESS.value,
    }
    period = {
        "start_ns": datetime_to_ns(start_date),
        "end_ns": datetime_to_ns(end_date),
    }

    deadline = ReadDeadline.start(READ_TIMEOUT_MS)
    service = TrajectDbQueryService()

    def rows(operation: str, sql: str, bound: dict[str, Any]) -> list[tuple]:
        try:
            return service.execute(
                sql,
                {**params, **bound},
                deadline=deadline,
                max_response_bytes=_MAX_RESPONSE_BYTES,
            ).rows
        except Exception as exc:
            if is_ledger_budget_error(exc):
                code = EvalUsageReadErrorCode.DEADLINE_EXCEEDED
            elif is_read_unavailable_error(exc):
                code = EvalUsageReadErrorCode.QUERY_FAILED
            else:
                raise
            raise EvalUsageReadError(code, operations=(operation,)) from exc

    # ``total_runs`` is every successful run of the template, whatever the requested
    # period, and never had project membership in its scope.
    in_period = "created_ns >= {start_ns:Int64} AND created_ns < {end_ns:Int64}"
    ((total, in_range, traced),) = rows(
        "total",
        f"""
        SELECT count() AS total_runs, countIf({in_period}) AS period_runs,
            countIf({in_period} AND may_name_trace) AS trace_runs
        FROM (
            SELECT {CREATED_NS} AS created_ns,
                (position(ifNull(config, ''), 'trace_id') > 0
                    OR position(ifNull(config, ''), '\\\\u') > 0) AS may_name_trace
            FROM {USAGE_TABLE}
            WHERE {scope}
        ) AS template_runs
        """,  # noqa: S608 - as above
        period,
    )
    total_runs = int(total or 0)

    chart: list[EvalUsageChartBucket] = []
    logs: list[EvalUsageLog] = []
    if int(in_range or 0):
        # Finding the projects that hold a trace reads the spans of every readable
        # project, so it is left out when no run of the period was on a trace.
        listed_rows = (
            _listed_rows_sql(scope) if int(traced or 0) else _period_rows_sql(scope)
        )
        readable = set(project_ids)
        listed = {
            **period,
            "project_ids": list(project_ids),
            "configured_project_ids": [
                project_id
                for project_id in configured_project_ids
                if project_id in readable
            ],
        }
        chart = [
            EvalUsageChartBucket(
                bucket=_moment(bucket_ns),
                calls=int(calls),
                avg_duration=_average(duration_sum, int(duration_count)),
                avg_score=_average(score_sum, int(score_count)),
                pass_count=int(pass_count),
                fail_count=int(fail_count),
            )
            for (
                bucket_ns,
                calls,
                duration_sum,
                duration_count,
                score_sum,
                score_count,
                pass_count,
                fail_count,
            ) in rows(
                "chart",
                _chart_sql(listed_rows),
                {**listed, "bucket_ns": bucket_minutes * _NS_PER_MINUTE},
            )
        ]
        if page * page_size < sum(bucket.calls for bucket in chart):
            # Sort ids alone, then read the configs of one page.
            run_ids = [
                run_id
                for (run_id,) in rows(
                    "page",
                    f"""
                    SELECT run_id
                    FROM ({listed_rows}) AS listed_runs
                    ORDER BY created_ns DESC, toInt64OrZero(run_id) DESC
                    LIMIT {{limit:UInt64}} OFFSET {{offset:UInt64}}
                    """,  # noqa: S608 - as above
                    {**listed, "limit": page_size, "offset": page * page_size},
                )
            ]
            found = {
                run_id: EvalUsageLog(
                    log_id=str(log_id),
                    config=_decode_config(config),
                    status=str(status or ""),
                    created_at=_moment(created_ns),
                )
                for run_id, log_id, config, status, created_ns in rows(
                    "page",
                    f"""
                    SELECT id, log_id, config, status, {CREATED_NS} AS created_ns
                    FROM {USAGE_TABLE}
                    WHERE {scope} AND id IN {{run_ids:Array(String)}}
                    """,  # noqa: S608 - as above
                    {"run_ids": run_ids},
                )
            }
            logs = [found[run_id] for run_id in run_ids if run_id in found]

    return EvalUsageRead(
        total_runs=total_runs,
        runs_period=sum(bucket.calls for bucket in chart),
        chart=chart,
        logs=logs,
        completeness=EvalUsageReadCompleteness.COMPLETE,
        unavailable_fields=(),
    )


# How far before a snapshot a usage row can have been created and still change
# afterwards: a row stays PROCESSING until its eval run settles, and the eval
# activities cap one run at an hour (``time_limit=3600``).
_EVAL_USAGE_IN_FLIGHT_WINDOW = timedelta(hours=1)

# A snapshot younger than this is served without an automatic refresh. The
# browser polls until a refresh publishes; on a template that runs every few
# seconds a newer run already exists by then, so without a minimum age every
# poll would start another exact read. The frontend's longest configurable
# poll delay (60 s) plus one request (30 s) lands inside this window.
_EVAL_USAGE_AUTO_REFRESH_MIN_AGE = timedelta(minutes=2)

# Rows written up to this long before a snapshot published also count as newer:
# the snapshot's time is its publish time, not when TrajectDB was read, and
# TrajectDB holds a mirror that lags Postgres by seconds. Must not exceed
# the minimum age, or a quiet template would refresh on every visit.
_EVAL_USAGE_LATE_ROW_MARGIN = _EVAL_USAGE_AUTO_REFRESH_MIN_AGE


def eval_usage_snapshot_is_stale(
    *,
    usage_log_model: Any,
    organization: Organization,
    template_id: UUID | str,
    cache_identity: dict[str, Any],
    snapshot: dict[str, Any] | None,
) -> bool:
    """Whether a public request should refresh ``snapshot`` in the background.

    Exact snapshots are served until refreshed and are keyed by period, not by
    data, so without this a period's first-visit snapshot kept serving for the
    whole cache TTL while newer runs existed. A snapshot is stale when a usage
    row for ``template_id`` was written after it (a newer run, or an in-flight
    run that settled after it) and all of these hold:

    - it is at least ``_EVAL_USAGE_AUTO_REFRESH_MIN_AGE`` old, so the polls that
      follow a refresh settle on the new snapshot instead of chaining reads;
    - no refresh is running or has just failed. A failed refresh never
      publishes, so its snapshot stays old; retrying it waits for the user's
      Refresh instead of resubmitting a failing read on every poll.

    ``usage_log_model`` is the usage ledger model, passed in by the caller that
    owns the enterprise import so this module needs none; it is only touched
    once the cheap checks pass. The row scan stays on the
    ``(organization, source_id, -created_at)`` index.
    A read that takes longer than ``_EVAL_USAGE_LATE_ROW_MARGIN`` can still miss
    rows that landed as it started; the next run or a Refresh picks them up.
    """
    completed_at = (snapshot or {}).get("query_completed_at")
    if not isinstance(completed_at, str):
        return False
    try:
        completed_at = datetime.fromisoformat(completed_at)
    except ValueError:
        return False
    if completed_at.tzinfo is None:
        completed_at = completed_at.replace(tzinfo=UTC)
    if timezone.now() - completed_at < _EVAL_USAGE_AUTO_REFRESH_MIN_AGE:
        return False
    if exact_refresh_state("eval-usage", cache_identity) is not None:
        return False
    written_after = completed_at - _EVAL_USAGE_LATE_ROW_MARGIN
    return usage_log_model.objects.filter(
        organization=organization,
        source_id=str(template_id),
        created_at__gte=written_after - _EVAL_USAGE_IN_FLIGHT_WINDOW,
        updated_at__gt=written_after,
    ).exists()


__all__ = [
    "EvalUsageChartBucket",
    "EvalUsageLog",
    "EvalUsageRead",
    "EvalUsageReadCompleteness",
    "EvalUsageReadError",
    "EvalUsageReadErrorCode",
    "eval_usage_snapshot_is_stale",
    "read_eval_usage",
]
