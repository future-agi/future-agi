"""Reruns, resumes and Add scenarios refuse an organization that cannot spend on calls.

The Run endpoint already answers 402 ``usage_limit`` before any row or sandbox exists;
these paths must do the same instead of starting a sandbox the guest then refuses.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.models import CallExecution, HostedHarnessJob, TestExecution
from simulate.services.harness_provider import HostedHarnessProvider
from simulate.services.hosted_harness import HostedHarnessError, resume_run
from simulate.tests import test_rerun_calls_in_run as base

finished_run = base.finished_run
calls = base.calls
workflow = base.workflow


def _decision(organization_id, action):
    from ee.usage.schemas.events import CheckResult

    if action == "harness_authoring":
        return {"allowed": True}
    return CheckResult(
        allowed=False,
        error_code="BUDGET_PAUSED",
        dimension="ai_credits",
        reason="AI credits are paused by your budget",
        current_usage=12,
        limit=12,
    ).model_dump(mode="json")


@pytest.fixture
def out_of_credits():
    with (
        patch("simulate.services.harness_usage.is_oss", return_value=False),
        patch(
            "simulate.services.harness_usage.check_harness_action",
            side_effect=_decision,
        ) as check,
    ):
        yield check


@pytest.mark.django_db
def test_rerun_of_chosen_calls_is_refused_and_changes_nothing(
    auth_client, finished_run, calls, workflow, out_of_credits
):
    _, start = workflow
    chosen, _ = calls

    response = base._rerun(auth_client, finished_run, chosen)

    assert response.status_code == 402, response.content
    assert response.json()["error"] == "usage_limit"
    start.assert_not_called()
    assert base._status(CallExecution, chosen) == CallExecution.CallStatus.COMPLETED
    finished_run.refresh_from_db()
    assert finished_run.state == HostedHarnessJob.State.COMPLETED


@pytest.mark.django_db
def test_saved_rerun_is_refused_before_a_run_is_created(
    finished_run, workflow, out_of_credits
):
    _, start = workflow
    jobs = HostedHarnessJob.no_workspace_objects.count()
    executions = TestExecution.no_workspace_objects.count()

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
    assert HostedHarnessJob.no_workspace_objects.count() == jobs
    assert TestExecution.no_workspace_objects.count() == executions


@pytest.mark.django_db
def test_resume_is_refused_before_the_run_is_requeued(
    finished_run, workflow, out_of_credits
):
    _, start = workflow
    execution = TestExecution.no_workspace_objects.get(
        id=finished_run.test_execution_id
    )

    with (
        patch(
            "simulate.selectors.run_resume.resumable_job", return_value=finished_run
        ),
        pytest.raises(HostedHarnessError) as refused,
    ):
        resume_run(execution, user=None)

    assert refused.value.code == "usage_limit"
    assert refused.value.status_code == 402
    start.assert_not_called()
    finished_run.refresh_from_db()
    assert finished_run.state == HostedHarnessJob.State.COMPLETED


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
