"""Analytics service layer for Agentcc gateway dashboard.

All aggregation logic lives here as standalone functions. Each function
accepts a pre-filtered queryset (already scoped to the correct
organization/workspace by the ViewSet mixin) plus time range parameters,
and returns a plain Python dictionary ready for JSON serialization.
"""

from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import cache
from importlib.resources import files
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db.models import (
    Avg,
    Case,
    Count,
    DecimalField,
    F,
    FloatField,
    IntegerField,
    Max,
    Min,
    Q,
    Sum,
    TextField,
    Value,
    When,
)
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import (
    Coalesce,
    NullIf,
    Substr,
    TruncDay,
    TruncHour,
    TruncMinute,
    TruncMonth,
    TruncWeek,
)
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from agentcc.models.request_log import AgentccRequestLog, RequestLogTag
from agentcc.services.cost_pricing import (
    PRICED_LOG_Q,
    UNPRICED_LOG_Q,
    priced_total_or_none,
)
from agentcc.services.provider_label import (
    BYOK,
    MANAGED,
    MANAGED_MODE_LABEL,
    OWN_KEY_LABEL,
)
from agentcc.services.request_log_facts import (
    REFUSED_CATEGORIES,
    error_category_expression,
    error_category_q,
)

# ---------------------------------------------------------------------------
# Time range utilities
# ---------------------------------------------------------------------------

TRUNC_MAP = {
    "minute": TruncMinute,
    "hour": TruncHour,
    "day": TruncDay,
    "week": TruncWeek,
    "month": TruncMonth,
}

GRANULARITY_DELTA = {
    "minute": timedelta(minutes=1),
    "hour": timedelta(hours=1),
    "day": timedelta(days=1),
    "week": timedelta(weeks=1),
    "month": timedelta(days=30),  # approximate for bucket filling
}

ALLOWED_GRANULARITIES = set(TRUNC_MAP.keys())

MAX_PERCENTILE_SAMPLE = 50_000

# Client-cancelled requests (HTTP 499) are not server/gateway failures and must
# not inflate error-rate KPIs or error breakdowns.
_ANALYTICS_ERROR_Q = Q(is_error=True) & ~Q(status_code=499)
_ERROR_FILTER = _ANALYTICS_ERROR_Q

UNKNOWN_GROUP = "unknown"
OTHER_GROUP = "Other"
BILLING_MODE_GROUP = "billing_mode"
# Offered for errors only: no other request has a category.
ERROR_CATEGORY_GROUP = "error_category"
# The metadata keys a request can be grouped on: the caller's tags, and the
# billing mode the gateway stamps on it.
TAG_GROUPS = {BILLING_MODE_GROUP, *(tag.value for tag in RequestLogTag)}
# What the counters of requests without a stored log can be split by.
COUNTER_GROUPS = {"model", "provider", "api_key_id"}
# Error groups read from the database when counters can still change their order.
MAX_MERGED_ERROR_GROUPS = 1000
# Caller-set tags are unbounded; grouped usage keeps the busiest series.
MAX_USAGE_TAG_GROUPS = 10
COST_SUMMED_FIELDS = (
    "request_count",
    "priced_request_count",
    "unpriced_request_count",
    "total_tokens",
    "total_cost",
)
USAGE_SUMMED_FIELDS = (
    "request_count",
    "priced_request_count",
    "unpriced_request_count",
    "total_tokens",
    "input_tokens",
    "output_tokens",
    "total_cost",
    "error_count",
)


def parse_time_range(query_params):
    """Parse start, end, granularity from query params.

    Returns (period_start, period_end, granularity).
    """
    now = timezone.now()

    raw_start = query_params.get("start")
    raw_end = query_params.get("end")
    granularity = query_params.get("granularity", "hour")

    period_start = _parse_dt(raw_start, now - timedelta(hours=24))
    period_end = _parse_dt(raw_end, now)

    # Tolerate reversed ranges
    if period_start > period_end:
        period_start, period_end = period_end, period_start

    if granularity not in ALLOWED_GRANULARITIES:
        granularity = "hour"

    return period_start, period_end, granularity


def _parse_dt(raw, default):
    if not raw:
        return default
    dt = parse_datetime(raw)
    if dt is None:
        return default
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def get_trunc_class(granularity):
    return TRUNC_MAP.get(granularity, TruncHour)


# ---------------------------------------------------------------------------
# Percentile helper
# ---------------------------------------------------------------------------


def _compute_percentiles(values_list, percentiles=(0.50, 0.90, 0.95, 0.99)):
    """Compute percentiles from a sorted list of numeric values."""
    if not values_list:
        return dict.fromkeys(percentiles, 0.0)
    n = len(values_list)
    result = {}
    for p in percentiles:
        idx = min(int(p * n), n - 1)
        result[p] = float(values_list[idx])
    return result


def _compute_trend(current, previous):
    """Compute % change from previous to current. Returns None if previous is 0."""
    current = float(current) if current is not None else 0.0
    previous = float(previous) if previous is not None else 0.0
    if previous == 0 and current == 0:
        return 0.0
    if previous == 0:
        return None
    return round(((current - previous) / previous) * 100, 2)


def _format_priced_avg(
    total_cost: Decimal,
    priced_count: int,
    unpriced_count: int,
    *,
    empty_value: str,
) -> str | None:
    """Average cost over priced requests, or None when only unpriced logs exist."""
    if priced_count > 0:
        return str(total_cost / priced_count)
    if unpriced_count > 0:
        return None
    return empty_value


def _fill_empty_buckets(series, period_start, period_end, granularity, zero_row_fn):
    """Fill missing time buckets with zero-valued rows."""
    delta = GRANULARITY_DELTA.get(granularity, timedelta(hours=1))

    # Pre-index series by bucket for O(1) lookup instead of O(n) scan
    series_by_bucket = defaultdict(list)
    for row in series:
        series_by_bucket[row["bucket"]].append(row)

    filled = []
    current = _truncate_dt(period_start, granularity)
    while current <= period_end:
        if current in series_by_bucket:
            filled.extend(series_by_bucket[current])
        else:
            filled.append({"bucket": current, **zero_row_fn()})
        current += delta

    return filled


def _annotate_tag_group(queryset, group_by):
    """Expose a metadata tag as a column named after it, so it can be grouped on."""
    if group_by not in TAG_GROUPS:
        return queryset
    if group_by == BILLING_MODE_GROUP:
        # Named as the console names the two modes everywhere else.
        return queryset.annotate(
            billing_mode=Case(
                When(metadata__billing_mode=MANAGED, then=Value(MANAGED_MODE_LABEL)),
                When(metadata__billing_mode=BYOK, then=Value(OWN_KEY_LABEL)),
                default=Value(UNKNOWN_GROUP),
                output_field=TextField(),
            )
        )
    return queryset.annotate(
        **{
            group_by: Coalesce(
                NullIf(KeyTextTransform(group_by, "metadata"), Value("")),
                Value(UNKNOWN_GROUP),
                output_field=TextField(),
            )
        }
    )


def _group_name(row, group_by):
    """Display name of a grouped row; a missing value reads as unknown."""
    return str(row[group_by] or UNKNOWN_GROUP)


def _folds_into_other(name):
    """A caller's own group named Other joins the fold bucket, so one name never
    becomes two series with the same key."""
    return name == OTHER_GROUP


