"""A builder's summary describes the authored case, not its shared binding."""

import uuid

import pytest
from django.utils import timezone

from simulate.models import HostedHarnessJob, HostedHarnessScenario, Scenarios
from simulate.serializers.harness_job import HarnessScenarioSerializer
from simulate.services.harness_provider import _scenario_row, serialize_job


@pytest.mark.parametrize("bound", [True, False])
def test_registration_projection_keeps_case_fields_and_nullable_binding(bound):
    scenario = Scenarios(name="Shared binding") if bound else None
    reg = HostedHarnessScenario(
        scenario=scenario,
        scenario_key="a",
        name="Check balance",
        instruction="Ask about balance",
        use_case="Accounts",
    )
    row = _scenario_row(reg)
    assert (row["scenario_id"], row["name"], row["instruction"], row["use_case"]) == (
        str(scenario.id) if scenario else None,
        "Check balance",
        "Ask about balance",
        "Accounts",
    )


@pytest.mark.django_db
def test_builder_summary_uses_authored_cases_before_and_after_binding(user, workspace):
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key="case-summary",
        request_digest="synthetic",
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now(),
        scenario_count=3,
        state=HostedHarnessJob.State.COMPLETED,
        payload={"source": {}, "metadata": {}},
    )
    shared = Scenarios.no_workspace_objects.create(
        organization=user.organization, workspace=workspace, name="Shared binding"
    )
    for key, name, scenario in [
        ("a", "Check balance", shared),
        ("b", "Request refund", shared),
        ("c", "", None),
    ]:
        HostedHarnessScenario.no_workspace_objects.create(
            job=job,
            scenario_key=key,
            name=name,
            instruction=f"Instruction {key}",
            use_case=f"Use case {key}",
            scenario=scenario,
        )

    rows = serialize_job(job)["scenarios"]
    assert [
        (
            r["scenario_key"],
            r["name"],
            r["instruction"],
            r["use_case"],
            r["scenario_id"],
        )
        for r in rows
    ] == [
        ("a", "Check balance", "Instruction a", "Use case a", str(shared.id)),
        ("b", "Request refund", "Instruction b", "Use case b", str(shared.id)),
        ("c", "c", "Instruction c", "Use case c", None),
    ]
    assert HarnessScenarioSerializer(data=rows, many=True).is_valid(
        raise_exception=True
    )
