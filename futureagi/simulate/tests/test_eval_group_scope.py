"""A simulation's evaluation configs bind only eval groups the caller can use.

Creating a prompt simulation or a run test stores each evaluation's
``eval_group``. The group is read from the request's organization and current
workspace, or from the sample groups every organization shares, the scope the
eval group apply view uses. Any other group id, an unknown one included,
answers 404 with a fixed message, and nothing is created.
"""

import uuid

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.eval_groups import EvalGroup
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from simulate.models import AgentDefinition, RunTest, Scenarios, SimulateEvalConfig
from simulate.serializers.harness_environment import (
    HarnessEnvironmentEvalEditSerializer,
)
from simulate.serializers.requests.run_test_evals import (
    EvalConfigUpdateRequestSerializer,
)

pytestmark = pytest.mark.django_db

NOT_FOUND_MESSAGE = "Evaluation group not found."


@pytest.fixture
def prompt_template(organization, workspace):
    return PromptTemplate.objects.create(
        name="Group Scope Prompt",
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
        name="Group Scope Scenario",
        source="Group scope source",
        organization=organization,
        workspace=workspace,
    )


@pytest.fixture
def agent_definition(organization, workspace):
    return AgentDefinition.objects.create(
        agent_name="Group Scope Agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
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


@pytest.fixture
def post_prompt_simulation(auth_client, prompt_template, prompt_version, scenario):
    def post(evaluations_config):
        return auth_client.post(
            f"/simulate/prompt-templates/{prompt_template.id}/simulations/",
            {
                "name": f"group-scope-run-{uuid.uuid4().hex[:8]}",
                "prompt_version_id": str(prompt_version.id),
                "scenario_ids": [str(scenario.id)],
                "evaluations_config": evaluations_config,
            },
            format="json",
        )

    return post


@pytest.fixture
def post_run_test(auth_client, agent_definition, scenario):
    def post(evaluations_config):
        return auth_client.post(
            "/simulate/run-tests/create/",
            {
                "name": f"group-scope-test-{uuid.uuid4().hex[:8]}",
                "agent_definition_id": str(agent_definition.id),
                "scenario_ids": [str(scenario.id)],
                "evaluations_config": evaluations_config,
            },
            format="json",
        )

    return post


@pytest.fixture(params=["prompt_simulation", "run_test"])
def post_create(request):
    """Each create path that stores ``evaluations_config[].eval_group``."""
    return request.getfixturevalue(f"post_{request.param}")


def eval_template(name, *, organization, workspace):
    return EvalTemplate.no_workspace_objects.create(
        name=f"{name}-{uuid.uuid4().hex[:8]}",
        description="Eval group scope fixture",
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


def eval_group(name, *, organization, workspace, is_sample=False):
    return EvalGroup.no_workspace_objects.create(
        name=f"{name}-{uuid.uuid4().hex[:8]}",
        description="Eval group scope fixture",
        organization=organization,
        workspace=workspace,
        is_sample=is_sample,
    )


def sample_eval_group(name):
    group = eval_group(name, organization=None, workspace=None, is_sample=True)
    # A sample group belongs to no organization and no workspace.
    EvalGroup.no_workspace_objects.filter(id=group.id).update(
        organization=None, workspace=None
    )
    group.refresh_from_db()
    assert group.organization_id is None
    assert group.workspace_id is None
    return group


def eval_config(template, group=None, name=None):
    item = {"template_id": str(template.id)}
    if group is not None:
        item["eval_group"] = str(group.id)
    if name is not None:
        item["name"] = name
    return item


def assert_not_found(response, group, runs_before):
    assert response.status_code == status.HTTP_404_NOT_FOUND
    body = str(response.data)
    assert NOT_FOUND_MESSAGE in body
    assert str(group.id) not in body
    assert group.name not in body
    assert not SimulateEvalConfig.objects.filter(eval_group_id=group.id).exists()
    assert RunTest.no_workspace_objects.count() == runs_before


def test_create_answers_404_for_unknown_eval_group(
    post_create,
    organization,
    workspace,
):
    template = eval_template("own", organization=organization, workspace=workspace)
    unknown_id = str(uuid.uuid4())
    runs_before = RunTest.no_workspace_objects.count()

    response = post_create(
        [{"template_id": str(template.id), "eval_group": unknown_id}]
    )

    assert response.status_code == status.HTTP_404_NOT_FOUND
    body = str(response.data)
    assert NOT_FOUND_MESSAGE in body
    assert unknown_id not in body
    assert not SimulateEvalConfig.objects.filter(eval_template=template).exists()
    assert RunTest.no_workspace_objects.count() == runs_before


def test_create_answers_404_for_eval_group_of_another_organization(
    post_create,
    organization,
    workspace,
    other_org_workspace,
):
    template = eval_template("own", organization=organization, workspace=workspace)
    group = eval_group(
        "other-org",
        organization=other_org_workspace.organization,
        workspace=other_org_workspace,
    )
    runs_before = RunTest.no_workspace_objects.count()

    response = post_create([eval_config(template, group)])

    assert_not_found(response, group, runs_before)
    assert not SimulateEvalConfig.objects.filter(eval_template=template).exists()


def test_create_answers_404_for_eval_group_of_sibling_workspace(
    post_create,
    organization,
    workspace,
    sibling_workspace,
):
    template = eval_template("own", organization=organization, workspace=workspace)
    group = eval_group(
        "sibling", organization=organization, workspace=sibling_workspace
    )
    runs_before = RunTest.no_workspace_objects.count()

    response = post_create([eval_config(template, group)])

    assert_not_found(response, group, runs_before)
    assert not SimulateEvalConfig.objects.filter(eval_template=template).exists()


def test_create_answers_404_for_deleted_eval_group(
    post_create,
    organization,
    workspace,
):
    template = eval_template("own", organization=organization, workspace=workspace)
    group = eval_group("deleted", organization=organization, workspace=workspace)
    group.delete()
    runs_before = RunTest.no_workspace_objects.count()

    response = post_create([eval_config(template, group)])

    assert_not_found(response, group, runs_before)
    assert not SimulateEvalConfig.objects.filter(eval_template=template).exists()


def test_create_binds_eval_group_from_own_workspace(
    post_create,
    organization,
    workspace,
):
    template = eval_template("own", organization=organization, workspace=workspace)
    group = eval_group("own", organization=organization, workspace=workspace)

    response = post_create([eval_config(template, group)])

    assert response.status_code == status.HTTP_201_CREATED
    assert SimulateEvalConfig.objects.filter(
        eval_template=template, eval_group=group
    ).exists()


def test_create_binds_sample_eval_group(post_create, organization, workspace):
    template = eval_template("own", organization=organization, workspace=workspace)
    group = sample_eval_group("sample")

    response = post_create([eval_config(template, group)])

    assert response.status_code == status.HTTP_201_CREATED
    assert SimulateEvalConfig.objects.filter(
        eval_template=template, eval_group=group
    ).exists()


def test_create_with_one_foreign_eval_group_in_the_list_writes_nothing(
    post_create,
    organization,
    workspace,
    other_org_workspace,
):
    """A visible entry listed before an entry with another organization's
    group is not created either."""
    template = eval_template("own", organization=organization, workspace=workspace)
    group = eval_group(
        "other-org-mixed",
        organization=other_org_workspace.organization,
        workspace=other_org_workspace,
    )
    runs_before = RunTest.no_workspace_objects.count()

    response = post_create(
        [
            eval_config(template, name="without-group"),
            eval_config(template, group, name="with-group"),
        ]
    )

    assert_not_found(response, group, runs_before)
    assert not SimulateEvalConfig.objects.filter(eval_template=template).exists()


@pytest.mark.parametrize(
    "serializer_class",
    [EvalConfigUpdateRequestSerializer, HarnessEnvironmentEvalEditSerializer],
)
def test_eval_config_edit_takes_no_eval_group(serializer_class):
    """Editing an eval config keeps the group it was created with."""
    serializer = serializer_class(
        data={"name": "renamed", "eval_group": str(uuid.uuid4())}
    )

    assert not serializer.is_valid()
    assert "eval_group" in serializer.errors