def _fold_small_usage_groups(rows, group_by):
    """Keep the MAX_USAGE_TAG_GROUPS busiest groups; sum the rest per bucket."""
    totals = defaultdict(int)
    for row in rows:
        totals[row[group_by]] += row["request_count"]
    if len(totals) <= MAX_USAGE_TAG_GROUPS:
        return rows

    ranked = sorted(totals, key=totals.get, reverse=True)
    kept = set(
        [name for name in ranked if not _folds_into_other(name)][:MAX_USAGE_TAG_GROUPS]
    )
    folded, other = [], {}
    for row in rows:
        if row[group_by] in kept:
            folded.append(row)
            continue
        acc = other.setdefault(
            row["bucket"],
            {
                "bucket": row["bucket"],
                group_by: OTHER_GROUP,
                "avg_latency_ms": 0.0,
                **dict.fromkeys(USAGE_SUMMED_FIELDS, 0),
            },
        )
        for field in USAGE_SUMMED_FIELDS:
            acc[field] += row[field]
        acc["avg_latency_ms"] += row["avg_latency_ms"] * row["request_count"]

    for acc in other.values():
        if acc["request_count"]:
            acc["avg_latency_ms"] /= acc["request_count"]
    return folded + list(other.values())


def _truncate_dt(dt, granularity):
    """Truncate a datetime to the start of its bucket."""
    if granularity == "minute":
        return dt.replace(second=0, microsecond=0)
    elif granularity == "hour":
        return dt.replace(minute=0, second=0, microsecond=0)
    elif granularity == "day":
        return dt.replace(hour=0, minute=0, second=0, microsecond=0)
    elif granularity == "week":
        # Monday-aligned
        days_since_monday = dt.weekday()
        start = dt - timedelta(days=days_since_monday)
        return start.replace(hour=0, minute=0, second=0, microsecond=0)
    elif granularity == "month":
        return dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return dt


# ---------------------------------------------------------------------------
# Function 1: Overview KPIs
# ---------------------------------------------------------------------------


def _unstored_totals(metric_buckets, start, end):
    """Totals of the requests counted without a stored row (log storage off)."""
    if metric_buckets is None:
        return None
    qs = metric_buckets.filter(bucket_start__gte=start, bucket_start__lte=end)
    totals = qs.aggregate(
        total_requests=Coalesce(
            Sum("request_count"), Value(0), output_field=IntegerField()
        ),
        unpriced_requests=Coalesce(
            Sum("unpriced_request_count"), Value(0), output_field=IntegerField()
        ),
        total_tokens=Coalesce(
            Sum("total_tokens"), Value(0), output_field=IntegerField()
        ),
        total_cost=Coalesce(Sum("cost"), Value(0), output_field=DecimalField()),
        latency_ms_sum=Coalesce(
            Sum("latency_ms_sum"), Value(0), output_field=IntegerField()
        ),
        error_count=Coalesce(Sum("error_count"), Value(0), output_field=IntegerField()),
        cache_hit_count=Coalesce(
            Sum("cache_hit_count"), Value(0), output_field=IntegerField()
        ),
    )
    totals["priced_requests"] = totals["total_requests"] - totals["unpriced_requests"]
    totals["models"] = set(
        qs.filter(request_count__gt=0).values_list("model", flat=True).distinct()
    )
    return totals


def _add_unstored(stored, unstored):
    """Fold unstored-request totals into a stored-row aggregate, in place."""
    if not unstored or not unstored["total_requests"]:
        return
    stored_count = stored["total_requests"]
    count = stored_count + unstored["total_requests"]
    latency_total = stored["avg_latency_ms"] * stored_count + unstored["latency_ms_sum"]
    stored["avg_latency_ms"] = latency_total / count if count else 0.0
    stored["total_requests"] = count
    stored["priced_requests"] += unstored["priced_requests"]
    stored["unpriced_requests"] += unstored["unpriced_requests"]
    stored["total_tokens"] += unstored["total_tokens"]
    stored["total_cost"] += unstored["total_cost"]
    stored["error_count"] += unstored["error_count"]
    stored["cache_hit_count"] += unstored["cache_hit_count"]


def get_overview_kpis(queryset, period_start, period_end, metric_buckets=None):
    """Return high-level KPIs with trend comparison vs previous period.

    ``metric_buckets`` holds the counters of requests whose log is not stored
    (Gateway log storage off). They add to every count, sum and average here.
    P95 latency is read from stored rows only.
    """
    current_qs = queryset.filter(
        started_at__gte=period_start, started_at__lte=period_end
    )

    # Current period aggregates (single query)
    current = current_qs.aggregate(
        total_requests=Count("id"),
        priced_requests=Count("id", filter=PRICED_LOG_Q),
        unpriced_requests=Count("id", filter=UNPRICED_LOG_Q),
        total_tokens=Coalesce(
            Sum("total_tokens"), Value(0), output_field=IntegerField()
        ),
        total_cost=Coalesce(
            Sum("cost", filter=PRICED_LOG_Q),
            Value(Decimal("0")),
            output_field=DecimalField(),
        ),
        avg_latency_ms=Coalesce(Avg("latency_ms"), Value(0), output_field=FloatField()),
        error_count=Count("id", filter=_ANALYTICS_ERROR_Q),
        cache_hit_count=Count("id", filter=Q(cache_hit=True)),
    )
    current_unstored = _unstored_totals(metric_buckets, period_start, period_end)
    _add_unstored(current, current_unstored)

    total_requests = current["total_requests"]
    error_rate = (
        (current["error_count"] / total_requests * 100) if total_requests > 0 else 0.0
    )
    cache_hit_rate = (
        (current["cache_hit_count"] / total_requests * 100)
        if total_requests > 0
        else 0.0
    )

    # P95 latency (Python-side; read from stored rows only).
    latency_values = list(
        current_qs.order_by("latency_ms").values_list("latency_ms", flat=True)[
            :MAX_PERCENTILE_SAMPLE
        ]
    )
    if latency_values:
        p95_latency = _compute_percentiles(latency_values, (0.95,))[0.95]
    elif total_requests > 0:
        p95_latency = None
    else:
        p95_latency = 0.0

    # Active models
    if current_unstored and current_unstored["models"]:
        active_models = len(
            set(current_qs.values_list("model", flat=True).distinct())
            | current_unstored["models"]
        )
    else:
        active_models = current_qs.values("model").distinct().count()

    # Previous period
    delta = period_end - period_start
    prev_start = period_start - delta
    prev_end = period_start

    prev_qs = queryset.filter(started_at__gte=prev_start, started_at__lte=prev_end)
    prev = prev_qs.aggregate(
        total_requests=Count("id"),
        priced_requests=Count("id", filter=PRICED_LOG_Q),
        unpriced_requests=Count("id", filter=UNPRICED_LOG_Q),
        total_tokens=Coalesce(
            Sum("total_tokens"), Value(0), output_field=IntegerField()
        ),
        total_cost=Coalesce(
            Sum("cost", filter=PRICED_LOG_Q),
            Value(Decimal("0")),
            output_field=DecimalField(),
        ),
        avg_latency_ms=Coalesce(Avg("latency_ms"), Value(0), output_field=FloatField()),
        error_count=Count("id", filter=_ANALYTICS_ERROR_Q),
        cache_hit_count=Count("id", filter=Q(cache_hit=True)),
    )
    prev_unstored = _unstored_totals(metric_buckets, prev_start, prev_end)
    _add_unstored(prev, prev_unstored)

    prev_total = prev["total_requests"]
    prev_error_rate = (
        (prev["error_count"] / prev_total * 100) if prev_total > 0 else 0.0
    )
    prev_cache_hit_rate = (
        (prev["cache_hit_count"] / prev_total * 100) if prev_total > 0 else 0.0
    )

    prev_latency_values = list(
        prev_qs.order_by("latency_ms").values_list("latency_ms", flat=True)[
            :MAX_PERCENTILE_SAMPLE
        ]
    )
    if prev_latency_values:
        prev_p95 = _compute_percentiles(prev_latency_values, (0.95,))[0.95]
    elif prev_total > 0:
        prev_p95 = None
    else:
        prev_p95 = 0.0

    if prev_unstored and prev_unstored["models"]:
        prev_active_models = len(
            set(prev_qs.values_list("model", flat=True).distinct())
            | prev_unstored["models"]
        )
    else:
        prev_active_models = prev_qs.values("model").distinct().count()

    current_cost = priced_total_or_none(
        current["total_cost"],
        current["priced_requests"],
        current["unpriced_requests"],
    )
    prev_cost = priced_total_or_none(
        prev["total_cost"],
        prev["priced_requests"],
        prev["unpriced_requests"],
    )
    cost_trend = (
        None
        if current_cost is None or prev_cost is None
        else _compute_trend(current_cost, prev_cost)
    )

    return {
        "total_requests": {
            "value": total_requests,
            "trend": _compute_trend(total_requests, prev_total),
        },
        "total_tokens": {
            "value": current["total_tokens"],
            "trend": _compute_trend(current["total_tokens"], prev["total_tokens"]),
        },
        "total_cost": {
            "value": str(current_cost) if current_cost is not None else None,
            "trend": cost_trend,
            "priced_requests": current["priced_requests"],
            "unpriced_requests": current["unpriced_requests"],
        },
        "avg_latency_ms": {
            "value": round(current["avg_latency_ms"], 2),
            "trend": _compute_trend(current["avg_latency_ms"], prev["avg_latency_ms"]),
        },
        "error_rate": {
            "value": round(error_rate, 2),
            "trend": _compute_trend(error_rate, prev_error_rate),
        },
        "cache_hit_rate": {
            "value": round(cache_hit_rate, 2),
            "trend": _compute_trend(cache_hit_rate, prev_cache_hit_rate),
        },
        "cache_hits": {
            "value": current["cache_hit_count"],
            "trend": _compute_trend(
                current["cache_hit_count"], prev["cache_hit_count"]
            ),
        },
        "p95_latency_ms": {
            "value": round(p95_latency, 2) if p95_latency is not None else None,
            "trend": (
                None
                if p95_latency is None or prev_p95 is None
                else _compute_trend(p95_latency, prev_p95)
            ),
        },
        "active_models": {
            "value": active_models,
            "trend": _compute_trend(active_models, prev_active_models),
        },
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
    }


