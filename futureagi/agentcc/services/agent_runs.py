"""Agent runs, added up from the request logs that carry a run id.

A run is every request sent with one ``x-agentcc-run-id``. The request logs are
its only record, so a run is read by grouping them. The caller passes the logs
to read, already limited to the rows the requester may see and, for a list, to
a period: a run in that list covers its requests in the period.
"""

from datetime import timedelta
from typing import Any

from django.contrib.postgres.aggregates import ArrayAgg
from django.db.models import (
    Count,
    DateTimeField,
    DurationField,
    ExpressionWrapper,
    F,
    Max,
    Min,
    Q,
    QuerySet,
    Sum,
    Value,
)
from django.db.models.functions import Coalesce

from agentcc.services.cost_pricing import PRICED_LOG_Q, UNPRICED_LOG_Q

DEFAULT_PERIOD = timedelta(days=7)

_MILLISECOND = Value(timedelta(milliseconds=1), output_field=DurationField())
_CALL_END = ExpressionWrapper(
    F("started_at")
    + ExpressionWrapper(F("latency_ms") * _MILLISECOND, output_field=DurationField()),
    output_field=DateTimeField(),
)

# A call the caller stopped is stored with is_error False (status 499), so it
# is not an error here either, as in Sessions and Analytics.
_TOTALS = {
    "request_count": Count("id"),
    "error_count": Count("id", filter=Q(is_error=True)),
    "unpriced_request_count": Count("id", filter=UNPRICED_LOG_Q),
    "total_cost": Sum("cost", filter=PRICED_LOG_Q),
    "total_tokens": Sum("total_tokens"),
    "total_latency_ms": Sum("latency_ms"),
    "first_request_at": Min("started_at"),
    "last_request_at": Max("started_at"),
    # First start to last end.
    "duration": ExpressionWrapper(
        Max(_CALL_END) - Min("started_at"), output_field=DurationField()
    ),
}

_SORT_KEYS = {
    name: _TOTALS[name]
    for name in (
        "last_request_at",
        "request_count",
        "error_count",
        "total_cost",
        "total_tokens",
        "duration",
    )
} | {"agent_id": ArrayAgg("agent_id", filter=Q(agent_id__gt=""), order_by="started_at")}
ORDERINGS = [sign + key for key in _SORT_KEYS for sign in ("-", "")]
DEFAULT_ORDERING = "-last_request_at"

_SEARCHED = ("agent_run_id", "agent_id", "agent_workflow", "agent_step", "model")
# Output name: log column. A run takes the first value its calls carry.
_FIRST_OF = {
    "agent_id": "agent_id",
    "workflow": "agent_workflow",
    "env": "agent_env",
    "framework": "agent_framework",
    "parent_run_id": "agent_parent_run_id",
    "root_run_id": "agent_root_run_id",
}
# Output name: log column. A run lists every value, first used first.
_EVERY = {"steps": "agent_step", "models": "model"}


def _search(logs: QuerySet, text: str) -> QuerySet:
    """Every log of the runs with a call that matches ``text``."""
    match = Q()
    for column in _SEARCHED:
        match |= Q(**{f"{column}__icontains": text})
    return logs.filter(agent_run_id__in=logs.filter(match).values("agent_run_id"))


def run_ids(
    logs: QuerySet, *, search: str = "", ordering: str = DEFAULT_ORDERING
) -> QuerySet:
    """The run ids in ``logs`` in order, reading only the key they are sorted by."""
    logs = logs.filter(agent_run_id__gt="")
    if search:
        logs = _search(logs, search)
    name = ordering.lstrip("-")
    # Of a run's agents the list shows the first one, so it sorts by that one.
    key = F("sort_key__0" if name == "agent_id" else "sort_key")
    order = key.desc if ordering.startswith("-") else key.asc
    ids: QuerySet = (
        logs.order_by()
        .values("agent_run_id")
        .annotate(sort_key=_SORT_KEYS[name])
        .order_by(order(nulls_last=True), "agent_run_id")
        .values_list("agent_run_id", flat=True)
    )
    return ids


def _totals(row: dict[str, Any]) -> dict[str, Any]:
    duration = row.pop("duration")
    row["duration_ms"] = (
        round(duration / timedelta(milliseconds=1)) if duration is not None else 0
    )
    return row


def runs(logs: QuerySet, ids: list[str]) -> list[dict[str, Any]]:
    """The runs ``ids`` with their totals over ``logs``, in the order of ``ids``."""
    logs = logs.filter(agent_run_id__in=ids).order_by()
    found = {}
    for row in logs.values("agent_run_id").annotate(**_TOTALS):
        run = {"run_id": row.pop("agent_run_id"), **_totals(row)}
        run |= dict.fromkeys(_FIRST_OF, "")
        run |= {name: [] for name in _EVERY}
        found[run["run_id"]] = run

    # One row per combination a run used, the earliest first.
    named = (
        logs.values("agent_run_id", *_FIRST_OF.values(), *_EVERY.values())
        .annotate(first_used_at=Min("started_at"))
        .order_by("first_used_at", "agent_step", "model")
    )
    for row in named:
        if row["agent_run_id"] not in found:
            continue  # its first call was stored after the totals were read
        run = found[row["agent_run_id"]]
        for name, column in _FIRST_OF.items():
            run[name] = run[name] or row[column] or ""
        for name, column in _EVERY.items():
            if row[column] and row[column] not in run[name]:
                run[name].append(row[column])
    return [found[run_id] for run_id in ids if run_id in found]


def _breakdown(logs: QuerySet, column: str) -> list[dict[str, Any]]:
    """Totals per value of ``column``, "" for the calls without one."""
    rows = (
        logs.order_by()
        .annotate(key=Coalesce(column, Value("")))
        .values("key")
        .annotate(**_TOTALS)
        .order_by("first_request_at", "key")
    )
    return [_totals(row) for row in rows]


def run_summary(logs: QuerySet, run_id: str) -> dict[str, Any] | None:
    """One run over all of its calls in ``logs``, or None when it has none."""
    logs = logs.filter(agent_run_id=run_id)
    found = runs(logs, [run_id])
    if not found:
        return None
    return {
        **found[0],
        "by_step": _breakdown(logs, "agent_step"),
        # A denied tool call never reached a model.
        "by_model": _breakdown(logs.exclude(error_category="denied"), "model"),
    }
