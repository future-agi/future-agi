from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from simulate.models import RunTest
from simulate.services import hosted_harness as harness


@pytest.mark.parametrize("change", [None, "agent", "parallelism"])
def test_selected_run_uses_original_request_not_current_defaults(monkeypatch, change):
    env = harness.HostedHarnessJob(
        organization_id=uuid4(),
        workspace_id=uuid4(),
        state=harness.HostedHarnessJob.State.COMPLETED,
        # Cached, so the run test's deleted flag is read without a query.
        run_test=RunTest(id=uuid4(), deleted=False),
        payload={"metadata": {"authoring_object_key": "archive"}},
    )
    intent = {
        "versions": [None, None, None],
        "scenario_keys": ["case"],
        "trials": 1,
        "rerun_of": None,
        "fix_run": None,
        "seed": None,
        "parallelism": None,
        "verify": False,
        "for_agent_fix": False,
    }
    run = harness.HostedHarnessJob(
        environment_id=env.id,
        workspace_id=env.workspace_id,
        agent_version_id=uuid4(),
        request_digest=harness.canonical_digest(intent),
        payload={
            "metadata": {
                "selected_scenario_keys": ["case"],
                "trials": 1,
                "run_request": intent,
            }
        },
    )
    jobs = Mock()
    jobs.filter.return_value.first.return_value = run
    jobs.select_for_update.return_value.get.return_value = env
    monkeypatch.setattr(harness.HostedHarnessJob, "no_workspace_objects", jobs)
    monkeypatch.setattr(harness.transaction, "atomic", nullcontext)
    readiness = Mock(return_value=None)
    pins = Mock(
        return_value=SimpleNamespace(agent_version_id="promoted", agent_version=None)
    )
    monkeypatch.setattr(harness, "_readiness_plan", readiness)
    monkeypatch.setattr(harness, "resolve_run_pins", pins)

    def submit():
        return harness.create_selected_harness_run(
            env,
            scenario_keys=["case"],
            trials=1,
            idempotency_key="operation",
            picks=harness.VersionPicks(agent_version_id=run.agent_version_id)
            if change == "agent"
            else None,
            parallelism=2 if change == "parallelism" else None,
        )

    if change:
        with pytest.raises(harness.HostedHarnessError) as caught:
            submit()
        assert caught.value.status_code == 409
    else:
        assert submit() == (run, False)
    pins.assert_not_called()
    readiness.assert_not_called()