# ---------------------------------------------------------------------------
# Function 2: Usage Timeseries
# ---------------------------------------------------------------------------


def _unstored_rows(metric_buckets, start, end, group_by=None, trunc=None):
    """Counters of the requests without a stored row, summed per bucket and group.

    Each row names its group in ``group``. The counters keep the model, the
    provider and the API key; any other grouping puts them under the unknown
    group, as a stored row without that value is.
    """
    if metric_buckets is None:
        return []
    group = (
        F(group_by)
        if group_by in COUNTER_GROUPS
        else Value(UNKNOWN_GROUP, output_field=TextField())
    )
    qs = metric_buckets.filter(bucket_start__gte=start, bucket_start__lte=end).annotate(
        group=group
    )
    fields = ["group"]
    if trunc is not None:
        qs = qs.annotate(bucket=trunc("bucket_start"))
        fields.append("bucket")
    rows = list(
        qs.values(*fields).annotate(
            request_count=Coalesce(
                Sum("request_count"), Value(0), output_field=IntegerField()
            ),
            unpriced_request_count=Coalesce(
                Sum("unpriced_request_count"), Value(0), output_field=IntegerField()
            ),
            total_tokens=Coalesce(
                Sum("total_tokens"), Value(0), output_field=IntegerField()
            ),
            input_tokens=Coalesce(
                Sum("input_tokens"), Value(0), output_field=IntegerField()
            ),
            output_tokens=Coalesce(
                Sum("output_tokens"), Value(0), output_field=IntegerField()
            ),
            total_cost=Coalesce(Sum("cost"), Value(0), output_field=DecimalField()),
            error_count=Coalesce(
                Sum("error_count"), Value(0), output_field=IntegerField()
            ),
            cache_hit_count=Coalesce(
                Sum("cache_hit_count"), Value(0), output_field=IntegerField()
            ),
            latency_ms_sum=Coalesce(
                Sum("latency_ms_sum"), Value(0), output_field=IntegerField()
            ),
            first_seen=Min("bucket_start"),
            last_seen=Max("bucket_start"),
        )
    )
    for row in rows:
        row["priced_request_count"] = (
            row["request_count"] - row["unpriced_request_count"]
        )
    return [row for row in rows if row["request_count"]]


def _first_row_by_name(rows, group_field):
    """The first row of each group name; an empty value and "unknown" share one."""
    by_name = {}
    for row in rows:
        name = _group_name(row, group_field)
        if name not in by_name:
            by_name[name] = row
    return by_name


def _unstored_usage_rows(
    metric_buckets, period_start, period_end, TruncClass, group_by
):
    """Usage rows, shaped like the stored-row ones, from unstored-request counters."""
    rows = _unstored_rows(
        metric_buckets, period_start, period_end, group_by, trunc=TruncClass
    )
    for row in rows:
        group = row.pop("group")
        if group_by:
            row[group_by] = group
        for field in ("cache_hit_count", "first_seen", "last_seen"):
            del row[field]
    return rows


def _merge_usage_rows(rows, unstored_rows, group_by):
    """Add unstored-request rows to stored-row usage rows of the same bucket and group."""
    if not unstored_rows:
        return rows
    by_key = {
        (row["bucket"], row.get(group_by) if group_by else None): row for row in rows
    }
    for extra in unstored_rows:
        key = (extra["bucket"], extra.get(group_by) if group_by else None)
        latency_sum = extra.pop("latency_ms_sum")
        row = by_key.get(key)
        if row is None:
            extra["avg_latency_ms"] = (
                latency_sum / extra["request_count"] if extra["request_count"] else 0.0
            )
            rows.append(extra)
            by_key[key] = extra
            continue
        count = row["request_count"] + extra["request_count"]
        row["avg_latency_ms"] = (
            (row["avg_latency_ms"] * row["request_count"] + latency_sum) / count
            if count
            else 0.0
        )
        for field in USAGE_SUMMED_FIELDS:
            row[field] += extra[field]
    rows.sort(key=lambda row: row["bucket"])
    return rows


def get_usage_timeseries(
    queryset, period_start, period_end, granularity, group_by=None, metric_buckets=None
):
    """Return time-bucketed usage data for charts.

    ``metric_buckets`` holds the counters of requests whose log is not stored
    (Gateway log storage off); they add to the same buckets.
    """
    TruncClass = get_trunc_class(granularity)

    filtered_qs = queryset.filter(
        started_at__gte=period_start, started_at__lte=period_end
    )

    base_annotate = {
        "request_count": Count("id"),
        "priced_request_count": Count("id", filter=PRICED_LOG_Q),
        "unpriced_request_count": Count("id", filter=UNPRICED_LOG_Q),
        "total_tokens": Coalesce(
            Sum("total_tokens"), Value(0), output_field=IntegerField()
        ),
        "input_tokens": Coalesce(
            Sum("input_tokens"), Value(0), output_field=IntegerField()
        ),
        "output_tokens": Coalesce(
            Sum("output_tokens"), Value(0), output_field=IntegerField()
        ),
        "total_cost": Coalesce(
            Sum("cost", filter=PRICED_LOG_Q),
            Value(Decimal("0")),
            output_field=DecimalField(),
        ),
        "error_count": Count("id", filter=_ANALYTICS_ERROR_Q),
        "avg_latency_ms": Coalesce(
            Avg("latency_ms"), Value(0), output_field=FloatField()
        ),
    }

    allowed_groups = {"model", "provider", *TAG_GROUPS}
    if group_by and group_by in allowed_groups:
        values_fields = ["bucket", group_by]
    else:
        group_by = None
        values_fields = ["bucket"]

    annotated = _annotate_tag_group(filtered_qs, group_by).annotate(
        bucket=TruncClass("started_at")
    )

    rows = list(
        annotated.values(*values_fields).annotate(**base_annotate).order_by("bucket")
    )
    rows = _merge_usage_rows(
        rows,
        _unstored_usage_rows(
            metric_buckets, period_start, period_end, TruncClass, group_by
        ),
        group_by,
    )
    if group_by in TAG_GROUPS:
        rows = _fold_small_usage_groups(rows, group_by)

    # Format decimal values
    for row in rows:
        bucket_cost = priced_total_or_none(
            row["total_cost"],
            row["priced_request_count"],
            row["unpriced_request_count"],
        )
        row["total_cost"] = str(bucket_cost) if bucket_cost is not None else None
        row["avg_latency_ms"] = round(row["avg_latency_ms"], 2)

    def _zero_row():
        return {
            "request_count": 0,
            "priced_request_count": 0,
            "unpriced_request_count": 0,
            "total_tokens": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_cost": "0",
            "error_count": 0,
            "avg_latency_ms": 0.0,
        }

    if group_by is None:
        series = _fill_empty_buckets(
            rows, period_start, period_end, granularity, _zero_row
        )
        return {"granularity": granularity, "series": series}
    else:
        groups = defaultdict(list)
        for row in rows:
            key = row.pop(group_by, UNKNOWN_GROUP)
            groups[key].append(row)

        # Fill each group
        for key in groups:
            groups[key] = _fill_empty_buckets(
                groups[key], period_start, period_end, granularity, _zero_row
            )

        return {
            "granularity": granularity,
            "group_by": group_by,
            "groups": dict(groups),
        }


