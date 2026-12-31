"""An organization from before Pricing V2 starts runs on its own runner whatever its
allowance; the start of a newer organization is held to it."""

from types import SimpleNamespace

import pytest

from model_hub.models.choices import StatusType
from simulate.models import AgentDefinition, RunTest, Scenarios
from simulate.models.test_execution import TestExecution as SimTestExecution

pytestmark = [
    pytest.mark.integration,
    pytest.mark.api,
    pytest.mark.requires_ee,
    pytest.mark.django_db,
]


@pytest.fixture
def run_test(db, organization, workspace):
    agent = AgentDefinition.objects.create(
        agent_name="Own runner agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="Agent under test",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    scenario = Scenarios.objects.create(
        name="Own runner scenario",
        description="Scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.DATASET,
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
        status=StatusType.COMPLETED.value,
    )
    run_test = RunTest.objects.create(
        name="Own runner run test",
        description="Run",
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
    )
    run_test.scenarios.add(scenario)
    return run_test


@pytest.fixture
def at_the_limit(monkeypatch):
    from ee.usage.schemas.events import CheckResult
    from ee.usage.services import metering

    monkeypatch.setattr("simulate.services.harness_usage.is_oss", lambda: False)
    monkeypatch.setattr(
        metering,
        "check_usage",
        lambda *args, **kwargs: CheckResult(
            allowed=False,
            error_code="FREE_TIER_LIMIT",
            dimension="text_sim_tokens",
            reason="Free plan limit reached",
        ),
    )


@pytest.mark.parametrize(
    ("existing", "expected_status", "expected_runs"),
    [
        pytest.param(True, 200, 1, id="from-before-pricing-v2"),
        pytest.param(False, 402, 0, id="newer"),
    ],
)
def test_only_a_newer_organization_is_refused_at_its_limit(
    auth_client,
    organization,
    run_test,
    at_the_limit,
    monkeypatch,
    existing,
    expected_status,
    expected_runs,
):
    from simulate import ee_boundary

    asked = []

    def predates(organization_id):
        asked.append(organization_id)
        return existing

    monkeypatch.setattr(
        ee_boundary,
        "_ee",
        lambda module: SimpleNamespace(org_predates_pricing_v2=predates),
    )

    response = auth_client.post(
        f"/simulate/api/alk-simulate/run-tests/{run_test.id}/test-executions/",
        {},
        format="json",
    )

    assert response.status_code == expected_status, response.content
    assert asked == [str(organization.id)]
    assert SimTestExecution.objects.filter(run_test=run_test).count() == expected_runs
