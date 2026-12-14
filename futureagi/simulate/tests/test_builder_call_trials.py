import pytest

from simulate.models import HostedHarnessConversation, HostedHarnessReceipt
from simulate.services.hosted_harness import (
    create_selected_harness_run,
    register_attempt,
)
from simulate.services.hosted_harness_conversation import conversation_runs
from simulate.tests.test_rerun_calls_in_run import BASE_URL, finished_run  # noqa: F401


@pytest.mark.django_db
def test_builder_call_results_separate_trial_and_retry_ordinals(finished_run):  # noqa: F811
    environment = finished_run.environment
    run, _ = create_selected_harness_run(
        environment, scenario_keys=["scenario-a"], trials=3, idempotency_key="repeats"
    )
    attempt = register_attempt(run.id, endpoint_base_url=BASE_URL).attempt
    for execution in run.scenario_executions.order_by("trial_index"):
        HostedHarnessReceipt.no_workspace_objects.create(
            job=run,
            execution=execution,
            scenario=execution.source_scenario,
            attempt=attempt,
            attempt_number=attempt.attempt_number,
            digest="sha256:" + "a" * 64,
            status="passed",
            body={"scenario_attempt": 2 if execution.trial_index == 3 else 1},
        )

    calls = conversation_runs(
        HostedHarnessConversation(job=environment), run_id=str(run.id)
    )["calls"]
    assert [call["trial"] for call in calls] == [1, 2, 3]
    assert [call["scenario_attempt"] for call in calls] == [1, 1, 2]
    assert [call["attempt_number"] for call in calls] == [1, 1, 1]