# ---------------------------------------------------------------------------
# Function 3: Cost Breakdown
# ---------------------------------------------------------------------------


def get_cost_breakdown(
    queryset,
    period_start,
    period_end,
    group_by="model",
    top_n=10,
    metric_buckets=None,
):
    """Return cost breakdown by a categorical dimension.

    ``metric_buckets`` holds the counters of requests whose log is not stored
    (Gateway log storage off). They add to the totals and to the group of their
    model, provider or API key; for any other dimension they are in the unknown
    group. ``unstored_requests`` says how many there are.
    """
    allowed_groups = {
        "model",
        "provider",
        "api_key_id",
        "user_id",
        "routing_strategy",
        *TAG_GROUPS,
    }
    if group_by not in allowed_groups:
        group_by = "model"

    filtered_qs = queryset.filter(
        started_at__gte=period_start, started_at__lte=period_end
    )

    # Grand total
    grand_total_agg = filtered_qs.aggregate(
        grand_total=Coalesce(
            Sum("cost", filter=PRICED_LOG_Q),
            Value(Decimal("0")),
            output_field=DecimalField(),
        ),
        priced_request_count=Count("id", filter=PRICED_LOG_Q),
        unpriced_request_count=Count("id", filter=UNPRICED_LOG_Q),
    )
    unstored_rows = _unstored_rows(metric_buckets, period_start, period_end, group_by)
    grand_total = grand_total_agg["grand_total"]
    grand_priced = grand_total_agg["priced_request_count"]
    grand_unpriced = grand_total_agg["unpriced_request_count"]
    for extra in unstored_rows:
        grand_total += extra["total_cost"]
        grand_priced += extra["priced_request_count"]
        grand_unpriced += extra["unpriced_request_count"]
    grand_total_value = priced_total_or_none(grand_total, grand_priced, grand_unpriced)

    # Group and aggregate
    all_rows = list(
        _annotate_tag_group(filtered_qs, group_by)
        .values(group_by)
        .annotate(
            total_cost=Coalesce(
                Sum("cost", filter=PRICED_LOG_Q),
                Value(Decimal("0")),
                output_field=DecimalField(),
            ),
            priced_cost_sort=Sum("cost", filter=PRICED_LOG_Q),
            request_count=Count("id"),
            priced_request_count=Count("id", filter=PRICED_LOG_Q),
            unpriced_request_count=Count("id", filter=UNPRICED_LOG_Q),
            total_tokens=Coalesce(
                Sum("total_tokens"), Value(0), output_field=IntegerField()
            ),
        )
        .order_by(F("priced_cost_sort").desc(nulls_last=True), "-request_count")
    )
    if unstored_rows:
        by_name = _first_row_by_name(all_rows, group_by)
        for extra in unstored_rows:
            name = _group_name(extra, "group")
            if name not in by_name:
                by_name[name] = {
                    group_by: name,
                    **dict.fromkeys(COST_SUMMED_FIELDS, 0),
                }
                all_rows.append(by_name[name])
            for field in COST_SUMMED_FIELDS:
                by_name[name][field] += extra[field]
        # The order of the query above, now that the counters are added.
        all_rows.sort(
            key=lambda row: (
                row["priced_request_count"] == 0,
                -row["total_cost"],
                -row["request_count"],
            )
        )

    top_rows, remaining_rows = [], []
    for row in all_rows:
        keeps_own_row = len(top_rows) < top_n and not _folds_into_other(
            _group_name(row, group_by)
        )
        (top_rows if keeps_own_row else remaining_rows).append(row)

    breakdown = []
    for row in top_rows:
        cost = row["total_cost"]
        count = row["request_count"]
        priced_count = row["priced_request_count"]
        unpriced_count = row["unpriced_request_count"]
        row_cost = priced_total_or_none(cost, priced_count, unpriced_count)
        pct = (
            float(cost / grand_total * 100)
            if row_cost is not None and grand_total > 0
            else 0.0
        )
        avg_cost = _format_priced_avg(
            cost, priced_count, unpriced_count, empty_value="0.000000"
        )

        breakdown.append(
            {
                "name": _group_name(row, group_by),
                "total_cost": str(row_cost) if row_cost is not None else None,
                "percentage": round(pct, 2),
                "request_count": count,
                "priced_request_count": priced_count,
                "unpriced_request_count": unpriced_count,
                "unpriced_requests": unpriced_count,
                "total_tokens": row["total_tokens"],
                "avg_cost_per_request": avg_cost,
            }
        )

    # "Other" bucket
    if remaining_rows:
        other_cost = sum((r["total_cost"] for r in remaining_rows), Decimal("0"))
        other_count = sum(r["request_count"] for r in remaining_rows)
        other_priced = sum(r["priced_request_count"] for r in remaining_rows)
        other_unpriced = sum(r["unpriced_request_count"] for r in remaining_rows)
        other_row_cost = priced_total_or_none(other_cost, other_priced, other_unpriced)
        pct = (
            float(other_cost / grand_total * 100)
            if other_row_cost is not None and grand_total > 0
            else 0.0
        )
        other_avg = _format_priced_avg(
            other_cost, other_priced, other_unpriced, empty_value="0.000000"
        )
        other_cost_str = str(other_row_cost) if other_row_cost is not None else None

        breakdown.append(
            {
                "name": OTHER_GROUP,
                "total_cost": other_cost_str,
                "percentage": round(pct, 2),
                "request_count": other_count,
                "priced_request_count": other_priced,
                "unpriced_request_count": other_unpriced,
                "unpriced_requests": other_unpriced,
                "total_tokens": sum(r["total_tokens"] for r in remaining_rows),
                "avg_cost_per_request": other_avg,
            }
        )

    grand_total_str = str(grand_total_value) if grand_total_value is not None else None
    # ``unpriced_requests`` repeats ``unpriced_request_count`` under the name the
    # Gateway analytics UI reads for the range, each group and each model row.
    return {
        "group_by": group_by,
        "total_cost": grand_total_str,
        "priced_request_count": grand_priced,
        "unpriced_request_count": grand_unpriced,
        "unpriced_requests": grand_unpriced,
        "unstored_requests": sum(extra["request_count"] for extra in unstored_rows),
        "breakdown": breakdown,
    }


