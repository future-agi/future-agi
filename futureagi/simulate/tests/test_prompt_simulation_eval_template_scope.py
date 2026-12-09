"""A prompt simulation binds only evaluation templates the caller can use.

Creating a prompt simulation reads each evaluation's template from the
built-in templates or from the caller's organization as seen from the current
workspace. Any other template id answers 404 with a fixed message, and no
simulation is created.
"""

import uuid

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from simulate.models import RunTest, Scenarios, SimulateEvalConfig

pytestmark = pytest.mark.django_db

NOT_FOUND_MESSAGE = "Evaluation template not found."


@pytest.fixture
def prompt_template(organization, workspace):
    return PromptTemplate.objects.create(
        name="Scope Prompt",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def prompt_version(prompt_template):
    return PromptVersion.objects.create(
        original_template=prompt_template,
        template_version="v1",
        is_default=True,
        commit_message="Initial version",
    )


@pytest.fixture
def scenario(organization, workspace):
    return Scenarios.objects.create(
        name="Scope Scenario",
        source="Scope source",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def sibling_workspace(organization, user):
    return Workspace.no_workspace_objects.create(
        name="Sibling workspace",
        organization=organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )


@pytest.fixture
def other_org_workspace(user):
    other_organization = Organization.objects.create(name="Other organization")
    return Workspace.no_workspace_objects.create(
        name="Other organization workspace",
        organization=other_organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )


def eval_template(name, *, organization, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name=f"{name}-{uuid.uuid4().hex[:8]}",
        description="Prompt simulation scope fixture",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        eval_type="code",
        config={
            "required_keys": ["text"],
            "eval_type_id": "Contains",
            "output": "Pass/Fail",
        },
        eval_tags=["FUNCTION"],
    )


def create_simulation(client, prompt_template, prompt_version, scenario, template):
    return client.post(
        f"/simulate/prompt-templates/{prompt_template.id}/simulations/",
        {
            "name": f"scope-run-{uuid.uuid4().hex[:8]}",
            "prompt_version_id": str(prompt_version.id),
            "scenario_ids": [str(scenario.id)],
            "evaluations_config": [{"template_id": str(template.id)}],
        },
        format="json",
    )


def assert_not_found(response, template):
    assert response.status_code == status.HTTP_404_NOT_FOUND
    body = str(response.data)
    assert NOT_FOUND_MESSAGE in body
    assert str(template.id) not in body
    assert template.name not in body
    assert not SimulateEvalConfig.objects.filter(eval_template=template).exists()


def test_create_answers_404_for_eval_template_of_another_organization(
    auth_client, prompt_template, prompt_version, scenario, other_org_workspace
):
    template = eval_template(
        "other-org",
        organization=other_org_workspace.organization,
        workspace=other_org_workspace,
    )
    runs_before = RunTest.objects.count()

    response = create_simulation(
        auth_client, prompt_template, prompt_version, scenario, template
    )

    assert_not_found(response, template)
    assert RunTest.objects.count() == runs_before


def test_create_answers_404_for_eval_template_of_sibling_workspace(
    auth_client,
    organization,
    prompt_template,
    prompt_version,
    scenario,
    sibling_workspace,
):
    template = eval_template(
        "sibling", organization=organization, workspace=sibling_workspace
    )
    runs_before = RunTest.objects.count()

    response = create_simulation(
        auth_client, prompt_template, prompt_version, scenario, template
    )

    assert_not_found(response, template)
    assert RunTest.objects.count() == runs_before


def test_create_binds_eval_template_from_own_workspace(
    auth_client, organization, workspace, prompt_template, prompt_version, scenario
):
    template = eval_template("own", organization=organization, workspace=workspace)

    response = create_simulation(
        auth_client, prompt_template, prompt_version, scenario, template
    )

    assert response.status_code == status.HTTP_201_CREATED
    assert SimulateEvalConfig.objects.filter(eval_template=template).exists()


def test_prompt_template_without_workspace_uses_the_callers_workspace(
    auth_client,
    organization,
    workspace,
    prompt_template,
    prompt_version,
    scenario,
    sibling_workspace,
):
    """A prompt template saved without a workspace binds templates from the
    caller's current workspace, not from every workspace of the organization."""
    PromptTemplate.no_workspace_objects.filter(id=prompt_template.id).update(
        workspace=None
    )
    sibling = eval_template(
        "legacy-sibling", organization=organization, workspace=sibling_workspace
    )
    own = eval_template("legacy-own", organization=organization, workspace=workspace)

    refused = create_simulation(
        auth_client, prompt_template, prompt_version, scenario, sibling
    )
    accepted = create_simulation(
        auth_client, prompt_template, prompt_version, scenario, own
    )

    assert_not_found(refused, sibling)
    assert accepted.status_code == status.HTTP_201_CREATED
    assert SimulateEvalConfig.objects.filter(eval_template=own).exists()
