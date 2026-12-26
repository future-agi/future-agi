"""Runs a task's work the way Temporal does, for the tests of its usage event ids.

Assertions stay in the test modules, which pytest rewrites.
"""

from collections.abc import Callable
from dataclasses import replace
from typing import Any, NamedTuple

from temporalio.testing import ActivityEnvironment


class Ids(NamedTuple):
    """The ids a task gave its usage events, by how it ran. None stands for an
    event without an id of its own: it gets a new one each time, so it is lost
    when Redis does not take it."""

    first_try: set[str | None]
    second_try: set[str | None]
    scheduled_once_more: set[str | None]
    new_run: set[str | None]
    outside: set[str | None]


def in_activity(
    work: Callable[[], Any],
    run: str = "run-1",
    activity_id: str = "activity-1",
    attempt: int = 1,
) -> Any:
    environment = ActivityEnvironment()
    environment.info = replace(
        environment.info,
        workflow_run_id=run,
        activity_id=activity_id,
        attempt=attempt,
    )
    return environment.run(work)


def given_ids(events: list[Any]) -> set[str | None]:
    """The ids that whoever made ``events`` gave them; None for the default."""

    def given(event: Any) -> str | None:
        if isinstance(event, dict):
            return event.get("event_id")
        return event.event_id if "event_id" in event.model_fields_set else None

    return {given(event) for event in events}


def ids_by_run(work: Callable[[], Any], events: list[Any]) -> Ids:
    """Does ``work`` once in each way. ``events`` is what its usage events are
    added to."""

    def ids(run_it: Callable[[], Any]) -> set[str | None]:
        events.clear()
        run_it()
        return given_ids(events)

    return Ids(
        first_try=ids(lambda: in_activity(work)),
        second_try=ids(lambda: in_activity(work, attempt=2)),
        scheduled_once_more=ids(lambda: in_activity(work, activity_id="activity-2")),
        new_run=ids(lambda: in_activity(work, run="run-2")),
        outside=ids(work),
    )