# ---------------------------------------------------------------------------
# Function 4: Latency Stats
# ---------------------------------------------------------------------------


def _add_unstored_latency(row, count_field, extra):
    """Count the requests of a counter row in a latency row, in place.

    The counters hold a sum of latencies, not one per request. It moves the
    average; percentiles, minimum and maximum stay those of the stored rows,
    and are unknown (None) where no row is stored.
    """
    stored = row[count_field]
    row[count_field] = stored + extra["request_count"]
    row["avg_ms"] = (row["avg_ms"] * stored + extra["latency_ms_sum"]) / row[
        count_field
    ]
    if not stored:
        for field in row:
            if field.endswith("_ms") and field != "avg_ms":
                row[field] = None


def get_latency_stats(
    queryset,
    period_start,
    period_end,
    granularity,
    group_by=None,
    metric_buckets=None,
):
    """Return latency stats with percentiles and timeseries.

    ``metric_buckets`` holds the counters of requests whose log is not stored
    (Gateway log storage off). They add to the counts and averages;
    ``summary.stored_requests`` says how many requests the percentiles are from.
    """
    TruncClass = get_trunc_class(granularity)

    filtered_qs = queryset.filter(
        started_at__gte=period_start, started_at__lte=period_end
    )

    # Overall summary
    summary_agg = filtered_qs.aggregate(
        avg_ms=Coalesce(Avg("latency_ms"), Value(0), output_field=FloatField()),
        min_ms=Coalesce(Min("latency_ms"), Value(0), output_field=IntegerField()),
        max_ms=Coalesce(Max("latency_ms"), Value(0), output_field=IntegerField()),
        total_requests=Count("id"),
    )

    # Overall percentiles (Python-side)
    latency_values = list(
        filtered_qs.order_by("latency_ms").values_list("latency_ms", flat=True)[
            :MAX_PERCENTILE_SAMPLE
        ]
    )
    pcts = _compute_percentiles(latency_values, (0.50, 0.90, 0.95, 0.99))

    unstored_rows = _unstored_rows(
        metric_buckets, period_start, period_end, trunc=TruncClass
    )

    summary = {
        "avg_ms": summary_agg["avg_ms"],
        "min_ms": summary_agg["min_ms"],
        "max_ms": summary_agg["max_ms"],
        "p50_ms": round(pcts[0.50], 2),
        "p90_ms": round(pcts[0.90], 2),
        "p95_ms": round(pcts[0.95], 2),
        "p99_ms": round(pcts[0.99], 2),
        "total_requests": summary_agg["total_requests"],
        "stored_requests": summary_agg["total_requests"],
    }
    for extra in unstored_rows:
        _add_unstored_latency(summary, "total_requests", extra)
    summary["avg_ms"] = round(summary["avg_ms"], 2)

    # Timeseries with basic aggregates
    ts_rows = list(
        filtered_qs.annotate(bucket=TruncClass("started_at"))
        .values("bucket")
        .annotate(
            avg_ms=Coalesce(Avg("latency_ms"), Value(0), output_field=FloatField()),
            min_ms=Coalesce(Min("latency_ms"), Value(0), output_field=IntegerField()),
            max_ms=Coalesce(Max("latency_ms"), Value(0), output_field=IntegerField()),
            request_count=Count("id"),
        )
        .order_by("bucket")
    )

    # Per-bucket percentiles (Python-side)
    raw_bucket_data = list(
        filtered_qs.annotate(bucket=TruncClass("started_at"))
        .values("bucket", "latency_ms")
        .order_by("bucket", "latency_ms")[:100_000]
    )

    bucket_latencies = defaultdict(list)
    for row in raw_bucket_data:
        bucket_latencies[row["bucket"]].append(row["latency_ms"])

    for ts_row in ts_rows:
        b = ts_row["bucket"]
        vals = bucket_latencies.get(b, [])
        bpcts = _compute_percentiles(vals, (0.50, 0.95, 0.99))
        ts_row["p50_ms"] = round(bpcts[0.50], 2)
        ts_row["p95_ms"] = round(bpcts[0.95], 2)
        ts_row["p99_ms"] = round(bpcts[0.99], 2)

    def _zero_latency():
        return {
            "avg_ms": 0.0,
            "min_ms": 0,
            "max_ms": 0,
            "request_count": 0,
            "p50_ms": 0.0,
            "p95_ms": 0.0,
            "p99_ms": 0.0,
        }

    by_bucket = {ts_row["bucket"]: ts_row for ts_row in ts_rows}
    for extra in unstored_rows:
        bucket = extra["bucket"]
        if bucket not in by_bucket:
            by_bucket[bucket] = {"bucket": bucket, **_zero_latency()}
            ts_rows.append(by_bucket[bucket])
        _add_unstored_latency(by_bucket[bucket], "request_count", extra)
    for ts_row in ts_rows:
        ts_row["avg_ms"] = round(ts_row["avg_ms"], 2)

    timeseries = _fill_empty_buckets(
        ts_rows, period_start, period_end, granularity, _zero_latency
    )

    return {
        "granularity": granularity,
        "summary": summary,
        "timeseries": timeseries,
    }


# ---------------------------------------------------------------------------
# Function 5: Error Breakdown
# ---------------------------------------------------------------------------


