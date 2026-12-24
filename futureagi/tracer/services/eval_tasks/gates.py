"""Pre-evaluation task gates. Recorded cost, not projected provider charges."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import structlog
from django.core.cache import cache

from tracer.services.eval_quality import pg_scored_q

logger = structlog.get_logger(__name__)

SPEND_REASON = "weekly spend limit reached"
SPEND_UNKNOWN_REASON = "spend unknown"
# Every reason ``spend_gate`` gives: the entry was held back unevaluated.
SPEND_SKIP_REASONS = (SPEND_REASON, SPEND_UNKNOWN_REASON)
# Far longer than a charge takes from its time to its commit (``running_spend``).
SPEND_SETTLES_AFTER = timedelta(minutes=5)
CONDITION_NOT_MET = "run condition not met"
UPSTREAM_MISSING = "upstream result missing"
# Every reason ``upstream_gate`` records: the run condition left the row out.
CONDITION_SKIP_REASONS = (CONDITION_NOT_MET, UPSTREAM_MISSING)
# The upstream result may still come. Never recorded: the run hands the entry
# back to wait (see ``upstream_backoff``).
UPSTREAM_IN_FLIGHT = "upstream in flight"
UPSTREAM_BACKOFF_START = timedelta(seconds=5)
UPSTREAM_BACKOFF_CAP = timedelta(minutes=5)
# How long an entry waits on an upstream task that is stopped, or that shows no
# result for the row, before it is skipped with ``UPSTREAM_MISSING``.
UPSTREAM_MAX_WAIT = timedelta(minutes=30)


def upstream_backoff(waits):
    """The wait before the next claim of an entry that has waited ``waits``
    times on an in-flight upstream: 5 s, doubling, at most 5 min."""
    return min(UPSTREAM_BACKOFF_START * 2 ** min(waits, 16), UPSTREAM_BACKOFF_CAP)


def validate_dependency(
    task_id, project_id, upstream_id, upstream_project_id, next_task
):
    if str(project_id) != str(upstream_project_id):
        raise ValueError("Upstream task must belong to the same project.")
    seen = {str(task_id)} if task_id else set()
    while upstream_id:
        key = str(upstream_id)
        if key in seen:
            raise ValueError(
                "These tasks would wait for each other. Choose another task."
            )
        seen.add(key)
        upstream_id = next_task(key)


def result_value(result):
    """The one value a condition compares: the typed output, a choice's label."""
    value = next(
        (v for v in (result.output_bool, result.output_float) if v is not None),
        # The evaluator writes a choice both as a serialized envelope and as
        # the selected labels; the labels are what a person chose to match.
        result.output_str_list or result.output_str,
    )
    if isinstance(value, list) and len(value) == 1:
        value = value[0]
    return value


def upstream_gate(task, entry, *, waited=timedelta(0)):
    """None when the entry may run, else why it may not.

    ``UPSTREAM_IN_FLIGHT`` asks the caller to wait: the upstream task has not
    decided this row yet. Any other reason is final and is recorded.
    ``waited`` is how long the entry has waited already.
    """
    # Task-like callers predating these optional fields behave as before.
    condition = getattr(task, "run_condition", None)
    if not condition:
        return None
    if entry.target_type == "session":
        # Session results are per revision and are not matched yet: never let
        # a stale upstream result allow a paid run (the API refuses these).
        return CONDITION_NOT_MET
    from tracer.models.observation_span import EvalLogger
    from tracer.services.eval_tasks.webhook import _matches

    source_field = {"span": "observation_span_id", "trace": "trace_id"}[
        entry.target_type
    ]
    # Primary: a replica that lacks a result written moments ago would hold
    # the row back, or drop it for good.
    result = (
        EvalLogger.objects.using("default")
        .filter(
            # A late span's upstream result is not assessed: it never gates.
            pg_scored_q("observation_span__"),
            eval_task_id=str(condition["task_id"]),
            custom_eval_config_id=condition["eval_config_id"],
            target_type=entry.target_type,
            **{source_field: getattr(entry, source_field)},
        )
        .order_by("-updated_at", "-id")
        .first()
    )
    if result is None or result.status in ("pending", "running"):
        return _undecided(condition, entry, found=result is not None, waited=waited)
    if result.status != "completed" or result.error:
        return CONDITION_NOT_MET
    return None if _matches(condition, result_value(result)) else CONDITION_NOT_MET


