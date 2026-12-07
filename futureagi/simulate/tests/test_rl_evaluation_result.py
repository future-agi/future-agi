"""RL WS-1: what an evaluation's result says, from its counts alone."""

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
        assert (body["graded"], body["passed"]) == (29, 10)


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