def get_error_breakdown(
    queryset,
    period_start,
    period_end,
    granularity="hour",
    group_by="status_code",
    top_n=10,
    metric_buckets=None,
):
    """Return error analysis with breakdown and timeseries.

    ``metric_buckets`` holds the counters of requests whose log is not stored
    (Gateway log storage off). Their errors add to the totals, to the timeseries
    and to the group of their model or provider; for any other dimension they
    are in the unknown group. ``unstored_errors`` says how many there are.
    """
    TruncClass = get_trunc_class(granularity)

    allowed_groups = {
        "status_code",
        "model",
        "provider",
        "error_message",
        ERROR_CATEGORY_GROUP,
        *TAG_GROUPS,
    }
    if group_by not in allowed_groups:
        group_by = "status_code"

    filtered_qs = queryset.filter(
        started_at__gte=period_start, started_at__lte=period_end
    )

    # Overall counts
    overall = filtered_qs.aggregate(
        total_requests=Count("id"),
        total_errors=Count("id", filter=_ANALYTICS_ERROR_Q),
    )
    unstored_buckets = _unstored_rows(
        metric_buckets, period_start, period_end, trunc=TruncClass
    )
    unstored_errors = sum(extra["error_count"] for extra in unstored_buckets)
    total_requests = overall["total_requests"] + sum(
        extra["request_count"] for extra in unstored_buckets
    )
    total_errors = overall["total_errors"] + unstored_errors
    overall_error_rate = (
        (total_errors / total_requests * 100) if total_requests > 0 else 0.0
    )

    # Breakdown
    error_qs = _annotate_tag_group(filtered_qs.filter(_ANALYTICS_ERROR_Q), group_by)

    if group_by == "error_message":
        group_field = "error_truncated"
        error_qs = error_qs.annotate(error_truncated=Substr("error_message", 1, 100))
    elif group_by == ERROR_CATEGORY_GROUP:
        # Who stopped the request; an error stored without it is its own group.
        group_field = group_by
        error_qs = error_qs.annotate(
            error_category=error_category_expression(UNKNOWN_GROUP)
        )
    else:
        group_field = group_by

    # The counters can move a group past the ones the database puts first.
    read_groups = max(top_n, MAX_MERGED_ERROR_GROUPS) if unstored_errors else top_n
    breakdown_rows = list(
        error_qs.values(group_field)
        .annotate(
            error_count=Count("id"),
            first_seen=Min("started_at"),
            last_seen=Max("started_at"),
        )
        .order_by("-error_count")[:read_groups]
    )
    unstored_only = set()
    if unstored_errors:
        by_name = _first_row_by_name(breakdown_rows, group_field)
        for extra in _unstored_rows(
            metric_buckets.filter(error_count__gt=0), period_start, period_end, group_by
        ):
            name = _group_name(extra, "group")
            row = by_name.get(name)
            if row is None:
                row = {**extra, group_field: name}
                by_name[name] = row
                breakdown_rows.append(row)
                unstored_only.add(name)
                continue
            row["error_count"] += extra["error_count"]
            row["first_seen"] = min(row["first_seen"], extra["first_seen"])
            row["last_seen"] = max(row["last_seen"], extra["last_seen"])
        breakdown_rows.sort(key=lambda row: -row["error_count"])
        breakdown_rows = breakdown_rows[:top_n]

    breakdown = []
    for row in breakdown_rows:
        name = _group_name(row, group_field)
        error_count = row["error_count"]
        pct_of_errors = (error_count / total_errors * 100) if total_errors > 0 else 0.0
        err_rate = (error_count / total_requests * 100) if total_requests > 0 else 0.0

        # Sample error message
        sample_msg = ""
        if group_by == "error_message":
            sample_msg = name
        elif name not in unstored_only:  # The counters hold no message.
            sample = (
                error_qs.filter(**{group_field: row[group_field]})
                .values_list("error_message", flat=True)
                .first()
            )
            sample_msg = sample or ""

        breakdown.append(
            {
                "name": name,
                "error_count": error_count,
                "percentage_of_errors": round(pct_of_errors, 2),
                "error_rate": round(err_rate, 2),
                "first_seen": (
                    row["first_seen"].isoformat() if row["first_seen"] else None
                ),
                "last_seen": row["last_seen"].isoformat() if row["last_seen"] else None,
                "sample_error_message": sample_msg,
            }
        )

    # Error timeseries
    ts_rows = list(
        filtered_qs.annotate(bucket=TruncClass("started_at"))
        .values("bucket")
        .annotate(
            error_count=Count("id", filter=_ANALYTICS_ERROR_Q),
            total_count=Count("id"),
        )
        .order_by("bucket")
    )

    by_bucket = {row["bucket"]: row for row in ts_rows}
    for extra in unstored_buckets:
        bucket = extra["bucket"]
        if bucket not in by_bucket:
            by_bucket[bucket] = {"bucket": bucket, "error_count": 0, "total_count": 0}
            ts_rows.append(by_bucket[bucket])
        by_bucket[bucket]["error_count"] += extra["error_count"]
        by_bucket[bucket]["total_count"] += extra["request_count"]

    for row in ts_rows:
        row["error_rate"] = round(
            (
                (row["error_count"] / row["total_count"] * 100)
                if row["total_count"] > 0
                else 0.0
            ),
            2,
        )

    def _zero_error_ts():
        return {"error_count": 0, "total_count": 0, "error_rate": 0.0}

    error_timeseries = _fill_empty_buckets(
        ts_rows, period_start, period_end, granularity, _zero_error_ts
    )

    return {
        "group_by": group_by,
        "total_requests": total_requests,
        "total_errors": total_errors,
        "overall_error_rate": round(overall_error_rate, 2),
        "unstored_errors": unstored_errors,
        "breakdown": breakdown,
        "error_timeseries": error_timeseries,
    }


# ---------------------------------------------------------------------------
# Function 6: Model Comparison
# ---------------------------------------------------------------------------


def _add_unstored_models(model_rows, unstored_rows):
    """Add the counters to the model rows, in place.

    Averages are weighted by requests. The counters hold no percentile and no
    guardrail result: a model without a stored row has None for both.
    """
    by_model = {row["model"]: row for row in model_rows}
    for extra in unstored_rows:
        model = extra["group"]
        row = by_model.get(model)
        if row is None:
            row = by_model[model] = {
                "model": model,
                "avg_input_tokens": 0.0,
                "avg_output_tokens": 0.0,
                "avg_latency_ms": 0.0,
                "error_count": 0,
                "cache_hit_count": 0,
                "guardrail_trigger_count": 0,
                "stored_requests": 0,
                **dict.fromkeys(COST_SUMMED_FIELDS, 0),
            }
            model_rows.append(row)
        counted = row["request_count"]
        for field in (*COST_SUMMED_FIELDS, "error_count", "cache_hit_count"):
            row[field] += extra[field]
        for average, total in (
            ("avg_input_tokens", "input_tokens"),
            ("avg_output_tokens", "output_tokens"),
            ("avg_latency_ms", "latency_ms_sum"),
        ):
            row[average] = (row[average] * counted + extra[total]) / row[
                "request_count"
            ]
    model_rows.sort(key=lambda row: -row["request_count"])


def get_model_comparison(
    queryset, period_start, period_end, models_list=None, metric_buckets=None
):
    """Return side-by-side model performance metrics.

    ``metric_buckets`` holds the counters of requests whose log is not stored
    (Gateway log storage off). They add to every count, sum and average here;
    percentiles and the guardrail rate are read from the ``stored_requests`` of
    the model.
    """
    filtered_qs = queryset.filter(
        started_at__gte=period_start, started_at__lte=period_end
    )

    if models_list:
        filtered_qs = filtered_qs.filter(model__in=models_list)
        if metric_buckets is not None:
            metric_buckets = metric_buckets.filter(model__in=models_list)

    # Main aggregation per model
    model_rows = list(
        filtered_qs.values("model")
        .annotate(
            request_count=Count("id"),
            priced_request_count=Count("id", filter=PRICED_LOG_Q),
            unpriced_request_count=Count("id", filter=UNPRICED_LOG_Q),
            total_tokens=Coalesce(
                Sum("total_tokens"), Value(0), output_field=IntegerField()
            ),
            avg_input_tokens=Coalesce(
                Avg("input_tokens"), Value(0), output_field=FloatField()
            ),
            avg_output_tokens=Coalesce(
                Avg("output_tokens"), Value(0), output_field=FloatField()
            ),
            total_cost=Coalesce(
                Sum("cost", filter=PRICED_LOG_Q),
                Value(Decimal("0")),
                output_field=DecimalField(),
            ),
            avg_latency_ms=Coalesce(
                Avg("latency_ms"), Value(0), output_field=FloatField()
            ),
            error_count=Count("id", filter=_ANALYTICS_ERROR_Q),
            cache_hit_count=Count("id", filter=Q(cache_hit=True)),
            guardrail_trigger_count=Count("id", filter=Q(guardrail_triggered=True)),
        )
        .order_by("-request_count")
    )

    for row in model_rows:
        row["stored_requests"] = row["request_count"]
    unstored_rows = _unstored_rows(metric_buckets, period_start, period_end, "model")
    if unstored_rows:
        _add_unstored_models(model_rows, unstored_rows)

    # Pre-fetch dominant provider for all models in a single query
    provider_counts = list(
        filtered_qs.values("model", "provider")
        .annotate(cnt=Count("id"))
        .order_by("model", "-cnt")
    )
    if unstored_rows:
        counts = Counter(
            {(pc["model"], pc["provider"]): pc["cnt"] for pc in provider_counts}
        )
        for pc in (
            metric_buckets.filter(
                bucket_start__gte=period_start, bucket_start__lte=period_end
            )
            .values("model", "provider")
            .annotate(cnt=Sum("request_count"))
        ):
            counts[(pc["model"], pc["provider"])] += pc["cnt"]
        provider_counts = [
            {"model": model, "provider": provider}
            for (model, provider), _ in counts.most_common()
        ]
    # Build model -> dominant provider map (first entry per model has highest count)
    dominant_provider = {}
    for pc in provider_counts:
        if pc["model"] not in dominant_provider:
            dominant_provider[pc["model"]] = pc["provider"]

    # Pre-fetch all latency values grouped by model in a single query
    all_latencies = list(
        filtered_qs.values("model", "latency_ms").order_by("model", "latency_ms")[
            :MAX_PERCENTILE_SAMPLE
        ]
    )
    model_latencies = defaultdict(list)
    for row in all_latencies:
        model_latencies[row["model"]].append(row["latency_ms"])

    models = []
    for row in model_rows:
        model_name = row["model"]
        request_count = row["request_count"]

        provider = dominant_provider.get(model_name, "unknown")

        # Per-model percentiles from pre-fetched data, unknown without a stored row
        stored_requests = row["stored_requests"]
        percentiles = {
            fraction: round(value, 2) if stored_requests else None
            for fraction, value in _compute_percentiles(
                model_latencies.get(model_name, []), (0.50, 0.95, 0.99)
            ).items()
        }

        # Derived fields
        priced_count = row["priced_request_count"]
        unpriced_count = row["unpriced_request_count"]
        model_cost = priced_total_or_none(
            row["total_cost"], priced_count, unpriced_count
        )
        avg_cost = _format_priced_avg(
            row["total_cost"], priced_count, unpriced_count, empty_value="0"
        )
        error_rate = (
            (row["error_count"] / request_count * 100) if request_count > 0 else 0.0
        )
        cache_hit_rate = (
            (row["cache_hit_count"] / request_count * 100) if request_count > 0 else 0.0
        )
        guardrail_rate = (
            round(row["guardrail_trigger_count"] / stored_requests * 100, 2)
            if stored_requests > 0
            else None
        )

        # Tokens per second
        avg_latency_s = row["avg_latency_ms"] / 1000 if row["avg_latency_ms"] > 0 else 0
        avg_total_tokens = (
            (row["total_tokens"] / request_count) if request_count > 0 else 0
        )
        tokens_per_second = (
            (avg_total_tokens / avg_latency_s) if avg_latency_s > 0 else 0.0
        )

        models.append(
            {
                "model": model_name,
                "provider": provider,
                "request_count": request_count,
                "stored_requests": stored_requests,
                "priced_request_count": priced_count,
                "unpriced_request_count": unpriced_count,
                "unpriced_requests": unpriced_count,
                "total_tokens": row["total_tokens"],
                "avg_input_tokens": round(row["avg_input_tokens"], 1),
                "avg_output_tokens": round(row["avg_output_tokens"], 1),
                "total_cost": str(model_cost) if model_cost is not None else None,
                "avg_cost_per_request": avg_cost,
                "avg_latency_ms": round(row["avg_latency_ms"], 2),
                "p50_latency_ms": percentiles[0.50],
                "p95_latency_ms": percentiles[0.95],
                "p99_latency_ms": percentiles[0.99],
                "error_count": row["error_count"],
                "error_rate": round(error_rate, 2),
                "cache_hit_rate": round(cache_hit_rate, 2),
                "guardrail_trigger_rate": guardrail_rate,
                "tokens_per_second": round(tokens_per_second, 1),
            }
        )

    return {"models": models}


