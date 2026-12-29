"""Run-test creation and eval-config structure respect eval template scope.

Creating a run test binds only evaluation templates visible from the caller's
organization and current workspace, together with built-in system templates.
Reading an evaluation config's structure checks the same visibility rule so
bound templates outside that scope are not returned.
"""

import uuid

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import AgentDefinition, RunTest, Scenarios, SimulateEvalConfig
from simulate.services.eval_config_edit import (
    resolve_eval_templates,
    visible_eval_template_query,
)

pytestmark = pytest.mark.django_db

TEMPLATE_NOT_FOUND_MESSAGE = "Evaluation template not found."
CONFIG_NOT_FOUND_MESSAGE = "Evaluation config not found."


@pytest.fixture
def sibling_workspace(organization, user):
    return Workspace.no_workspace_objects.create(
        name="Run test template scope sibling",
        organization=organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )


@pytest.fixture
def other_org_workspace(user):
    other_organization = Organization.objects.create(
        name="Run test template scope other org"
    )
    return Workspace.no_workspace_objects.create(
        name="Run test template scope other workspace",
        organization=other_organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )


def _make_template(name, *, organization, workspace, owner, deleted=False):
    template = EvalTemplate.no_workspace_objects.create(
        name=f"rt-scope-{name}-{uuid.uuid4().hex[:8]}",
        description=f"Unique template description for {name}",
        organization=organization,
        workspace=workspace,
        owner=owner,
        eval_type="code",
        config={
            "required_keys": ["text"],
            "eval_type_id": "Contains",
            "output": "Pass/Fail",
            "config": {},
        },
        eval_tags=["FUNCTION"],
        deleted=deleted,
    )
    EvalTemplate._base_manager.filter(pk=template.pk).update(
        organization=organization,
        workspace=workspace,
        owner=owner,
        deleted=deleted,
    )
    template.refresh_from_db()
    return template


@pytest.fixture
def scoped_templates(organization, workspace, sibling_workspace, other_org_workspace):
    other_org = other_org_workspace.organization
    return {
        "own": _make_template(
            "own",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
        ),
        "sibling": _make_template(
            "sibling",
            organization=organization,
            workspace=sibling_workspace,
            owner=OwnerChoices.USER.value,
        ),
        "org_level": _make_template(
            "org-level",
            organization=organization,
            workspace=None,
            owner=OwnerChoices.USER.value,
        ),
        "builtin": _make_template(
            "builtin",
            organization=None,
            workspace=None,
            owner=OwnerChoices.SYSTEM.value,
        ),
        "other_org": _make_template(
            "other-org",
            organization=other_org,
            workspace=other_org_workspace,
            owner=OwnerChoices.USER.value,
        ),
        "other_org_legacy": _make_template(
            "other-org-legacy",
            organization=other_org,
            workspace=None,
            owner=OwnerChoices.USER.value,
        ),
        "orgless_user": _make_template(
            "orgless-user",
            organization=None,
            workspace=None,
            owner=OwnerChoices.USER.value,
        ),
        "other_org_system": _make_template(
            "other-org-system",
            organization=other_org,
            workspace=other_org_workspace,
            owner=OwnerChoices.SYSTEM.value,
        ),
        "scoped_system": _make_template(
            "scoped-system",
            organization=None,
            workspace=sibling_workspace,
            owner=OwnerChoices.SYSTEM.value,
        ),
        "deleted": _make_template(
            "deleted",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            deleted=True,
        ),
        "deleted_sibling": _make_template(
            "deleted-sibling",
            organization=organization,
            workspace=sibling_workspace,
            owner=OwnerChoices.USER.value,
            deleted=True,
        ),
    }


def _agent_and_scenario(organization, workspace, suffix):
    agent = AgentDefinition.no_workspace_objects.create(
        agent_name=f"Template Scope Agent {suffix}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    scenario = Scenarios.no_workspace_objects.create(
        name=f"Template Scope Scenario {suffix}",
        source=f"Template scope source {suffix}",
        organization=organization,
        workspace=workspace,
    )
    return agent, scenario


def _post_create(client, agent, scenario, evaluations_config, *, workspace=None):
    extra = {}
    if workspace is not None:
        if hasattr(client, "set_workspace"):
            client.set_workspace(workspace)
        extra["HTTP_X_WORKSPACE_ID"] = str(workspace.id)
    return client.post(
        "/simulate/run-tests/create/",
        {
            "name": f"template-scope-run-{uuid.uuid4().hex[:8]}",
            "agent_definition_id": str(agent.id),
            "scenario_ids": [str(scenario.id)],
            "evaluations_config": evaluations_config,
        },
        format="json",
        **extra,
    )


