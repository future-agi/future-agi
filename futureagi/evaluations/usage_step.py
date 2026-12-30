"""The step an evaluation's usage events are keyed to, and its event id.

The billing consumer keeps one usage event per event id. An evaluation step
that a worker runs again after a restart or a retry derives the same id, so the
step is billed once.
"""

from typing import Any, TypedDict
from uuid import uuid4

import structlog

logger = structlog.get_logger(__name__)


class UsageStep(TypedDict):
    """One evaluation step, as its usage events are keyed.

    ``evaluated`` is what was evaluated (a row and its columns, a span, trace
    or session, a request), ``run`` the run that evaluated it and
    ``evaluator`` what evaluated it. Each is a value or a tuple of values.
    """

    evaluated: object | tuple[object, ...] | None
    run: object | tuple[object, ...] | None
    evaluator: object | tuple[object, ...] | None


def step_event_id(step: UsageStep | None) -> str | None:
    """The stable usage event id of ``step``, or None when it has none.

    The same step always gets the same id, so a step that a worker runs again
    emits the events it emitted before and is billed once. None when there is
    no step, when a part of it is unknown, or when the id cannot be derived;
    the caller's event then gets a fresh event id and is billed. This is
    fail-open: an ee that is absent or cannot derive step ids gives None
    quietly, and any other failure is logged with its stack and gives None, so
    the charge always goes ahead.
    """
    if step is None:
        return None
    try:
        from ee.usage.schemas.events import stable_evaluation_event_id
    except ImportError:
        return None
    try:
        return stable_evaluation_event_id(**step)
    except Exception:  # noqa: BLE001 - fail open so step-id lookup never blocks billing
        log_unreadable_step()
        return None


def error_localizer_step(step: UsageStep | None, source: str) -> UsageStep | None:
    """The step the error localization of evaluation step ``step`` is keyed
    to, for a localization task of ``source`` ("playground" or "simulate").

    The same thing in the same run, evaluated by the step's evaluator as the
    error localizer of that task source. A retry that makes the step's tasks
    again localizes them under the ids of the first attempt and is billed
    once; each task source keeps its own id, so a first run is billed for each
    of its tasks. None when ``step`` has no id or cannot be read; the
    localization then gets a fresh event id and is billed.
    """
    try:
        if step is None or step_event_id(step) is None:
            return None
        evaluator = step["evaluator"]
        parts = evaluator if isinstance(evaluator, tuple | list) else (evaluator,)
        return {**step, "evaluator": (*parts, "error_localizer", source)}
    except Exception:  # noqa: BLE001 - fail open so step-id lookup never blocks billing
        log_unreadable_step()
        return None


def log_unreadable_step() -> None:
    """Log the exception being handled: a step's identity could not be read,
    so its usage events get fresh event ids. Call it from an ``except``
    block."""
    logger.warning("evaluation_usage_step_id_failed", exc_info=True)


def activity_workflow_run() -> str | None:
    """The workflow run of the Temporal activity running this code: the same
    across the activity's retries, new for a new dispatch. None outside an
    activity or when it cannot be read."""
    try:
        from temporalio import activity
    except ImportError:
        return None
    try:
        if not activity.in_activity():
            return None
        return activity.info().workflow_run_id or None
    except Exception:  # noqa: BLE001 - fail open so step-id lookup never blocks billing
        log_unreadable_step()
        return None


def scheduled_activity() -> tuple[str, str] | None:
    """The scheduled Temporal activity running this code: its workflow run and
    its activity id.

    Both stay the same when Temporal runs the activity again. A workflow that
    schedules it once more, and a new run, have new ones. None outside an
    activity, and also in a thread that the activity started: read it before and
    hand it to the thread. None therefore never means that nothing runs this
    code again.
    """
    run = activity_workflow_run()
    if run is None:
        return None
    from temporalio import activity

    activity_id = activity.info().activity_id
    return (run, activity_id) if activity_id else None


def activity_step(
    scheduled: tuple[str, str] | None, step: str, *work: object
) -> UsageStep | None:
    """One piece of work in a scheduled activity, as the step of usage that others
    report for it, such as the children of a composite evaluation. ``step`` and
    ``work`` are those of ``activity_event_id``."""
    if scheduled is None or any(part is None for part in work):
        return None
    return {"evaluated": work, "run": scheduled, "evaluator": step}


def activity_event_id(
    scheduled: tuple[str, str] | None, step: str, *work: object
) -> str | None:
    """The usage event id of one piece of work in a scheduled activity.

    ``step`` names the place that reports the usage. ``work`` is what the work
    was done on, and has to tell apart everything that this place reports in one
    activity. The same work gets the same id when the activity runs again, so it
    is billed once. None when the activity or a part of ``work`` is unknown; the
    event then gets a fresh id, as an event without a known origin always does.
    """
    return step_event_id(activity_step(scheduled, step, *work))


def usage_event_id_kwargs(event_id: str | None) -> dict[str, Any]:
    """Return UsageEvent kwargs carrying event_id only when deterministic id is known."""
    return {"event_id": event_id} if event_id else {}


def single_run_event_id() -> str:
    """The usage event id of work that nothing runs a second time, such as a chat
    turn: a new one.

    ``emit`` keeps an event while Redis is away only when it was given an id,
    because work that runs again would report the same usage under another one
    and be billed twice. So never use it for what a task does, nor a thread that
    a task starts, nor for a call that a client sends again by itself when the
    answer does not come in time, as the SDK and the gateway do with a check.
    """
    return str(uuid4())
