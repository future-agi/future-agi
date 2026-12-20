"""Task settings and eval config checks use the authenticated request's scope."""

from types import SimpleNamespace

import pytest

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import set_workspace_context
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.models.trace_error_analysis_task import TraceErrorAnalysisTask
from tracer.views.custom_eval_config import CustomEvalConfigView
from tracer.views.error_analysis import TraceErrorTaskView

pytestmark = pytest.mark.django_db


@pytest.fixture
def sibling_config(project, user, eval_template):
    sibling = Workspace.no_workspace_objects.create(
        organization=project.organization,
        name="Settings workspace",
        created_by=user,
    )
    sibling_project = Project.no_workspace_objects.create(
        name="Settings project",
        trace_type=project.trace_type,
        model_type=project.model_type,
        organization=project.organization,
        workspace=sibling,
    )
    return CustomEvalConfig.objects.create(
        project=sibling_project,
        eval_template=eval_template,
        name="Settings eval",
        mapping={"input": "saved"},
    )


@pytest.fixture
def legacy_config(project, eval_template):
    legacy_project = Project.no_workspace_objects.create(
        name="Legacy settings project",
        trace_type=project.trace_type,
        model_type=project.model_type,
        organization=project.organization,
    )
    # A project created before workspaces has no workspace.
    Project.no_workspace_objects.filter(pk=legacy_project.pk).update(workspace=None)
    legacy_project = Project.no_workspace_objects.get(pk=legacy_project.pk)
    assert legacy_project.workspace_id is None
    return CustomEvalConfig.objects.create(
        project=legacy_project,
        eval_template=eval_template,
        name="Legacy settings eval",
        mapping={"input": "saved"},
    )


def _request(scope, **fields):
    """The request as authentication leaves it: attributes and context agree."""
    set_workspace_context(
        workspace=scope["workspace"],
        organization=scope["organization"],
        user=scope["user"],
    )
    return SimpleNamespace(**scope, **fields)


def _check_conflict(scope, config):
    data = {
        "project_name": config.project.name,
        "project_type": config.project.trace_type,
        "eval_tags": [
            {
                "custom_eval_name": config.name,
                "eval_name": config.eval_template.name,
                "mapping": {"input": "proposed"},
            },
        ],
    }
    response = CustomEvalConfigView().check_exists(
        _request(scope, method="POST", data=data)
    )
    assert response.status_code == 200, response.data
    return response.data["result"]


def _assert_config_access(user, organization, workspace, config, *, visible):
    scope = {"user": user, "organization": organization, "workspace": workspace}
    project = config.project
    view = TraceErrorTaskView()
    read = view.get(_request(scope, method="GET", data={}), project.pk)
    update = view.post(
        _request(scope, method="POST", data={"sampling_rate": 0.25}),
        project.pk,
    )
    conflict = _check_conflict(scope, config)
    tasks = TraceErrorAnalysisTask.all_objects.filter(project=project)
    if visible:
        for response in (read, update):
            assert response.status_code == 200, response.data
            assert response.data["result"]["project_id"] == str(project.pk)
        assert tasks.get().sampling_rate == 0.25
        assert conflict["exists"] is True
    else:
        for response in (read, update):
            assert response.status_code == 404, response.data
            assert response.data["message"] == "Project not found"
        assert not tasks.exists()
        assert conflict == {
            "exists": False,
            "message": f"Project {project.name} does not exist",
        }


@pytest.mark.parametrize(
    ("role", "org_wide"),
    [
        (OrganizationRoles.MEMBER, False),
        (OrganizationRoles.MEMBER_VIEW_ONLY, False),
        (OrganizationRoles.ADMIN, True),
        (OrganizationRoles.OWNER, True),
    ],
)
def test_configs_follow_role_only_without_a_workspace(
    user,
    organization,
    workspace,
    sibling_config,
    role,
    org_wide,
):
    OrganizationMembership.no_workspace_objects.filter(
        organization=organization,
        user=user,
    ).update(role=role, level=Level.ORG_STRING_TO_LEVEL[role])
    _assert_config_access(user, organization, workspace, sibling_config, visible=False)
    _assert_config_access(user, organization, None, sibling_config, visible=org_wide)
    _assert_config_access(
        user,
        organization,
        sibling_config.project.workspace,
        sibling_config,
        visible=True,
    )


def test_request_must_resolve_the_projects_organization(user, sibling_config):
    _assert_config_access(user, None, None, sibling_config, visible=False)
    _assert_config_access(
        user,
        None,
        sibling_config.project.workspace,
        sibling_config,
        visible=False,
    )
    other = Organization.objects.create(name="Other settings organization")
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=other,
        role=OrganizationRoles.ADMIN,
        level=Level.ADMIN,
    )
    _assert_config_access(user, other, None, sibling_config, visible=False)


def test_eval_conflicts_on_same_named_projects(user, project, sibling_config):
    Project.no_workspace_objects.filter(pk=project.pk).update(
        name=sibling_config.project.name,
    )
    scope = {
        "user": user,
        "organization": project.organization,
        "workspace": project.workspace,
    }
    assert _check_conflict(scope, sibling_config) == {
        "exists": False,
        "message": "All custom eval configurations are valid",
    }
    # The owner with no selected workspace sees both same-named projects.
    scope["workspace"] = None
    assert _check_conflict(scope, sibling_config)["exists"] is True


def test_default_workspace_reads_projects_without_a_workspace(
    user,
    organization,
    workspace,
    sibling_config,
    legacy_config,
):
    assert workspace.is_default
    # Another organization's default workspace never sees this org's legacy project.
    other_org = Organization.objects.create(name="Other legacy org")
    other_default_ws = Workspace.no_workspace_objects.create(
        organization=other_org,
        name="Other default",
        is_default=True,
        created_by=user,
    )
    _assert_config_access(
        user,
        other_org,
        other_default_ws,
        legacy_config,
        visible=False,
    )
    # Another workspace of the organization holds only its own projects.
    _assert_config_access(
        user,
        organization,
        sibling_config.project.workspace,
        legacy_config,
        visible=False,
    )
    _assert_config_access(user, organization, workspace, legacy_config, visible=True)


def test_default_workspace_eval_conflict_prefers_exact_workspace_over_legacy_project(
    user,
    organization,
    workspace,
    project,
    eval_template,
    legacy_config,
):
    """When both a default-workspace project and a same-named no-workspace legacy
    project exist, check_exists prefers the exact workspace match so the legacy
    project does not cause a false eval conflict."""
    assert workspace.is_default
    same_name_default_project = Project.no_workspace_objects.create(
        name=legacy_config.project.name,
        trace_type=legacy_config.project.trace_type,
        model_type=legacy_config.project.model_type,
        organization=organization,
        workspace=workspace,
    )
    scope = {
        "user": user,
        "organization": organization,
        "workspace": workspace,
        "is_owner_or_admin": True,
    }
    # Only the legacy project has a conflicting mapping; the default-workspace
    # project has none, so check_exists must not report a false conflict.
    assert _check_conflict(scope, legacy_config)["exists"] is False

    # Once the default-workspace project itself has the conflicting config,
    # check_exists reports the conflict.
    default_config = CustomEvalConfig.objects.create(
        project=same_name_default_project,
        eval_template=eval_template,
        name=legacy_config.name,
        mapping={"input": "saved"},
    )
    assert _check_conflict(scope, default_config)["exists"] is True
