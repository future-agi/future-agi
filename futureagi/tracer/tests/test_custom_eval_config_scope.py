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
from tracer.serializers.custom_eval_config import CustomEvalConfigSerializer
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
    template = EvalTemplate.no_workspace_objects.create(
        name="config-scope-sibling-template",
        description="Owned by a sibling workspace",
        organization=project.organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"type": "pass_fail", "criteria": "Sibling criteria"},
    )
    knowledge_base = KnowledgeBaseFile.no_workspace_objects.create(
        name="Config scope sibling kb",
        organization=project.organization,
        workspace=workspace,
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
        workspace=workspace,
        project=sibling_project,
        template=template,
        knowledge_base=knowledge_base,
        config=config,
        version=version,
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


def test_create_rejects_a_knowledge_base_in_a_sibling_workspace(
    auth_client, project, eval_template, sibling_rows
):
    name = f"sibling-kb-{uuid.uuid4().hex}"
    response = auth_client.post(
        CONFIG_URL,
        {
            "project": str(project.id),
            "eval_template": str(eval_template.id),
            "name": name,
            "mapping": {"input": "input"},
            "kb_id": str(sibling_rows.knowledge_base.id),
        },
        format="json",
    )

    assert response.status_code == 400, response.content
    assert not CustomEvalConfig.objects.filter(name=name).exists()


def test_partial_update_rejects_a_knowledge_base_in_a_sibling_workspace(
    auth_client, custom_eval_config, sibling_rows
):
    response = auth_client.patch(
        f"{CONFIG_URL}{custom_eval_config.id}/",
        {"kb_id": str(sibling_rows.knowledge_base.id)},
        format="json",
    )

    assert response.status_code == 400, response.content
    custom_eval_config.refresh_from_db()
    assert custom_eval_config.kb_id_id is None


def test_update_rejects_a_knowledge_base_in_a_sibling_workspace(
    auth_client, project, eval_template, custom_eval_config, sibling_rows
):
    response = auth_client.put(
        f"{CONFIG_URL}{custom_eval_config.id}/",
        {
            "project": str(project.id),
            "eval_template": str(eval_template.id),
            "name": custom_eval_config.name,
            "kb_id": str(sibling_rows.knowledge_base.id),
        },
        format="json",
    )

    assert response.status_code == 400, response.content
    custom_eval_config.refresh_from_db()
    assert custom_eval_config.kb_id_id is None


def test_non_default_workspace_scopes_knowledge_bases_to_its_own_workspace(
    auth_client, organization, workspace, eval_template, sibling_rows
):
    default_kb = KnowledgeBaseFile.no_workspace_objects.create(
        name="Config scope default kb",
        organization=organization,
        workspace=workspace,
    )
    unassigned_kb = KnowledgeBaseFile.no_workspace_objects.create(
        name="Config scope unassigned kb",
        organization=organization,
        workspace=None,
    )
    KnowledgeBaseFile.no_workspace_objects.filter(pk=unassigned_kb.pk).update(
        workspace=None
    )
    unassigned_kb.refresh_from_db()
    assert unassigned_kb.workspace_id is None

    auth_client.set_workspace(sibling_rows.workspace)

    for kb in (default_kb, unassigned_kb):
        name = f"out-of-ws-kb-{uuid.uuid4().hex}"
        response = auth_client.post(
            CONFIG_URL,
            {
                "project": str(sibling_rows.project.id),
                "eval_template": str(eval_template.id),
                "name": name,
                "mapping": {"input": "input"},
                "kb_id": str(kb.id),
            },
            format="json",
        )
        assert response.status_code == 400, response.content
        assert not CustomEvalConfig.objects.filter(name=name).exists()

    own_name = f"sibling-own-kb-{uuid.uuid4().hex}"
    response = auth_client.post(
        CONFIG_URL,
        {
            "project": str(sibling_rows.project.id),
            "eval_template": str(eval_template.id),
            "name": own_name,
            "mapping": {"input": "input"},
            "kb_id": str(sibling_rows.knowledge_base.id),
        },
        format="json",
    )
    assert response.status_code == 200, response.content
    saved = CustomEvalConfig.objects.get(name=own_name)
    assert saved.project_id == sibling_rows.project.id
    assert saved.kb_id_id == sibling_rows.knowledge_base.id


def test_default_workspace_accepts_own_unassigned_knowledge_base(
    auth_client, organization, project, eval_template, other_org
):
    own_unassigned_kb = KnowledgeBaseFile.no_workspace_objects.create(
        name="Config scope legacy kb",
        organization=organization,
        workspace=None,
    )
    KnowledgeBaseFile.no_workspace_objects.filter(pk=own_unassigned_kb.pk).update(
        workspace=None
    )
    own_unassigned_kb.refresh_from_db()
    other_unassigned_kb = KnowledgeBaseFile.no_workspace_objects.create(
        name="Config scope other legacy kb",
        organization=other_org.organization,
        workspace=None,
    )
    assert own_unassigned_kb.workspace_id is None
    assert other_unassigned_kb.workspace_id is None

    rejected_name = f"other-legacy-kb-{uuid.uuid4().hex}"
    rejected = auth_client.post(
        CONFIG_URL,
        {
            "project": str(project.id),
            "eval_template": str(eval_template.id),
            "name": rejected_name,
            "mapping": {"input": "input"},
            "kb_id": str(other_unassigned_kb.id),
        },
        format="json",
    )
    assert rejected.status_code == 400, rejected.content
    assert not CustomEvalConfig.objects.filter(name=rejected_name).exists()

    accepted_name = f"legacy-kb-{uuid.uuid4().hex}"
    accepted = auth_client.post(
        CONFIG_URL,
        {
            "project": str(project.id),
            "eval_template": str(eval_template.id),
            "name": accepted_name,
            "mapping": {"input": "input"},
            "kb_id": str(own_unassigned_kb.id),
        },
        format="json",
    )
    assert accepted.status_code == 200, accepted.content
    saved = CustomEvalConfig.objects.get(name=accepted_name)
    assert saved.kb_id_id == own_unassigned_kb.id


def test_create_rejects_a_user_eval_template_in_a_sibling_workspace(
    auth_client, project, sibling_rows
):
    name = f"sibling-template-{uuid.uuid4().hex}"
    response = auth_client.post(
        CONFIG_URL,
        {
            "project": str(project.id),
            "eval_template": str(sibling_rows.template.id),
            "name": name,
            "mapping": {"input": "input"},
        },
        format="json",
    )

    assert response.status_code == 400, response.content
    assert "does not exist" in _body(response)
    assert not CustomEvalConfig.objects.filter(name=name).exists()


def test_partial_update_rejects_a_user_eval_template_in_a_sibling_workspace(
    auth_client, eval_template, custom_eval_config, sibling_rows
):
    response = auth_client.patch(
        f"{CONFIG_URL}{custom_eval_config.id}/",
        {"eval_template": str(sibling_rows.template.id)},
        format="json",
    )

    assert response.status_code == 400, response.content
    assert "does not exist" in _body(response)
    custom_eval_config.refresh_from_db()
    assert custom_eval_config.eval_template_id == eval_template.id


def test_serializer_kb_queryset_for_requests_without_workspace(
    user, organization, workspace, sibling_rows, other_org
):
    own_kb = KnowledgeBaseFile.no_workspace_objects.create(
        name="Config scope serializer own kb",
        organization=organization,
        workspace=workspace,
    )
    org_request = SimpleNamespace(
        user=user,
        organization=organization,
        workspace=None,
    )
    org_serializer = CustomEvalConfigSerializer(context={"request": org_request})
    org_fields = org_serializer.get_fields()
    kb_ids = {row.id for row in org_fields["kb_id"].queryset}
    assert kb_ids == {own_kb.id, sibling_rows.knowledge_base.id}
    assert other_org.knowledge_base.id not in kb_ids

    denied = SimpleNamespace(
        user=user,
        organization=organization,
        workspace=None,
        no_workspace_access=True,
    )
    denied_serializer = CustomEvalConfigSerializer(context={"request": denied})
    denied_fields = denied_serializer.get_fields()
    assert not denied_fields["kb_id"].queryset.exists()


def test_default_workspace_rejects_a_project_in_a_sibling_workspace(
    auth_client, project, eval_template, custom_eval_config, sibling_rows
):
    name = f"sibling-project-{uuid.uuid4().hex}"
    create_response = auth_client.post(
        CONFIG_URL,
        {
            "project": str(sibling_rows.project.id),
            "eval_template": str(eval_template.id),
            "name": name,
            "mapping": {"input": "input"},
        },
        format="json",
    )

    assert create_response.status_code == 400, create_response.content
    assert not CustomEvalConfig.objects.filter(name=name).exists()
    assert not CustomEvalConfig.objects.filter(
        project=sibling_rows.project, name=name
    ).exists()

    patch_response = auth_client.patch(
        f"{CONFIG_URL}{custom_eval_config.id}/",
        {"project": str(sibling_rows.project.id)},
        format="json",
    )

    assert patch_response.status_code == 400, patch_response.content
    custom_eval_config.refresh_from_db()
    assert custom_eval_config.project_id == project.id
