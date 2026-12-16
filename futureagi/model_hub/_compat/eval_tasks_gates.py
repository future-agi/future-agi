"""Pre-evaluation task gates. Recorded cost, not projected provider charges."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

try:
    from tracer.services.eval_quality import pg_scored_q
except ImportError:
    from django.db.models import Q

    def pg_scored_q(*_a, **_kw):
        return Q()


SPEND_REASON = "weekly spend limit reached"
MAX_UPSTREAM_ATTEMPTS = 3  # Same bounded activity attempts as the workflow.
UPSTREAM_MISSING = "upstream result missing"
# The upstream entry exists and is still pending or running. Never recorded:
# the run hands the entry back to wait (see ``upstream_backoff``).
UPSTREAM_IN_FLIGHT = "upstream in flight"
UPSTREAM_BACKOFF_START = timedelta(seconds=5)
UPSTREAM_BACKOFF_CAP = timedelta(minutes=5)
# How long an entry may wait on an in-flight upstream before it is skipped
# with ``UPSTREAM_MISSING``.
UPSTREAM_MAX_WAIT = timedelta(minutes=30)


def upstream_backoff(waits):
    """The wait before the next claim of an entry that has waited ``waits``
    times on an in-flight upstream: 5 s, doubling, at most 5 min."""
    return min(UPSTREAM_BACKOFF_START * 2 ** min(waits, 16), UPSTREAM_BACKOFF_CAP)


class UpstreamPending(Exception):
    """Retryable dependency wait; never a completed skip or evaluator failure."""


def validate_dependency(
    task_id, project_id, upstream_id, upstream_project_id, next_task
):
    if str(project_id) != str(upstream_project_id):
        raise ValueError("Upstream task must belong to the same project.")
    seen = {str(task_id)} if task_id else set()
    while upstream_id:
        key = str(upstream_id)
        if key in seen:
            raise ValueError("Upstream task condition would create a cycle.")
        seen.add(key)
        upstream_id = next_task(key)


def upstream_decision(condition, result, *, attempt=1, matcher=None):
    if result is None or result.status in ("pending", "running"):
        return UPSTREAM_MISSING if attempt >= MAX_UPSTREAM_ATTEMPTS else "deferred"
    if result.status != "completed" or result.error:
        return "upstream condition not met"
    if matcher is None:
        from model_hub._compat.eval_tasks_webhook_stub import _matches

        matcher = _matches
    value = next(
        (v for v in (result.output_bool, result.output_float) if v is not None),
        result.output_str_list or result.output_str,
    )
    if isinstance(value, list) and len(value) == 1:
        value = value[0]
    return None if matcher(condition, value) else "upstream condition not met"


def upstream_gate(task, entry, *, attempt=1, wait_in_flight=False):
    """None when the entry may run, else why it may not. With
    ``wait_in_flight``, an upstream entry that exists and is still pending or
    running gives ``UPSTREAM_IN_FLIGHT`` for the caller to wait on, whatever
    the attempt; a missing upstream entry is retried, then skipped, as before.
    """
    # Task-like callers predating these optional fields behave as before.
    condition = getattr(task, "run_condition", None)
    if not condition:
        return None
    if entry.target_type == "session":
        # Session results are per revision and are not matched yet: never let
        # a stale upstream result allow a paid run (the API refuses these).
        return "upstream condition not met"
    from tracer.models.observation_span import EvalLogger

    source_field = {
        "span": "observation_span_id",
        "trace": "trace_id",
        "session": "trace_session_id",
    }[entry.target_type]
    result = (
        EvalLogger.objects.filter(
            # A late span's upstream result is not assessed: it never gates.
            pg_scored_q("observation_span__"),
            eval_task_id=condition["task_id"],
            custom_eval_config_id=condition["eval_config_id"],
            target_type=entry.target_type,
            **{source_field: getattr(entry, source_field)},
        )
        .order_by("-updated_at", "-id")
        .first()
    )
    if (
        wait_in_flight
        and result is not None
        and result.status in ("pending", "running")
    ):
        return UPSTREAM_IN_FLIGHT
    decision = upstream_decision(condition, result, attempt=attempt)
    if decision == "deferred":
        raise UpstreamPending("Waiting for upstream evaluation result")
    return decision


def week_start(now):
    now = now.astimezone(UTC)  # noqa: UP017
    return now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
        days=now.weekday()
    )


def recorded_spend(task_id, start):
    """Known evaluator USD for the week, or None if any charge is unknown."""
    try:
        from tracer.models.eval_task import EvalTaskCost
    except ImportError:
        return None

    # A replica lag must not hide a charge from the next execution.
    rows = EvalTaskCost.objects.using("default").filter(
        task_id=str(task_id),
        incurred_at__gte=start,
        incurred_at__lt=start + timedelta(days=7),
    )
    total = Decimal("0")
    for cost in rows.values_list("cost", flat=True).iterator():
        if cost is None:
            return None
        total += cost
    return total


def spend_gate(task, *, now=None, reader=None):
    limit = getattr(task, "weekly_spend_limit_usd", None)
    if limit is None:
        return None
    total = (reader or recorded_spend)(task.id, week_start(now or datetime.now(UTC)))
    if total is None:  # noqa: UP017
        return "spend unknown"
    return SPEND_REASON if total >= Decimal(str(limit)) else None


def spend_limit_reached(task, *, now=None, reader=None):
    return spend_gate(task, now=now, reader=reader) is not None
