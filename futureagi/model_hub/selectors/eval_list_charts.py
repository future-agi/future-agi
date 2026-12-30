from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Literal, NotRequired, Protocol, TypedDict, cast
from uuid import UUID

import structlog
from django.core.cache import cache
from django.utils import timezone

from model_hub.selectors.usage_ledger import (
    CONFIG_JSON,
    CREATED_NS,
    USAGE_TABLE,
    is_ledger_budget_error,
    ledger_scope,
)
from tfc.constants.api_calls import APICallStatusChoices
from tfc.utils.base_viewset import withholds_workspace_rows
from tracer.services.trajectdb import TrajectDbQueryService, is_read_unavailable_error
from tracer.services.trajectdb.query_builders.base import datetime_to_ns

if TYPE_CHECKING:
    from accounts.models.organization import Organization
    from accounts.models.workspace import Workspace

logger = structlog.get_logger(__name__)

MAX_TEMPLATE_IDS = 100
READ_TIMEOUT_MS = 20_000
FRESH_CACHE_SECONDS = 30
STALE_CACHE_SECONDS = 6 * 60 * 60
_NS_PER_DAY = 24 * 60 * 60 * 10**9

QueryStatus = Literal["complete", "stale", "degraded"]
QueryErrorCode = Literal[
    "read_budget_exceeded",
    "template_limit_exceeded",
    "query_failed",
]


class ChartPoint(TypedDict):
    timestamp: str
    value: int | float


class EvalTemplateChart(TypedDict):
    chart: list[ChartPoint]
    error_rate: list[ChartPoint]
    run_count: int


EvalTemplateCharts = dict[str, EvalTemplateChart]


class EvalListChartsResult(TypedDict):
    charts: EvalTemplateCharts
    query_complete: bool
    query_status: QueryStatus
    query_sampled: Literal[False]
    data_stale: bool
    query_error_code: NotRequired[QueryErrorCode]


class CacheBackend(Protocol):
    def get(self, key: str) -> object | None: ...

    def set(self, key: str, value: object, *, timeout: int) -> object: ...


def _cache_get(cache_backend: CacheBackend, key: str) -> EvalTemplateCharts | None:
    try:
        return cast(EvalTemplateCharts | None, cache_backend.get(key))
    except Exception:
        logger.warning(
            "eval_list_chart_cache_read_failed",
            cache_key=key[:64],
            exc_info=True,
        )
        return None


def _cache_set(
    cache_backend: CacheBackend,
    key: str,
    value: EvalTemplateCharts,
    *,
    timeout: int,
) -> None:
    try:
        cache_backend.set(key, value, timeout=timeout)
    except Exception:
        logger.warning(
            "eval_list_chart_cache_write_failed",
            cache_key=key[:64],
            exc_info=True,
        )


def _empty_charts(template_ids: list[str], *, start_day: date) -> EvalTemplateCharts:
    result: EvalTemplateCharts = {}
    for template_id in template_ids:
        chart: list[ChartPoint] = []
        error_rate: list[ChartPoint] = []
        for day_offset in range(31):
            day = start_day + timedelta(days=day_offset)
            timestamp = day.strftime("%Y-%m-%dT00:00:00")
            chart.append({"timestamp": timestamp, "value": 0})
            error_rate.append({"timestamp": timestamp, "value": 0})
        result[template_id] = {
            "chart": chart,
            "error_rate": error_rate,
            "run_count": 0,
        }
    return result


def _result(
    charts: EvalTemplateCharts,
    *,
    query_complete: bool,
    query_status: QueryStatus,
    data_stale: bool = False,
    query_error_code: QueryErrorCode | None = None,
) -> EvalListChartsResult:
    result = EvalListChartsResult(
        charts=charts,
        query_complete=query_complete,
        query_status=query_status,
        query_sampled=False,
        data_stale=data_stale,
    )
    if query_error_code is not None:
        result["query_error_code"] = query_error_code
    return result