def _undecided(condition, entry, *, found, waited):
    """Whether to wait for a row the upstream task has no finished result for.

    A row the running upstream task holds is decided sooner or later, however
    long its queue is, so it is never given up. A row it does not hold is
    waited for only until the upstream task has read past it: a continuous
    task's cursor says which arrivals it has taken in.
    """
    from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType

    upstream = (
        EvalTask.no_workspace_objects.using("default")
        .filter(id=condition["task_id"], deleted=False)
        .only("status", "run_type", "continuous_cursor")
        .first()
    )
    if upstream is None or (not found and upstream.status == EvalTaskStatus.COMPLETED):
        return UPSTREAM_MISSING
    running = upstream.status in (EvalTaskStatus.PENDING, EvalTaskStatus.RUNNING)
    if running and found:
        return UPSTREAM_IN_FLIGHT
    if running and upstream.run_type == RunType.CONTINUOUS:
        cursor = upstream.continuous_cursor
        passed = cursor is not None and cursor >= entry.created_at
        return UPSTREAM_MISSING if passed else UPSTREAM_IN_FLIGHT
    return UPSTREAM_MISSING if waited >= UPSTREAM_MAX_WAIT else UPSTREAM_IN_FLIGHT


def week_start(now):
    now = now.astimezone(UTC)
    return now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
        days=now.weekday()
    )


def recorded_spend(task_id, start, end=None):
    """Known evaluator USD for the week, or None if any charge is unknown."""
    from django.db.models import Count, Q, Sum

    from tracer.models.eval_task import EvalTaskCost

    # A replica lag must not hide a charge from the next execution. Summed in
    # the database: a busy task records one row an evaluation.
    spend = (
        EvalTaskCost.objects.using("default")
        .filter(
            task_id=str(task_id),
            incurred_at__gte=start,
            incurred_at__lt=end or start + timedelta(days=7),
        )
        .aggregate(total=Sum("cost"), unknown=Count("id", filter=Q(cost__isnull=True)))
    )
    if spend["unknown"]:
        return None
    return spend["total"] or Decimal("0")


def running_spend(task_id, start):
    """``recorded_spend``, for the gate that is asked before every evaluation.

    The ledger is append-only and a charge is committed as it is incurred, so
    the sum of the charges older than ``SPEND_SETTLES_AFTER`` is final. It is
    kept, and a call adds up only the charges since: not the whole week again
    for each of its evaluations. Every hour, and without the cache, the whole
    week is read from the ledger again.
    """
    now = datetime.now(UTC)
    key = f"eval-task-spend:{task_id}:{start:%Y-%m-%d}:{now:%Y-%m-%dT%H}"
    since, settled = start, Decimal("0")
    try:
        kept = cache.get(key)
        if kept is not None:
            since, settled = datetime.fromisoformat(kept[0]), Decimal(kept[1])
    except Exception as exc:  # noqa: BLE001 - the ledger has the whole sum
        logger.warning("eval_task_spend_unkept", error_type=type(exc).__name__)
    until = now - SPEND_SETTLES_AFTER
    if until - since >= SPEND_SETTLES_AFTER:
        part = recorded_spend(task_id, since, until)
        if part is None:
            return None
        since, settled = until, settled + part
        try:
            cache.set(key, [since.isoformat(), str(settled)], 60 * 60)
        except Exception as exc:  # noqa: BLE001 - the ledger has the whole sum
            logger.warning("eval_task_spend_unkept", error_type=type(exc).__name__)
    recent = recorded_spend(task_id, since, start + timedelta(days=7))
    return None if recent is None else settled + recent


def spend_gate(task, *, now=None, reader=None):
    limit = getattr(task, "weekly_spend_limit_usd", None)
    if limit is None:
        return None
    total = (reader or recorded_spend)(task.id, week_start(now or datetime.now(UTC)))
    if total is None:
        return SPEND_UNKNOWN_REASON
    return SPEND_REASON if total >= Decimal(str(limit)) else None


def spend_limit_reached(task, *, now=None, reader=None):
    return spend_gate(task, now=now, reader=reader) is not None