def _assert_create_not_found(response, template, runs_before):
    assert response.status_code == status.HTTP_404_NOT_FOUND
    body = str(response.data)
    assert TEMPLATE_NOT_FOUND_MESSAGE in body
    assert str(template.id) not in body
    assert template.name not in body
    assert not SimulateEvalConfig.no_workspace_objects.filter(
        eval_template=template
    ).exists()
    assert RunTest.no_workspace_objects.count() == runs_before


def _make_run_test_with_config(organization, workspace, template):
    agent, _ = _agent_and_scenario(organization, workspace, uuid.uuid4().hex[:6])
    run_test = RunTest.no_workspace_objects.create(
        name=f"Structure Scope Run {uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
        source_type=RunTest.SourceTypes.AGENT_DEFINITION,
    )
    eval_config = SimulateEvalConfig.no_workspace_objects.create(
        name=f"config-{uuid.uuid4().hex[:8]}",
        eval_template=template,
        run_test=run_test,
        mapping={"text": "transcript"},
    )
    return run_test, eval_config


def _get_structure(client, run_test_id, eval_config_id, *, workspace=None):
    extra = {}
    if workspace is not None:
        if hasattr(client, "set_workspace"):
            client.set_workspace(workspace)
        extra["HTTP_X_WORKSPACE_ID"] = str(workspace.id)
    url = (
        f"/simulate/run-tests/{run_test_id}"
        f"/eval-configs/{eval_config_id}/get-structure/"
    )
    return client.get(url, **extra)


