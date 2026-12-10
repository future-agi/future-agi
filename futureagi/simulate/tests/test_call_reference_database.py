import json
import runpy
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

import pytest
from django.db import connection, transaction

from simulate.models.run_test import RunTest
from simulate.models.scenarios import Scenarios
from simulate.models.test_execution import CallExecution
from simulate.models.test_execution import TestExecution as Execution


@pytest.mark.django_db(transaction=True)
def test_call_reference_checks_required_parents_and_stored_calls(workspace):
    scripts = Path(__file__).resolve().parents[3] / "scripts"
    module = scripts / "update_rehearsal_test_execution_reference.py"
    programs = runpy.run_path(str(module))
    args = {
        "namespace": "call-reference-test",
        "workspace_id": str(workspace.pk),
        "organization_id": str(workspace.organization_id),
        "rows": 13,
        "start": 0,
        "stop": 13,
    }

    def run(name):
        with redirect_stdout(StringIO()) as result:
            exec(programs[name], {"a": args})
        return json.loads(result.getvalue())

    rows = {"a": args}
    exec(programs["ROWS"], rows)
    scenarios = Scenarios.all_objects.bulk_create(
        [Scenarios(**row) for row in rows["roots"]()["Scenario"]]
    )
    parent_run = RunTest.all_objects.create(
        name="Reference run",
        workspace=workspace,
        organization_id=workspace.organization_id,
    )
    parents = [
        Execution(pk=rows["identity"]("test", i), run_test=parent_run) for i in range(4)
    ]
    Execution.all_objects.bulk_create(parents[:-1])
    with pytest.raises(AssertionError, match="parent executions missing"):
        run("CALL_PREPARE")
    Execution.all_objects.bulk_create(parents[-1:])
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(
                "ALTER INDEX idx_callexec_testexec_status "
                "RENAME TO call_reference_test_index"
            )
        with pytest.raises(AssertionError, match="missing call index"):
            run("CALL_PREPARE")
        transaction.set_rollback(True)
    assert run("CALL_PREPARE") == {"ready": True}
    assert not CallExecution.all_objects.filter(test_execution__in=parents).exists()

    assert run("CALL_CHUNK") == {"skipped": False}
    assert run("CALL_VERIFY") == {
        "cohorts": {"text:completed": 8, "voice:completed": 4, "text:failed": 1}
    }
    extra = CallExecution(test_execution=parents[-1], scenario=scenarios[0])
    CallExecution.all_objects.bulk_create([extra])
    with pytest.raises(AssertionError, match="call count drift"):
        run("CALL_VERIFY")
    CallExecution.all_objects.filter(pk=extra.pk).delete()
    CallExecution.all_objects.filter(pk=rows["identity"]("call", 0)).update(
        call_summary="Another summary"
    )
    with pytest.raises(AssertionError, match="incompatible existing Call"):
        run("CALL_VERIFY")
