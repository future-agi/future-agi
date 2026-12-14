import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from simulate.models import CallExecution, RunTest, Scenarios, SimulateEvalConfig
from simulate.models import TestExecution as Execution


@pytest.mark.django_db
@pytest.mark.parametrize("call_count", [0, 3])
def test_poll_execution_status_without_reading_calls_or_evals(
    auth_client, workspace, organization, call_count
):
    run = RunTest.objects.create(
        name="Status read", organization=organization, workspace=workspace
    )
    execution = Execution.objects.create(
        run_test=run, status=Execution.ExecutionStatus.EVALUATING
    )
    scenario = Scenarios.objects.create(
        name="Synthetic case",
        source="synthetic",
        organization=organization,
        workspace=workspace,
    )
    CallExecution.objects.bulk_create(
        [
            CallExecution(
                test_execution=execution,
                scenario=scenario,
                eval_outputs={"grade": "pending"},
            )
            for _ in range(call_count)
        ]
    )
    # Another execution on the same run must not replace the one being polled.
    Execution.objects.create(run_test=run, status=Execution.ExecutionStatus.COMPLETED)

    with CaptureQueriesContext(connection) as queries:
        response = auth_client.get(f"/simulate/test-executions/{execution.pk}/status/")

    assert response.status_code == 200
    assert response.json() == {"status": "evaluating"}
    sql = "\n".join(query["sql"] for query in queries)
    assert CallExecution._meta.db_table not in sql
    assert SimulateEvalConfig._meta.db_table not in sql
