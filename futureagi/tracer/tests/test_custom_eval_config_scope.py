"""Custom eval config reads and writes stay inside the caller's organization.

Related rows named in a request (project, eval template, knowledge base) and
the configs a request opens must belong to the caller's organization, and to
the request's workspace when it has one.
"""

import json
import uuid
from types import SimpleNamespace

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.develop_dataset import KnowledgeBaseFile
from model_hub.models.evals_metric import EvalTemplate
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.models.project_version import ProjectVersion
from tracer.views.custom_eval_config import CustomEvalConfigView

pytestmark = pytest.mark.django_db
CONFIG_URL = "/tracer/custom-eval-config/"
RUN_URL = "/tracer/custom-eval-config/run_evaluation/"


@pytest.fixture
def other_org(user, project):
    organization = Organization.objects.create(name="Config scope other org")
    workspace = Workspace.no_workspace_objects.create(
        name="Config scope other workspace",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    other_project = Project.no_workspace_objects.create(
        name="Config scope other project",
        organization=organization,
        workspace=workspace,
        model_type=project.model_type,
        trace_type="observe",
    )
    template = EvalTemplate.no_workspace_objects.create(
        name="config-scope-other-template",
        description="Owned by another organization",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"type": "pass_fail", "criteria": "Other criteria"},
    )
    knowledge_base = KnowledgeBaseFile.no_workspace_objects.create(
        name="Config scope other kb",
        organization=organization,
        workspace=workspace,
    )
    return SimpleNamespace(
        organization=organization,
        workspace=workspace,
        project=other_project,
        template=template,
        knowledge_base=knowledge_base,
    )


