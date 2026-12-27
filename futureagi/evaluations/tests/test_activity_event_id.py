"""The usage event id of work that a Temporal activity does."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from evaluations.tests.activity_usage_support import in_activity
from evaluations.usage_step import activity_event_id, scheduled_activity

pytestmark = pytest.mark.requires_ee


def _id_in(
    run="run-1", activity_id="activity-1", attempt=1, step="step", work=("row",)
):
    return in_activity(
        lambda: activity_event_id(scheduled_activity(), step, *work),
        run,
        activity_id,
        attempt,
    )


def test_the_same_work_keeps_its_id_when_the_activity_runs_again():
    assert _id_in() is not None
    assert _id_in(attempt=2) == _id_in()


@pytest.mark.parametrize(
    "other",
    [
        {"run": "run-2"},
        {"activity_id": "activity-2"},
        {"step": "another step"},
        {"work": ("another row",)},
        {"work": ("row", "column")},
    ],
)
def test_other_work_has_another_id(other):
    assert _id_in(**other) not in (None, _id_in())


def test_work_that_is_not_fully_known_has_no_id():
    assert _id_in(work=("row", None)) is None


def test_outside_an_activity_there_is_no_id():
    assert scheduled_activity() is None
    assert activity_event_id(None, "step", "row") is None


def test_a_thread_of_the_activity_gets_the_id_only_from_what_is_handed_to_it():
    """It does not see the activity. Taking it for work that runs once would
    bill a second try again."""

    def in_a_thread():
        handed = scheduled_activity()
        with ThreadPoolExecutor(max_workers=1) as pool:
            return (
                pool.submit(scheduled_activity).result(),
                pool.submit(activity_event_id, handed, "step", "row").result(),
            )

    assert in_activity(in_a_thread) == (None, _id_in())
