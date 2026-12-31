"""Agent runs, grouped from the request logs that carry a run id.

There is no run table: a run is the requests one ``x-agentcc-run-id`` came with
(request_log_facts). The list groups the requests of a bounded time window in
SQL and describes only the runs of the page it answers.
"""

from datetime import timedelta

from django.db.models import (
    Case,
    Count,
    DateTimeField,
    DurationField,
    ExpressionWrapper,
    F,
    IntegerField,
    Max,
    Min,
    Q,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce

from agentcc.services.cost_pricing import PRICED_LOG_Q, UNPRICED_LOG_Q
from agentcc.services.request_log_facts import (
    FACTS_KEY,
    UNRECORDED_AGENT_Q,
    agent_q,
    agent_text,
)

_AGENT_PATH = f"metadata__{FACTS_KEY}__agent"
# A failed request, by the rule a run's own page counts its calls with.
_FAILED_Q = Q(is_error=True) | Q(status_code__gte=400)
_ANSWERED_AT = ExpressionWrapper(
    F("started_at")
    + ExpressionWrapper(
        F("latency_ms") * Value(timedelta(milliseconds=1)),
        output_field=DurationField(),
    ),
    output_field=DateTimeField(),
)


def _in_window(queryset, start, end):
    return queryset.filter(started_at__gte=start, started_at__lte=end)


def group_runs(queryset, start, end, search=""):
    """One row per run with a request in the window, last active first.

    Every number covers the run's requests in the window.
    """
    runs = (
        _in_window(queryset, start, end)
        .order_by()
        .annotate(run_id=agent_text("run_id"))
        .filter(run_id__isnull=False)
        .values("run_id")
        .annotate(
            request_count=Count("id"),
            error_count=Count("id", filter=_FAILED_Q),
            unpriced_request_count=Count("id", filter=UNPRICED_LOG_Q),
            total_cost=Sum("cost", filter=PRICED_LOG_Q),
            total_tokens=Coalesce(Sum("total_tokens"), Value(0)),
            first_request_at=Min("started_at"),
            last_request_at=Max("started_at"),
            ended_at=Max(_ANSWERED_AT),
        )
    )
    search = (search or "").strip()
    if search:
        found = Q(model__icontains=search)
        for field in ("run_id", "agent_id", "workflow", "step"):
            found |= Q(**{f"{_AGENT_PATH}__{field}__icontains": search})
        # A run is listed whole when one of its requests matches.
        runs = runs.annotate(found=Count("id", filter=found)).filter(found__gt=0)
    return runs.order_by("-last_request_at", "run_id")


def count_unrecorded(queryset, start, end):
    """Agent requests in the window whose run id was not kept."""
    return _in_window(queryset, start, end).filter(UNRECORDED_AGENT_Q).count()


def _in_first_use_order(rows, column):
    """``{run id: [values]}``, each run's values in the order it first used them."""
    values: dict[str, list[str]] = {}
    for row in (
        rows.values("run_id", column)
        .annotate(first_used=Min("started_at"))
        .order_by("first_used", column)
    ):
        values.setdefault(row["run_id"], []).append(row[column])
    return values


def describe_runs(queryset, runs):
    """The grouped rows of one page, with each run's agent, steps and models."""
    if not runs:
        return []
    rows = (
        _in_window(
            queryset,
            min(run["first_request_at"] for run in runs),
            max(run["last_request_at"] for run in runs),
        )
        .filter(agent_q("run_id", [run["run_id"] for run in runs]))
        .order_by()
        .annotate(run_id=agent_text("run_id"))
    )
    steps = _in_first_use_order(
        rows.annotate(step=agent_text("step")).filter(step__isnull=False), "step"
    )
    models = _in_first_use_order(rows.exclude(model=""), "model")
    # The first request that names its agent says whose run it is.
    origins = {
        row["run_id"]: row
        for row in rows.annotate(
            origin_agent_id=agent_text("agent_id"),
            workflow=agent_text("workflow"),
            env=agent_text("env"),
            parent_run_id=agent_text("parent_run_id"),
            unnamed=Case(
                When(**{f"{_AGENT_PATH}__agent_id__isnull": True}, then=1),
                default=0,
                output_field=IntegerField(),
            ),
        )
        .order_by("run_id", "unnamed", "started_at", "id")
        .distinct("run_id")
        .values("run_id", "origin_agent_id", "workflow", "env", "parent_run_id")
    }
    described = []
    for run in runs:
        origin = origins.get(run["run_id"], {})
        described.append(
            {
                **run,
                "agent_id": origin.get("origin_agent_id"),
                "workflow": origin.get("workflow"),
                "env": origin.get("env"),
                "parent_run_id": origin.get("parent_run_id"),
                "steps": steps.get(run["run_id"], []),
                "models": models.get(run["run_id"], []),
                "duration_ms": round(
                    (run["ended_at"] - run["first_request_at"]).total_seconds() * 1000
                ),
            }
        )
    return described