def read_eval_list_charts(
    organization: Organization,
    workspace: Workspace | None,
    template_ids: Iterable[UUID | str],
) -> EvalListChartsResult:
    """Read the bounded 30-day aggregate for the eval-list chart page."""

    normalized_ids = list(dict.fromkeys(str(value) for value in template_ids))
    if len(normalized_ids) > MAX_TEMPLATE_IDS:
        return _result(
            {},
            query_complete=False,
            query_status="degraded",
            query_error_code="template_limit_exceeded",
        )

    today = timezone.now().astimezone(UTC).date()
    start_day = today - timedelta(days=30)
    end_day = today + timedelta(days=1)
    empty = _empty_charts(normalized_ids, start_day=start_day)
    # Before the cache: an organization-wide entry shares the no-workspace key.
    if not normalized_ids or (workspace is None and withholds_workspace_rows()):
        return _result(empty, query_complete=True, query_status="complete")

    workspace_id = str(workspace.id) if workspace is not None else None
    fingerprint = {
        "organization_id": str(organization.id),
        "workspace_id": workspace_id,
        "workspace_is_default": bool(
            workspace is not None and getattr(workspace, "is_default", False)
        ),
        "template_ids": sorted(normalized_ids),
        "start_day": start_day.isoformat(),
    }
    digest = hashlib.sha256(
        json.dumps(fingerprint, sort_keys=True).encode()
    ).hexdigest()
    fresh_key = f"eval-list-charts:v2:fresh:{digest}"
    stale_key = f"eval-list-charts:v2:stale:{digest}"
    cached = _cache_get(cache, fresh_key)
    if cached is not None:
        return _result(cached, query_complete=True, query_status="complete")

    predicates, params = ledger_scope(
        organization_id=str(organization.id),
        workspace_id=workspace_id,
        include_unassigned=bool(getattr(workspace, "is_default", False)),
    )
    params |= {
        "template_ids": normalized_ids,
        "start_ns": datetime_to_ns(datetime.combine(start_day, time.min, tzinfo=UTC)),
        "end_ns": datetime_to_ns(datetime.combine(end_day, time.min, tzinfo=UTC)),
        "day_ns": _NS_PER_DAY,
        "error_status": APICallStatusChoices.ERROR.value,
    }
    # A run failed when it errored, when it answered "Failed", or when it scored 0. An
    # answer that is neither a number nor has a score of its own has no score.
    query = f"""
        SELECT source_id, intDiv(created_ns, {{day_ns:Int64}}) AS day,
            count() AS total,
            countIf(status = {{error_status:String}}
                OR answer IN ('failed', 'fail')
                OR ifNull(score, 1) = 0) AS failures
        FROM (
            SELECT source_id, created_ns, status,
                lowerUTF8(ifNull(
                    JSONExtractString(run_config, 'output', 'output'), '')) AS answer,
                if(JSONHas(run_config, 'output', 'output', 'score'),
                    JSONExtractFloat(run_config, 'output', 'output', 'score'),
                    toFloat64OrNull(JSONExtractRaw(run_config, 'output', 'output'))
                ) AS score
            FROM (
                SELECT source_id, ifNull(status, '') AS status,
                    {CREATED_NS} AS created_ns, {CONFIG_JSON} AS run_config
                FROM {USAGE_TABLE}
                WHERE {" AND ".join(predicates)}
                  AND source_id IN {{template_ids:Array(String)}}
            ) AS template_runs
            WHERE created_ns >= {{start_ns:Int64}} AND created_ns < {{end_ns:Int64}}
        ) AS scored_runs
        GROUP BY source_id, day
        ORDER BY source_id, day
    """  # noqa: S608 - fragments built in code; values are bound

    try:
        rows = (
            TrajectDbQueryService()
            .execute(query, params, timeout_ms=READ_TIMEOUT_MS)
            .rows
        )
    except Exception as exc:
        budget_error = is_ledger_budget_error(exc)
        if not budget_error and not is_read_unavailable_error(exc):
            raise
        logger.warning(
            "eval_list_chart_read_degraded",
            organization_id=str(organization.id),
            template_count=len(normalized_ids),
            error_type=type(exc).__name__,
            error_code=getattr(exc, "code", None),
        )
        error_code: QueryErrorCode = (
            "read_budget_exceeded" if budget_error else "query_failed"
        )
        if budget_error:
            stale = _cache_get(cache, stale_key)
            if stale is not None:
                return _result(
                    stale,
                    query_complete=False,
                    query_status="stale",
                    data_stale=True,
                    query_error_code=error_code,
                )
        return _result(
            empty,
            query_complete=False,
            query_status="degraded",
            query_error_code=error_code,
        )

    by_template: defaultdict[str, dict[date, tuple[int, int]]] = defaultdict(dict)
    for source_id, day, total, failures in rows:
        by_template[source_id][date(1970, 1, 1) + timedelta(days=int(day))] = (
            int(total),
            int(failures),
        )

    result = _empty_charts(normalized_ids, start_day=start_day)
    for template_id in normalized_ids:
        run_count = 0
        for day_offset in range(31):
            day = start_day + timedelta(days=day_offset)
            total, failures = by_template.get(template_id, {}).get(day, (0, 0))
            run_count += total
            result[template_id]["chart"][day_offset]["value"] = total
            result[template_id]["error_rate"][day_offset]["value"] = (
                round(failures * 100.0 / total, 1) if total else 0
            )
        result[template_id]["run_count"] = run_count

    _cache_set(cache, fresh_key, result, timeout=FRESH_CACHE_SECONDS)
    _cache_set(cache, stale_key, result, timeout=STALE_CACHE_SECONDS)
    return _result(result, query_complete=True, query_status="complete")