# ---------------------------------------------------------------------------
# Function 7: Guardrail Overview
# ---------------------------------------------------------------------------


def get_guardrail_overview(queryset, start, end):
    """Aggregate guardrail KPIs for the time range."""
    qs = queryset.filter(started_at__gte=start, started_at__lte=end)

    total = qs.count()
    triggered = qs.filter(guardrail_triggered=True).count()
    trigger_rate = (triggered / total * 100) if total > 0 else 0.0

    # Parse guardrail_results JSON for block/warn breakdown
    blocks = 0
    warns = 0
    total_latency = 0.0
    latency_count = 0
    rule_counts = defaultdict(int)

    triggered_qs = qs.filter(guardrail_triggered=True).values_list(
        "guardrail_results", flat=True
    )[:10000]

    for result in triggered_qs:
        # Gateway sends guardrail_results as a list of check objects:
        # [{"name": "pii-detection", "score": 1, "action": "block", ...}]
        checks = []
        if isinstance(result, list):
            checks = result
        elif isinstance(result, dict):
            checks = result.get("checks", [])
        else:
            continue

        for check in checks:
            if not isinstance(check, dict):
                continue
            action = check.get("action", "")
            if action == "block":
                blocks += 1
            elif action == "warn":
                warns += 1
            name = check.get("name", "unknown")
            rule_counts[name] += 1
            lat = check.get("latency_ms")
            if lat is not None:
                total_latency += float(lat)
                latency_count += 1

    top_rule = max(rule_counts, key=rule_counts.get) if rule_counts else None
    avg_latency = round(total_latency / latency_count, 2) if latency_count > 0 else 0.0

    return {
        "total_requests": total,
        "guardrail_triggered": triggered,
        "trigger_rate": round(trigger_rate, 2),
        "block_count": blocks,
        "warn_count": warns,
        "block_rate": round(blocks / total * 100, 2) if total > 0 else 0.0,
        "warn_rate": round(warns / total * 100, 2) if total > 0 else 0.0,
        "avg_guardrail_latency_ms": avg_latency,
        "top_triggered_rule": top_rule,
        "top_triggered_rule_count": rule_counts.get(top_rule, 0) if top_rule else 0,
    }


# ---------------------------------------------------------------------------
# Function 8: Guardrail Per-Rule Breakdown
# ---------------------------------------------------------------------------


def get_guardrail_rules(queryset, start, end):
    """Per-rule breakdown of guardrail triggers."""
    qs = queryset.filter(
        started_at__gte=start,
        started_at__lte=end,
        guardrail_triggered=True,
    ).values_list("guardrail_results", flat=True)[:10000]

    rules = defaultdict(
        lambda: {
            "trigger_count": 0,
            "block_count": 0,
            "warn_count": 0,
            "total_latency_ms": 0.0,
            "latency_samples": 0,
        }
    )

    for result in qs:
        # Gateway sends guardrail_results as a list of check objects
        checks = []
        if isinstance(result, list):
            checks = result
        elif isinstance(result, dict):
            checks = result.get("checks", [])
        else:
            continue

        for check in checks:
            if not isinstance(check, dict):
                continue
            name = check.get("name", "unknown")
            rules[name]["trigger_count"] += 1
            action = check.get("action", "")
            if action == "block":
                rules[name]["block_count"] += 1
            elif action == "warn":
                rules[name]["warn_count"] += 1
            lat = check.get("latency_ms")
            if lat is not None:
                rules[name]["total_latency_ms"] += float(lat)
                rules[name]["latency_samples"] += 1

    result_list = []
    for name, data in sorted(rules.items(), key=lambda x: -x[1]["trigger_count"]):
        avg_lat = (
            round(data["total_latency_ms"] / data["latency_samples"], 2)
            if data["latency_samples"] > 0
            else 0.0
        )
        result_list.append(
            {
                "rule": name,
                "trigger_count": data["trigger_count"],
                "block_count": data["block_count"],
                "warn_count": data["warn_count"],
                "avg_latency_ms": avg_lat,
            }
        )

    return {"rules": result_list}


# ---------------------------------------------------------------------------
# Function 9: Guardrail Trends
# ---------------------------------------------------------------------------


def get_guardrail_trends(queryset, start, end, granularity="hour"):
    """Time-bucketed guardrail trigger counts."""
    if granularity not in ALLOWED_GRANULARITIES:
        granularity = "hour"
    trunc_cls = get_trunc_class(granularity)

    qs = queryset.filter(
        started_at__gte=start,
        started_at__lte=end,
        guardrail_triggered=True,
    )

    buckets = (
        qs.annotate(bucket=trunc_cls("started_at"))
        .values("bucket")
        .annotate(
            trigger_count=Count("id"),
        )
        .order_by("bucket")
    )

    # Fill empty buckets
    delta = GRANULARITY_DELTA.get(granularity, timedelta(hours=1))
    bucket_map = {row["bucket"]: row["trigger_count"] for row in buckets}

    series = []
    current = _truncate_dt(start, granularity)
    while current <= end:
        series.append(
            {
                "timestamp": current.isoformat(),
                "trigger_count": bucket_map.get(current, 0),
            }
        )
        current += delta

    return {
        "granularity": granularity,
        "series": series,
    }


