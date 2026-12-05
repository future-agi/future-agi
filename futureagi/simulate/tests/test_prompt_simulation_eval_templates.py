"""A prompt simulation only takes evaluations its own workspace can use.

Each evaluation in the create request names a template, and optionally a
group. Both are checked before the run is written: an unknown one, or one
from another organization or another workspace, refuses the whole request
with a 400 and writes nothing. So does a config that sets what the run or the
evaluator set-up decides.
"""

import uuid

import pytest
from rest_framework import status

from accounts.models import Organization, Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.eval_groups import EvalGroup
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from simulate.models import RunTest, SimulateEvalConfig
from simulate.models.scenarios import Scenarios
from simulate.models.simulator_agent import SimulatorAgent

pytestmark = pytest.mark.django_db


@pytest.fixture
def prompt_template(organization, workspace):
    return PromptTemplate.objects.create(
        name=f"Eval scope prompt {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def prompt_version(prompt_template):
    return PromptVersion.objects.create(
        original_template=prompt_template,
        template_version="v1",
        prompt_config_snapshot=[{"role": "user", "content": "{{user_input}}"}],
        is_default=True,
    )


@pytest.fixture
def scenario(organization):
    simulator_agent = SimulatorAgent.objects.create(
        name="Eval scope simulator", organization=organization
    )
    return Scenarios.objects.create(
        name="Eval scope scenario",
        description="Synthetic scenario",
        scenario_type="graph",
        organization=organization,
        simulator_agent=simulator_agent,
    )


@pytest.fixture
def other_organization():
    return Organization.objects.create(name="Other Organization")


def _eval_template(
    organization, workspace, owner=OwnerChoices.USER.value, parameters=None
):
    config = {
        "eval_type_id": "CustomPromptEvaluator",
        "rule_prompt": "Judge {{output}}",
        "output": "Pass/Fail",
        "required_keys": ["output"],
    }
    if parameters is not None:
        config["config"] = parameters
    template = EvalTemplate.no_workspace_objects.create(
        name=f"eval-scope-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=owner,
        config=config,
    )
    # Saving under the user fixture's context fills in its organization and
    # workspace; another organization's template has no workspace, and a
    # built-in one has neither.
    cleared = {}
    if organization is None:
        cleared["organization"] = None
    if workspace is None:
        cleared["workspace"] = None
    if cleared:
        EvalTemplate.no_workspace_objects.filter(pk=template.pk).update(**cleared)
        template.refresh_from_db()
    assert template.organization_id == (organization.id if organization else None)
    assert template.workspace_id == (workspace.id if workspace else None)
    return template


def _create(auth_client, prompt_template, prompt_version, scenario, evaluations):
    return auth_client.post(
        f"/simulate/prompt-templates/{prompt_template.id}/simulations/",
        {
            "name": "Eval scope simulation",
            "prompt_version_id": str(prompt_version.id),
            "scenario_ids": [str(scenario.id)],
            "evaluations_config": evaluations,
        },
        format="json",
    )


def _run_count(organization):
    return RunTest.objects.filter(organization=organization).count()


def test_the_workspaces_own_template_is_bound(
    auth_client, organization, workspace, prompt_template, prompt_version, scenario
):
    template = _eval_template(organization, workspace)

    response = _create(
        auth_client,
        prompt_template,
        prompt_version,
        scenario,
        [{"template_id": str(template.id), "name": "Own"}],
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    bound = SimulateEvalConfig.objects.filter(run_test__organization=organization)
    assert list(bound.values_list("eval_template_id", flat=True)) == [template.id]


def test_a_built_in_template_is_bound(
    auth_client, organization, prompt_template, prompt_version, scenario
):
    template = _eval_template(None, None, owner=OwnerChoices.SYSTEM.value)

    response = _create(
        auth_client,
        prompt_template,
        prompt_version,
        scenario,
        [{"template_id": str(template.id), "name": "Built in"}],
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content


def test_another_organizations_template_refuses_the_request(
    auth_client,
    organization,
    other_organization,
    prompt_template,
    prompt_version,
    scenario,
):
    foreign = _eval_template(other_organization, None)
    before = _run_count(organization)

    response = _create(
        auth_client,
        prompt_template,
        prompt_version,
        scenario,
        [{"template_id": str(foreign.id), "name": "Foreign"}],
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert _run_count(organization) == before
    assert not SimulateEvalConfig.objects.filter(eval_template=foreign).exists()


def test_an_unknown_template_refuses_the_request(
    auth_client, organization, prompt_template, prompt_version, scenario
):
    before = _run_count(organization)

    response = _create(
        auth_client,
        prompt_template,
        prompt_version,
        scenario,
        [{"template_id": str(uuid.uuid4()), "name": "Missing"}],
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert _run_count(organization) == before


def test_another_organizations_group_refuses_the_request(
    auth_client,
    organization,
    workspace,
    other_organization,
    prompt_template,
    prompt_version,
    scenario,
):
    template = _eval_template(organization, workspace)
    foreign_group = EvalGroup.no_workspace_objects.create(
        name="Foreign group", organization=other_organization, workspace=None
    )
    before = _run_count(organization)

    response = _create(
        auth_client,
        prompt_template,
        prompt_version,
        scenario,
        [
            {
                "template_id": str(template.id),
                "name": "Own with foreign group",
                "eval_group": str(foreign_group.id),
            }
        ],
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert _run_count(organization) == before


# --- the evaluation's config -------------------------------------------------


@pytest.mark.parametrize(
    "config",
    [
        pytest.param(
            {"organization_id": str(uuid.uuid4())}, id="organization at the top"
        ),
        pytest.param({"workspace_id": str(uuid.uuid4())}, id="workspace at the top"),
        pytest.param(
            {"config": {"organization_id": str(uuid.uuid4())}},
            id="organization in the nested config",
        ),
        pytest.param(
            {"config": {"user_id": str(uuid.uuid4())}}, id="user in the nested config"
        ),
        pytest.param(
            {"config": {"tools": {"connectors": [str(uuid.uuid4())]}}},
            id="evaluator setting in the nested config",
        ),
        pytest.param(
            {"config": {"knowledge_bases": [str(uuid.uuid4())]}},
            id="knowledge bases in the nested config",
        ),
    ],
)
def test_a_config_setting_what_the_run_decides_refuses_the_request(
    auth_client,
    organization,
    workspace,
    prompt_template,
    prompt_version,
    scenario,
    config,
):
    template = _eval_template(organization, workspace)
    before = _run_count(organization)

    response = _create(
        auth_client,
        prompt_template,
        prompt_version,
        scenario,
        [{"template_id": str(template.id), "name": "Scoped", "config": config}],
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert _run_count(organization) == before
    assert not SimulateEvalConfig.objects.filter(eval_template=template).exists()


def test_a_config_with_the_templates_own_parameters_is_bound(
    auth_client, organization, workspace, prompt_template, prompt_version, scenario
):
    template = _eval_template(
        organization, workspace, parameters={"choices": ["Yes", "No"]}
    )
    config = {
        "config": {"choices": ["Yes", "No"]},
        "run_config": {"model": "gpt-4o"},
    }

    response = _create(
        auth_client,
        prompt_template,
        prompt_version,
        scenario,
        [{"template_id": str(template.id), "name": "Own parameters", "config": config}],
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    bound = SimulateEvalConfig.objects.get(eval_template=template)
    assert bound.config == config


# --- workspaces --------------------------------------------------------------


def _second_workspace(organization, user):
    second = Workspace.objects.create(
        name=f"Second workspace {uuid.uuid4().hex[:6]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    assert not second.is_default
    return second


def test_a_template_of_another_workspace_of_the_organization_refuses_the_request(
    auth_client,
    organization,
    workspace,
    user,
    prompt_template,
    prompt_version,
    scenario,
):
    assert workspace.is_default
    assert prompt_template.workspace_id == workspace.id
    second = _second_workspace(organization, user)
    elsewhere = _eval_template(organization, second)
    assert elsewhere.workspace_id == second.id
    before = _run_count(organization)

    response = _create(
        auth_client,
        prompt_template,
        prompt_version,
        scenario,
        [{"template_id": str(elsewhere.id), "name": "Elsewhere"}],
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert _run_count(organization) == before
    assert not SimulateEvalConfig.objects.filter(eval_template=elsewhere).exists()


def test_a_prompt_and_template_sharing_a_non_default_workspace_are_bound(
    auth_client, organization, user
):
    second = _second_workspace(organization, user)
    prompt_template = PromptTemplate.objects.create(
        name=f"Second workspace prompt {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=second,
    )
    prompt_version = PromptVersion.objects.create(
        original_template=prompt_template,
        template_version="v1",
        prompt_config_snapshot=[{"role": "user", "content": "{{user_input}}"}],
        is_default=True,
    )
    simulator_agent = SimulatorAgent.objects.create(
        name="Second workspace simulator", organization=organization, workspace=second
    )
    scenario = Scenarios.objects.create(
        name="Second workspace scenario",
        description="Synthetic scenario",
        scenario_type="graph",
        organization=organization,
        workspace=second,
        simulator_agent=simulator_agent,
    )
    template = _eval_template(organization, second)
    # The rows above were saved explicitly in the second workspace; the user
    # fixture's default-workspace context fills only rows that name none.
    assert prompt_template.workspace_id == second.id
    assert scenario.workspace_id == second.id
    assert template.workspace_id == second.id
    auth_client.set_workspace(second)

    response = _create(
        auth_client,
        prompt_template,
        prompt_version,
        scenario,
        [{"template_id": str(template.id), "name": "Shared workspace"}],
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    bound = SimulateEvalConfig.objects.filter(run_test__organization=organization)
    assert list(bound.values_list("eval_template_id", flat=True)) == [template.id]
