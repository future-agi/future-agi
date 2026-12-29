"""Blind test evaluation: what an evaluation's result says, from its counts alone."""

import pytest

from simulate.models import RlEvaluation
from simulate.services.rl_evaluations import evaluation_view

pytestmark = pytest.mark.django_db


def _evaluation(workspace, **fields):
    values = {
        "organization": workspace.organization,
        "workspace": workspace,
        "mode": "policy_only",
        "state": "completed",
        "checkpoint_id": "ckpt",
        "env_name": "retail@1",
        "target_key": "release:x",
        "policy_base_url": "https://checkpoint.example.com/v1",
        "trials": 1,
        "test_tasks": 30,
        "total": 30,
        "request_digest": "d",
        "release": {
            "environment": {"name": "retail", "digest": "e"},
            "suite": {"name": "retail-suite", "digest": "s"},
        },
        "started_at": None,
    }
    values.update(fields)
    return RlEvaluation.no_workspace_objects.create(**values)


@pytest.mark.parametrize(
    "graded, passed, rated",
    [(27, 20, True), (26, 20, False), (0, 0, False), (30, 30, True)],
)
def test_the_rate_needs_ninety_percent_graded(workspace, graded, passed, rated):
    evaluation = _evaluation(
        workspace,
        graded=graded,
        passed=passed,
        failed=graded - passed,
        ungraded_by={"checkpoint_timeout": 30 - graded} if graded < 30 else {},
    )

    body = evaluation_view(evaluation)

    assert body["ungraded"] == 30 - graded
    if rated:
        assert body["pass_rate"] == round(passed / graded, 4)
        low, high = body["pass_rate_wilson_95"]
        assert low <= body["pass_rate"] <= high
        assert body["coverage_too_low"] is False
    else:
        assert body["pass_rate"] is None
        assert body["pass_rate_wilson_95"] is None
        assert body["coverage_too_low"] is True


@pytest.mark.parametrize("state", ["canceled", "failed", "running", "pending"])
def test_an_unfinished_evaluation_shows_counts_but_no_rate(workspace, state):
    evaluation = _evaluation(
        workspace,
        state=state,
        mode="hosted_agent",
        graded=29,
        passed=10,
        failed=19,
    )

    body = evaluation_view(evaluation)

    assert body["pass_rate"] is None
    assert body["state"] == state
    if state in ("canceled", "failed"):
        assert (body["graded"], body["passed"], body["failed"]) == (29, 10, 19)
    else:
        assert body["passed"] is None
        assert body["failed"] is None


def test_few_test_tasks_are_flagged(workspace):
    body = evaluation_view(
        _evaluation(workspace, test_tasks=3, total=3, graded=3, passed=1, failed=2)
    )

    assert body["limited_validation"] is True


def test_exposures_count_every_started_evaluation_of_the_target(workspace):
    from django.utils import timezone

    # A launch that failed before it started is not an exposure.
    _evaluation(workspace, checkpoint_id="failed", state="failed")
    for index in range(3):
        last = _evaluation(
            workspace, checkpoint_id=f"c{index}", started_at=timezone.now()
        )

    assert evaluation_view(last)["test_exposures"] == 3


@pytest.mark.parametrize(
    "ungraded_by, graded, counted",
    [
        ({"sandbox_failed": 30}, 0, False),
        ({"worker_lost": 10, "task_unservable": 20}, 0, False),
        ({"sandbox_failed": 29, "checkpoint_timeout": 1}, 0, True),
        ({"sandbox_failed": 20}, 10, False),
    ],
)
def test_a_platform_only_failure_gives_its_cap_place_back(
    workspace, ungraded_by, graded, counted
):
    from django.utils import timezone

    from simulate.services.rl_evaluations import _counted, exposures_of

    # hosted_agent: no trial rows, so only the codes decide.
    evaluation = _evaluation(
        workspace,
        mode="hosted_agent",
        state="failed",
        graded=graded,
        passed=graded,
        ungraded_by=ungraded_by,
        started_at=timezone.now(),
    )

    places = _counted(RlEvaluation.no_workspace_objects.all()).count()

    assert places == (1 if counted else 0)
    # The test split was still put in front of the checkpoint.
    assert exposures_of(evaluation) == 1


@pytest.mark.parametrize("graded", [0, 1])
def test_a_timeout_consumes_cap_only_when_graded(workspace, graded):
    from django.utils import timezone

    from simulate.models import RlEvaluationTrial
    from simulate.services.rl_evaluations import _counted, exposures_of

    evaluation = _evaluation(
        workspace,
        state="failed",
        stop_reason="evaluation_timeout",
        graded=graded,
        passed=graded,
        ungraded_by={"evaluation_timeout": 30 - graded},
        started_at=timezone.now(),
    )
    RlEvaluationTrial.no_workspace_objects.create(
        evaluation=evaluation,
        task="t1",
        trial_index=0,
        state="ungraded",
        ungraded_code="evaluation_timeout",
        claimed_at=timezone.now(),
    )

    places = _counted(RlEvaluation.no_workspace_objects.all()).count()

    assert places == (1 if graded > 0 else 0)
    assert exposures_of(evaluation) == 1