@pytest.fixture
def sibling_rows(user, project, eval_template):
    workspace = Workspace.no_workspace_objects.create(
        name="Config scope sibling workspace",
        organization=project.organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    sibling_project = Project.no_workspace_objects.create(
        name="Config scope sibling project",
        organization=project.organization,
        workspace=workspace,
        model_type=project.model_type,
        trace_type="experiment",
    )
    config = CustomEvalConfig.objects.create(
        name="Config scope sibling config",
        project=sibling_project,
        eval_template=eval_template,
        config={},
        mapping={"input": "input"},
        filters={},
    )
    version = ProjectVersion.objects.create(
        project=sibling_project,
        name="Sibling run",
        version="v1",
    )
    return SimpleNamespace(
        workspace=workspace, project=sibling_project, config=config, version=version
    )


def _body(response):
    return json.dumps(response.json())


def test_create_refuses_a_project_in_another_organization(
    auth_client, eval_template, other_org
):
    name = f"other-project-{uuid.uuid4().hex}"
    response = auth_client.post(
        CONFIG_URL,
        {
            "project": str(other_org.project.id),
            "eval_template": str(eval_template.id),
            "name": name,
            "mapping": {"input": "input"},
        },
        format="json",
    )

    assert response.status_code == 400, response.content
    assert not CustomEvalConfig.objects.filter(name=name).exists()
    assert not CustomEvalConfig.objects.filter(project=other_org.project).exists()


def test_create_refuses_an_eval_template_owned_by_another_organization(
    auth_client, project, other_org
):
    name = f"other-template-{uuid.uuid4().hex}"
    response = auth_client.post(
        CONFIG_URL,
        {
            "project": str(project.id),
            "eval_template": str(other_org.template.id),
            "name": name,
            "mapping": {"input": "input"},
        },
        format="json",
    )

    assert response.status_code == 400, response.content
    assert "does not exist" in _body(response)
    assert not CustomEvalConfig.objects.filter(name=name).exists()


def test_create_refuses_a_knowledge_base_in_another_organization(
    auth_client, project, eval_template, other_org
):
    name = f"other-kb-{uuid.uuid4().hex}"
    response = auth_client.post(
        CONFIG_URL,
        {
            "project": str(project.id),
            "eval_template": str(eval_template.id),
            "name": name,
            "mapping": {"input": "input"},
            "kb_id": str(other_org.knowledge_base.id),
        },
        format="json",
    )

    assert response.status_code == 400, response.content
    assert not CustomEvalConfig.objects.filter(name=name).exists()


def test_create_still_accepts_own_project_template_and_kb(
    auth_client, organization, workspace, project, eval_template
):
    knowledge_base = KnowledgeBaseFile.no_workspace_objects.create(
        name="Config scope own kb",
        organization=organization,
        workspace=workspace,
    )
    name = f"own-rows-{uuid.uuid4().hex}"
    response = auth_client.post(
        CONFIG_URL,
        {
            "project": str(project.id),
            "eval_template": str(eval_template.id),
            "name": name,
            "mapping": {"input": "input"},
            "kb_id": str(knowledge_base.id),
        },
        format="json",
    )

    assert response.status_code == 200, response.content
    saved = CustomEvalConfig.objects.get(name=name)
    assert saved.project_id == project.id
    assert saved.kb_id_id == knowledge_base.id


def test_partial_update_cannot_move_a_config_to_another_organization(
    auth_client, project, custom_eval_config, other_org
):
    response = auth_client.patch(
        f"{CONFIG_URL}{custom_eval_config.id}/",
        {"project": str(other_org.project.id)},
        format="json",
    )

    assert response.status_code == 400, response.content
    custom_eval_config.refresh_from_db()
    assert custom_eval_config.project_id == project.id


def test_partial_update_refuses_an_eval_template_owned_by_another_organization(
    auth_client, eval_template, custom_eval_config, other_org
):
    response = auth_client.patch(
        f"{CONFIG_URL}{custom_eval_config.id}/",
        {"eval_template": str(other_org.template.id)},
        format="json",
    )

    assert response.status_code == 400, response.content
    assert "does not exist" in _body(response)
    custom_eval_config.refresh_from_db()
    assert custom_eval_config.eval_template_id == eval_template.id


def test_update_cannot_move_a_config_to_another_organization(
    auth_client, project, eval_template, custom_eval_config, other_org
):
    response = auth_client.put(
        f"{CONFIG_URL}{custom_eval_config.id}/",
        {
            "project": str(other_org.project.id),
            "eval_template": str(eval_template.id),
            "name": custom_eval_config.name,
        },
        format="json",
    )

    assert response.status_code == 400, response.content
    custom_eval_config.refresh_from_db()
    assert custom_eval_config.project_id == project.id


def test_partial_update_leaves_a_config_in_a_sibling_workspace(
    auth_client, sibling_rows
):
    config = sibling_rows.config
    response = auth_client.patch(
        f"{CONFIG_URL}{config.id}/",
        {"name": "Renamed from another workspace"},
        format="json",
    )

    assert response.status_code == 400, response.content
    assert "does not exist" in _body(response)
    config.refresh_from_db()
    assert config.name == "Config scope sibling config"


def test_run_evaluation_does_not_open_a_config_in_a_sibling_workspace(
    auth_client, project_version, sibling_rows
):
    response = auth_client.post(
        RUN_URL,
        {
            "custom_eval_config_id": str(sibling_rows.config.id),
            "project_version_id": str(project_version.id),
        },
        format="json",
    )

    assert response.status_code == 400, response.content
    assert "does not exist" in _body(response)


def test_run_evaluation_does_not_open_a_version_in_a_sibling_workspace(
    auth_client, custom_eval_config, sibling_rows
):
    response = auth_client.post(
        RUN_URL,
        {
            "custom_eval_config_id": str(custom_eval_config.id),
            "project_version_id": str(sibling_rows.version.id),
        },
        format="json",
    )

    assert response.status_code == 400, response.content
    assert "does not exist" in _body(response)


def test_request_without_workspace_sees_only_its_organization_configs(
    user, organization, custom_eval_config, other_org
):
    other_config = CustomEvalConfig.objects.create(
        name="Config scope other config",
        project=other_org.project,
        eval_template=other_org.template,
        config={},
        mapping={},
        filters={},
    )
    request = SimpleNamespace(
        user=user,
        organization=organization,
        workspace=None,
        organization_level=user.get_membership_level(organization),
        query_params={},
    )
    view = CustomEvalConfigView()
    view.request = request
    view.format_kwarg = None

    view.kwargs = {}
    assert {row.id for row in view.get_queryset()} == {custom_eval_config.id}

    view.kwargs = {"pk": str(other_config.id)}
    assert not view.get_queryset().exists()

    view.kwargs = {"pk": str(custom_eval_config.id)}
    assert view.get_queryset().get().id == custom_eval_config.id