@pytest.mark.parametrize("name", ["own", "builtin", "org_level"])
def test_create_binds_visible_templates_in_default_workspace(
    auth_client, organization, workspace, scoped_templates, name
):
    agent, scenario = _agent_and_scenario(organization, workspace, name)
    template = scoped_templates[name]

    response = _post_create(
        auth_client, agent, scenario, [{"template_id": str(template.id)}]
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    assert SimulateEvalConfig.no_workspace_objects.filter(
        run_test_id=response.json()["id"],
        eval_template=template,
    ).exists()


@pytest.mark.parametrize(
    "name",
    [
        "sibling",
        "other_org",
        "other_org_legacy",
        "orgless_user",
        "other_org_system",
        "scoped_system",
        "deleted",
    ],
)
def test_create_rejects_out_of_scope_templates_in_default_workspace(
    auth_client, organization, workspace, scoped_templates, name
):
    agent, scenario = _agent_and_scenario(organization, workspace, name)
    template = scoped_templates[name]
    runs_before = RunTest.no_workspace_objects.count()

    response = _post_create(
        auth_client, agent, scenario, [{"template_id": str(template.id)}]
    )

    _assert_create_not_found(response, template, runs_before)


def test_create_rejects_unknown_template_without_creating_run_test(
    auth_client, organization, workspace
):
    agent, scenario = _agent_and_scenario(organization, workspace, "unknown")
    unknown_id = str(uuid.uuid4())
    runs_before = RunTest.no_workspace_objects.count()

    payload = [{"template_id": unknown_id}]
    response = _post_create(auth_client, agent, scenario, payload)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    body = str(response.data)
    assert TEMPLATE_NOT_FOUND_MESSAGE in body
    assert unknown_id not in body
    assert RunTest.no_workspace_objects.count() == runs_before


def test_create_rejects_mixed_visible_and_hidden_templates_atomically(
    auth_client, organization, workspace, scoped_templates
):
    agent, scenario = _agent_and_scenario(organization, workspace, "mixed")
    own = scoped_templates["own"]
    sibling = scoped_templates["sibling"]
    runs_before = RunTest.no_workspace_objects.count()

    response = _post_create(
        auth_client,
        agent,
        scenario,
        [{"template_id": str(own.id)}, {"template_id": str(sibling.id)}],
    )

    _assert_create_not_found(response, sibling, runs_before)
    has_own_config = SimulateEvalConfig.no_workspace_objects.filter(
        eval_template=own,
    ).exists()
    assert not has_own_config


@pytest.mark.parametrize("name", ["sibling", "builtin"])
def test_create_binds_visible_templates_in_nondefault_workspace(
    auth_client, organization, sibling_workspace, scoped_templates, name
):
    agent, scenario = _agent_and_scenario(
        organization, sibling_workspace, f"nondefault-{name}"
    )
    template = scoped_templates[name]

    response = _post_create(
        auth_client,
        agent,
        scenario,
        [{"template_id": str(template.id)}],
        workspace=sibling_workspace,
    )

    assert response.status_code == status.HTTP_201_CREATED, response.content
    assert SimulateEvalConfig.no_workspace_objects.filter(
        run_test_id=response.json()["id"],
        eval_template=template,
    ).exists()


@pytest.mark.parametrize(
    "name",
    [
        "own",
        "org_level",
        "other_org",
        "orgless_user",
        "scoped_system",
        "deleted_sibling",
    ],
)
def test_create_rejects_sibling_and_org_level_in_nondefault_workspace(
    auth_client, organization, sibling_workspace, scoped_templates, name
):
    agent, scenario = _agent_and_scenario(
        organization, sibling_workspace, f"nondefault-deny-{name}"
    )
    template = scoped_templates[name]
    runs_before = RunTest.no_workspace_objects.count()

    response = _post_create(
        auth_client,
        agent,
        scenario,
        [{"template_id": str(template.id)}],
        workspace=sibling_workspace,
    )

    _assert_create_not_found(response, template, runs_before)


@pytest.mark.parametrize("name", ["own", "builtin", "org_level"])
def test_get_structure_returns_visible_templates_in_default_workspace(
    auth_client, organization, workspace, scoped_templates, name
):
    template = scoped_templates[name]
    run_test, eval_config = _make_run_test_with_config(
        organization, workspace, template
    )

    response = _get_structure(auth_client, run_test.id, eval_config.id)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["eval"]["template_id"] == str(template.id)


@pytest.mark.parametrize(
    "name",
    [
        "sibling",
        "other_org",
        "other_org_legacy",
        "orgless_user",
        "other_org_system",
        "scoped_system",
        "deleted",
    ],
)
def test_get_structure_hides_out_of_scope_templates_in_default_workspace(
    auth_client, organization, workspace, scoped_templates, name
):
    template = scoped_templates[name]
    run_test, eval_config = _make_run_test_with_config(
        organization, workspace, template
    )

    denied = _get_structure(auth_client, run_test.id, eval_config.id)
    missing = _get_structure(auth_client, run_test.id, uuid.uuid4())

    assert denied.status_code == status.HTTP_404_NOT_FOUND
    assert denied.json() == missing.json()
    body = denied.content.decode()
    assert CONFIG_NOT_FOUND_MESSAGE in body
    assert template.name not in body
    assert template.description not in body


@pytest.mark.parametrize("name", ["sibling", "builtin"])
def test_get_structure_returns_visible_templates_in_nondefault_workspace(
    auth_client, organization, sibling_workspace, scoped_templates, name
):
    template = scoped_templates[name]
    run_test, eval_config = _make_run_test_with_config(
        organization, sibling_workspace, template
    )

    response = _get_structure(
        auth_client, run_test.id, eval_config.id, workspace=sibling_workspace
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["eval"]["template_id"] == str(template.id)


@pytest.mark.parametrize(
    "name",
    [
        "own",
        "org_level",
        "other_org",
        "orgless_user",
        "scoped_system",
        "deleted_sibling",
    ],
)
def test_get_structure_hides_sibling_and_org_level_in_nondefault_workspace(
    auth_client, organization, sibling_workspace, scoped_templates, name
):
    template = scoped_templates[name]
    run_test, eval_config = _make_run_test_with_config(
        organization, sibling_workspace, template
    )

    denied = _get_structure(
        auth_client, run_test.id, eval_config.id, workspace=sibling_workspace
    )
    missing = _get_structure(
        auth_client, run_test.id, uuid.uuid4(), workspace=sibling_workspace
    )

    assert denied.status_code == status.HTTP_404_NOT_FOUND
    assert denied.json() == missing.json()
    body = denied.content.decode()
    assert CONFIG_NOT_FOUND_MESSAGE in body
    assert template.name not in body
    assert template.description not in body


def test_resolve_eval_templates_without_workspace_allows_only_builtins(
    organization, scoped_templates
):
    builtin = scoped_templates["builtin"]
    resolved = resolve_eval_templates(
        [{"template_id": str(builtin.id)}], organization, None
    )
    assert resolved == {str(builtin.id): builtin}

    for name in (
        "own",
        "sibling",
        "org_level",
        "other_org",
        "orgless_user",
        "scoped_system",
        "deleted",
    ):
        assert (
            resolve_eval_templates(
                [{"template_id": str(scoped_templates[name].id)}],
                organization,
                None,
            )
            is None
        )
    assert (
        resolve_eval_templates([{"template_id": "not-a-uuid"}], organization, None)
        is None
    )


def test_visible_eval_template_query_mismatched_workspace_allows_only_builtins(
    organization, other_org_workspace, scoped_templates
):
    template_ids = [template.id for template in scoped_templates.values()]
    visible_ids = set(
        EvalTemplate.no_workspace_objects.filter(
            visible_eval_template_query(organization, other_org_workspace),
            id__in=template_ids,
            deleted=False,
        ).values_list("id", flat=True)
    )
    assert visible_ids == {scoped_templates["builtin"].id}