# ---------------------------------------------------------------------------
# Request-log volume strip (follows AgentccRequestLogViewSet filters)
# ---------------------------------------------------------------------------

MAX_CHART_BUCKETS = 2000
MAX_CHART_REQUESTS = 2_000_000
MAX_ZONE_NAME_LENGTH = 64
UTC_ZONE_NAME = "UTC"
CALENDAR_GRANULARITIES = frozenset({"day", "week", "month"})


class InvalidGranularity(ValueError):
    """An unsupported bucket granularity value."""


class ChartWindowTooLarge(ValueError):
    """A chart window with more buckets or requests than a chart may read."""


def check_volume_window(organization, period_start, period_end):
    """Refuse a window with more than MAX_CHART_REQUESTS of the organization's
    requests: every filter reads the window's rows, which takes too long.

    The base manager reads the (organization, -started_at) index alone, so
    looking does not cost what it refuses.
    """
    window = AgentccRequestLog._base_manager.filter(
        organization=organization,
        started_at__gte=period_start,
        started_at__lte=period_end,
    )
    if window[MAX_CHART_REQUESTS : MAX_CHART_REQUESTS + 1].exists():
        raise ChartWindowTooLarge(
            f"This time range has more than {MAX_CHART_REQUESTS:,} requests, too "
            "many for the chart. Choose a shorter time range."
        )


@cache
def _renamed_zones():
    """Old IANA zone names, each with the name it has now."""
    data = files("tzdata").joinpath("zoneinfo", "tzdata.zi").read_text("utf-8")
    links = (line.split() for line in data.splitlines() if line.startswith("L "))
    return {old: name for _, name, old in links}


def parse_time_zone(query_params):
    """The zone calendar buckets are cut in: ``tz`` when it names a known IANA
    zone, else UTC.

    Browsers still send old names (Asia/Calcutta), which the database may not
    know, so the zone carries its name of today.
    """
    name = (query_params.get("tz") or "").strip()
    if not name or len(name) > MAX_ZONE_NAME_LENGTH or name == UTC_ZONE_NAME:
        return UTC
    try:
        return ZoneInfo(_renamed_zones().get(name, name))
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return UTC


def zone_name(zone):
    """The name a series echoes as ``time_zone``: the IANA key, or UTC."""
    return getattr(zone, "key", None) or UTC_ZONE_NAME


def parse_volume_time_range(query_params):
    """Strict time-range parser for the volume strip: rejects unknown granularities."""
    raw_granularity = query_params.get("granularity")
    if raw_granularity and raw_granularity not in ALLOWED_GRANULARITIES:
        raise InvalidGranularity(f"Unsupported granularity: {raw_granularity}")
    return parse_time_range(query_params)


def _calendar_bucket_date(dt, granularity, zone):
    local = dt.astimezone(zone)
    if granularity == "day":
        return local.date()
    if granularity == "week":
        return local.date() - timedelta(days=local.weekday())
    return date(local.year, local.month, 1)


def _next_calendar_bucket_date(bucket_date, granularity):
    if granularity == "day":
        return bucket_date + timedelta(days=1)
    if granularity == "week":
        return bucket_date + timedelta(days=7)
    if bucket_date.month == 12:
        return date(bucket_date.year + 1, 1, 1)
    return date(bucket_date.year, bucket_date.month + 1, 1)


def _volume_bucket_start(dt, granularity, zone=UTC):
    if granularity in CALENDAR_GRANULARITIES:
        bucket_date = _calendar_bucket_date(dt, granularity, zone)
        return datetime(
            bucket_date.year, bucket_date.month, bucket_date.day, tzinfo=zone
        ).astimezone(UTC)
    utc_dt = dt.astimezone(UTC)
    if granularity == "minute":
        return utc_dt.replace(second=0, microsecond=0)
    return utc_dt.replace(minute=0, second=0, microsecond=0)


def _volume_bucket_count(period_start, period_end, granularity, zone):
    if granularity in CALENDAR_GRANULARITIES:
        start_date = _calendar_bucket_date(period_start, granularity, zone)
        end_date = _calendar_bucket_date(period_end, granularity, zone)
        if granularity == "day":
            return (end_date - start_date).days + 1
        if granularity == "week":
            return ((end_date - start_date).days // 7) + 1
        return (
            (end_date.year - start_date.year) * 12
            + (end_date.month - start_date.month)
            + 1
        )
    delta = GRANULARITY_DELTA[granularity]
    return int((period_end - period_start) / delta) + 1


def _iter_volume_buckets(period_start, period_end, granularity, zone):
    if granularity in CALENDAR_GRANULARITIES:
        current_date = _calendar_bucket_date(period_start, granularity, zone)
        end_date = _calendar_bucket_date(period_end, granularity, zone)
        while current_date <= end_date:
            yield datetime(
                current_date.year, current_date.month, current_date.day, tzinfo=zone
            ).astimezone(UTC)
            current_date = _next_calendar_bucket_date(current_date, granularity)
        return
    delta = GRANULARITY_DELTA[granularity]
    current = _volume_bucket_start(period_start, granularity, zone)
    while current <= period_end:
        yield current
        current += delta


def get_request_volume(queryset, period_start, period_end, granularity, zone=UTC):
    """Requests, errors and refusals per time bucket over ``queryset``."""
    if granularity not in ALLOWED_GRANULARITIES:
        raise InvalidGranularity(f"Unsupported granularity: {granularity}")
    buckets = _volume_bucket_count(period_start, period_end, granularity, zone)
    if buckets > MAX_CHART_BUCKETS:
        raise ChartWindowTooLarge(
            f"This window has {buckets:,} {granularity} buckets; a chart takes "
            f"at most {MAX_CHART_BUCKETS:,}. Choose a shorter window or a "
            "larger bucket size."
        )

    trunc_cls = TRUNC_MAP[granularity]
    trunc_expr = (
        trunc_cls("started_at", tzinfo=zone)
        if granularity in CALENDAR_GRANULARITIES
        else trunc_cls("started_at", tzinfo=UTC)
    )
    refused = error_category_q(REFUSED_CATEGORIES)

    rows = list(
        queryset.filter(started_at__gte=period_start, started_at__lte=period_end)
        .annotate(bucket=trunc_expr)
        .values("bucket")
        .annotate(
            request_count=Count("id"),
            error_count=Count("id", filter=_ANALYTICS_ERROR_Q & ~refused),
            refused_count=Count("id", filter=refused),
        )
        .order_by("bucket")
    )

    series_by_bucket = defaultdict(list)
    for row in rows:
        b = row["bucket"]
        if b is not None:
            b = b.astimezone(UTC)
            series_by_bucket[b].append(
                {
                    "bucket": b,
                    "request_count": row["request_count"],
                    "error_count": row["error_count"],
                    "refused_count": row["refused_count"],
                }
            )

    filled = []
    for current in _iter_volume_buckets(period_start, period_end, granularity, zone):
        if current in series_by_bucket:
            filled.extend(series_by_bucket.pop(current))
        else:
            filled.append(
                {
                    "bucket": current,
                    "request_count": 0,
                    "error_count": 0,
                    "refused_count": 0,
                }
            )
    if series_by_bucket:
        for bucket in sorted(series_by_bucket):
            filled.extend(series_by_bucket[bucket])
        filled.sort(key=lambda point: point["bucket"])

    return {
        "granularity": granularity,
        "time_zone": zone_name(zone),
        "series": filled,
    }
