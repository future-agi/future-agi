"""Reruns, resumes and Add scenarios refuse an organization that cannot spend on calls.

The Run endpoint already answers 402 before any row or sandbox exists; these paths must
do the same instead of starting a sandbox the guest then refuses. A rerun refused only
once the calls already in flight are counted answers 402 ``usage_limit`` too, not the 400
of a failed dispatch.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.models import CallExecution, HostedHarnessJob, TestExecution
from simulate.services.harness_provider import HostedHarnessProvider
from simulate.services.hosted_harness import HostedHarnessError, resume_run
from simulate.tests import test_rerun_calls_in_run as base
from simulate.tests import test_run_resume as resume

finished_run = base.finished_run
calls = base.calls
workflow = base.workflow
interrupted_run = resume.interrupted_run


def _refusal():
    from ee.usage.schemas.events import CheckResult

    return CheckResult(
        allowed=False,
        error_code="BUDGET_PAUSED",
        dimension="ai_credits",
        reason="AI credits are paused by your budget",
        current_usage=12,
        limit=12,
    ).model_dump(mode="json")


def _nothing_left(organization_id, action, *, amount=0):
    if action == "harness_authoring":
        return {"allowed": True}
    return _refusal()


def _no_room_beside_calls_in_flight(organization_id, action, *, amount=0):
    return _refusal() if amount else {"allowed": True}


@pytest.fixture
def out_of_credits():
    with (
        patch("simulate.services.harness_usage.is_oss", return_value=False),
        patch(
            "simulate.services.harness_usage.check_harness_action",
            side_effect=_nothing_left,
        ) as check,
    ):
        yield check


@pytest.fixture
def room_taken_by_calls_in_flight():
    with (
        patch("simulate.services.harness_usage.is_oss", return_value=False),
        patch(
            "simulate.services.harness_usage._active_in_flight_runs_for_action",
            return_value=1,
        ),
        patch(
            "simulate.services.harness_usage.check_harness_action",
            side_effect=_no_room_beside_calls_in_flight,
        ) as check,
    ):
        yield check


def _rows():
    return (
        HostedHarnessJob.no_workspace_objects.count(),
        TestExecution.no_workspace_objects.count(),
    )


@pytest.mark.django_db
def test_rerun_of_chosen_calls_is_refused_and_changes_nothing(
    auth_client, finished_run, calls, workflow, out_of_credits
):
    _, start = workflow
    chosen, _ = calls

    response = base._rerun(auth_client, finished_run, chosen)

    assert response.status_code == 402, response.content
    start.assert_not_called()
    assert base._status(CallExecution, chosen) == CallExecution.CallStatus.COMPLETED
    finished_run.refresh_from_db()
    assert finished_run.state == HostedHarnessJob.State.COMPLETED


@pytest.mark.django_db
def test_saved_rerun_is_refused_before_a_run_is_created(
    finished_run, workflow, out_of_credits
):
    _, start = workflow
    before = _rows()

    with pytest.raises(HostedHarnessError) as refused:
        HostedHarnessProvider().rerun_saved(
            str(finished_run.id),
            organization=finished_run.organization,
            workspace=finished_run.workspace,
            environment_values={},
        )

    assert refused.value.code == "usage_limit"
    assert refused.value.status_code == 402
    start.assert_not_called()
    assert _rows() == before


@pytest.mark.django_db
def test_resume_is_refused_before_the_run_is_requeued(
    interrupted_run, workflow, out_of_credits
):
    _, start = workflow
    execution = TestExecution.no_workspace_objects.get(
        id=interrupted_run.test_execution_id
    )

    with pytest.raises(HostedHarnessError) as refused:
        resume_run(execution, user=None)

    assert refused.value.code == "usage_limit"
    assert refused.value.status_code == 402
    start.assert_not_called()
    interrupted_run.refresh_from_db()
    assert interrupted_run.state == HostedHarnessJob.State.FAILED


@pytest.mark.django_db
def test_add_scenarios_is_refused_before_the_request_is_saved(
    user, finished_run, workflow, out_of_credits
):
    _, start = workflow
    environment = finished_run.environment
    before = environment.payload
    request = SimpleNamespace(
        organization=environment.organization,
        workspace=environment.workspace,
        user=user,
        validated_data={"count": 1},
        headers={},
    )

    response = HostedHarnessProvider().extend(request, str(environment.id))

    assert response.status_code == 402, response.data
    start.assert_not_called()
    environment.refresh_from_db()
    assert environment.payload == before


def _run_again(auth_client, run):
    execution = TestExecution.no_workspace_objects.get(id=run.test_execution_id)
    return auth_client.post(
        f"/simulate/run-tests/{run.run_test_id}/execute/",
        {"scenario_ids": [str(value) for value in execution.scenario_ids]},
        format="json",
    )


def _rerun_whole_run(auth_client, run):
    return auth_client.post(
        f"/simulate/test-executions/{run.test_execution_id}/rerun-calls/",
        {"rerun_type": "call_and_eval", "select_all": True},
        format="json",
    )


def _rerun_from_the_runs_list(auth_client, run):
    return auth_client.post(
        f"/simulate/run-tests/{run.run_test_id}/rerun-test-executions/",
        {"rerun_type": "call_and_eval", "select_all": True},
        format="json",
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "send",
    [_run_again, _rerun_whole_run, _rerun_from_the_runs_list],
    ids=["run-again", "whole-run", "runs-list"],
)
def test_saved_rerun_with_no_room_beside_calls_in_flight_answers_402(
    auth_client, finished_run, workflow, room_taken_by_calls_in_flight, send
):
    _, start = workflow
    before = _rows()

    with (
        patch("simulate.views.run_test._voice_sim_gate_response", return_value=None),
        patch(
            "simulate.views.run_test.check_scenarios_incomplete",
            return_value=None,
        ),
    ):
        response = send(auth_client, finished_run)

    assert response.status_code == 402, response.content
    body = response.json()
    assert body["error"] == "usage_limit"
    assert body["message"] == "AI credits are paused by your budget"
    start.assert_not_called()
    assert _rows() == before
