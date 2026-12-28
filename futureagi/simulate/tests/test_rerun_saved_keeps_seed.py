from unittest.mock import patch

import pytest
from django.test import override_settings

from simulate.models import HostedHarnessJob
from simulate.services.harness_provider import HostedHarnessProvider
from simulate.services.hosted_harness import (
    create_hosted_job,
    create_selected_harness_run,
    provision_scenarios,
    register_attempt,
)
from simulate.tests.test_harness_provider import _v1_payload


@pytest.mark.django_db
@override_settings(
    HARNESS_PROVIDER="daytona",
    HARNESS_PUBLIC_BASE_URL="https://harness.example.test",
)
def test_rerun_of_saved_run_keeps_the_runs_seed(user, workspace):
    environment, _ = create_hosted_job(
        user.organization,
        _v1_payload(scenario_count=1),
        idempotency_key="rerun-seed",
        workspace=workspace,
    )
    attempt = register_attempt(
        environment.id, endpoint_base_url="https://harness.example.test"
    ).attempt
    provision_scenarios(
        attempt,
        {
            "operation": "provision",
            "name": "Saved hosted environment",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "saved-scenario",
                    "name": "Saved",
                    "role": "customer",
                    "situation": "Saved situation",
                    "outcome": "Saved outcome",
                    "persona": {"name": "Saved"},
                }
            ],
        },
    )
    environment.refresh_from_db()
    payload = dict(environment.payload)
    payload.setdefault("metadata", {})["authoring_object_key"] = (
        "harness/jobs/saved/authoring.tar.gz"
    )
    environment.payload = payload
    environment.state = environment.State.COMPLETED
    environment.current_stage = "completed"
    environment.save(update_fields=["payload", "state", "current_stage", "updated_at"])
    # The environment's own seed is random, so it cannot be 123 by chance.
    assert environment.seed != 123

    run, _ = create_selected_harness_run(
        environment,
        scenario_keys=["saved-scenario"],
        trials=1,
        idempotency_key="rerun-seed-run",
        seed=123,
    )
    assert run.seed == 123
    run.state = HostedHarnessJob.State.COMPLETED
    run.save(update_fields=["state", "updated_at"])

    with patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"):
        result = HostedHarnessProvider().rerun_saved(
            str(run.id),
            organization=user.organization,
            workspace=workspace,
            environment_values={},
        )

    child = HostedHarnessJob.no_workspace_objects.get(id=result["job"]["job_id"])
    assert child.id != run.id
    assert child.seed == 123
    assert child.payload["seed"] == 123
