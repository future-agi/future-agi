"""Eval summaries of an agent version cover the eval templates the caller may read.

The eval summary and the version diff use the template scope of the run grid:
built-in templates, the active workspace's templates (soft-deleted ones included)
and the organization's legacy no-workspace templates on the default workspace, or
on any workspace for an Admin/Owner.
"""

import uuid

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import _make_workspace_user
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    CallExecution,
    RunTest,
    Scenarios,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.services import agent_version_diff
from simulate.tests.test_no_workspace_agent_reads import _get
from simulate.views.agent_version import AgentVersionEvalSummaryView
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

SYSTEM = OwnerChoices.SYSTEM.value
USER = OwnerChoices.USER.value

SCOPES = pytest.mark.parametrize(
    ("role", "active", "readable"),
    [
        ("owner", "default", {"builtin", "default", "default-deleted", "legacy"}),
        ("owner", "second", {"builtin", "second", "second-deleted", "legacy"}),
        ("member", "second", {"builtin", "second", "second-deleted"}),
    ],
)


@pytest.fixture
def second_workspace(organization, user):
    return Workspace.no_workspace_objects.create(
        name="Version scope second workspace",
        organization=organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )


@pytest.fixture
def other_org_workspace(user):
    return Workspace.no_workspace_objects.create(
        name="Version scope other workspace",
        organization=Organization.objects.create(name="Version scope other org"),
        created_by=user,
        is_default=False,
        is_active=True,
    )


@pytest.fixture
def templates(organization, workspace, second_workspace, other_org_workspace):
    """One template per owner shape, by key."""
    other_org = other_org_workspace.organization
    shapes = {
        "builtin": (None, None, SYSTEM, False),
        "default": (organization, workspace, USER, False),
        "default-deleted": (organization, workspace, USER, True),
        "second": (organization, second_workspace, USER, False),
        "second-deleted": (organization, second_workspace, USER, True),
        "legacy": (organization, None, USER, False),
        "other-org": (other_org, other_org_workspace, USER, False),
        "other-org-legacy": (other_org, None, USER, False),
        "no-org": (None, None, USER, False),
    }
    return {key: _make_template(key, *shape) for key, shape in shapes.items()}


def _make_template(key, organization, workspace, owner, deleted):
    template = EvalTemplate.no_workspace_objects.create(
        name=f"version-scope-{key}-{uuid.uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        owner=owner,
        config={"output": "Pass/Fail"},
        output_type_normalized="pass_fail",
    )
    # Pin the shape, whatever a save fills in from the workspace context.
    EvalTemplate._base_manager.filter(pk=template.pk).update(
        organization=organization,
        workspace=workspace,
        owner=owner,
        deleted=deleted,
    )
    return template


def _make_version(organization, workspace, templates):
    """A version with one completed call that passed an eval of each template."""
    agent = AgentDefinition.no_workspace_objects.create(
        agent_name="Version scope agent",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        description="Version scope agent",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    version = AgentVersion.no_workspace_objects.create(
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
        description="Version scope version",
        commit_message="Version scope version",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    run_test = RunTest.no_workspace_objects.create(
        name="Version scope run",
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        agent_definition=agent,
        agent_version=version,
    )
    scenario = Scenarios.no_workspace_objects.create(
        name="Version scope scenario",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        organization=organization,
        workspace=workspace,
    )
    configs = {
        key: SimulateEvalConfig.objects.create(
            name=f"{key} check", eval_template=template, run_test=run_test
        )
        for key, template in templates.items()
    }
    CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        agent_version=version,
        status="completed",
        eval_outputs={
            str(config.id): {
                "name": config.name,
                "status": "completed",
                "output": "Passed",
                "output_type": "Pass/Fail",
            }
            for config in configs.values()
        },
    )
    return version, configs


def _sign_in(client, organization, workspace, role, owner):
    """Point ``client`` at ``workspace``, as its Owner or as a new Member."""
    if role == "member":
        member = _make_workspace_user(
            organization,
            workspace,
            org_role=OrganizationRoles.MEMBER,
            org_level=Level.MEMBER,
            ws_role=OrganizationRoles.WORKSPACE_MEMBER,
            ws_level=Level.WORKSPACE_MEMBER,
            prefix="version-scope-member",
        )
        client.force_authenticate(user=member)
    client.set_workspace(workspace)


def _get_eval_summary(client, version):
    response = client.get(
        f"/simulate/agent-definitions/{version.agent_definition_id}"
        f"/versions/{version.id}/eval-summary/"
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["result"]


def _ids(rows_by_key, keys):
    return {str(rows_by_key[key].id) for key in keys}


@SCOPES
def test_eval_summary_covers_only_templates_in_scope(
    auth_client,
    organization,
    user,
    workspace,
    second_workspace,
    templates,
    role,
    active,
    readable,
):
    """Evals bound to a template outside the caller's scope are left out."""
    active_workspace = {"default": workspace, "second": second_workspace}[active]
    version, configs = _make_version(organization, active_workspace, templates)
    _sign_in(auth_client, organization, active_workspace, role, user)

    result = _get_eval_summary(auth_client, version)

    assert {row["id"]: row["name"] for row in result} == {
        str(templates[key].id): templates[key].name for key in readable
    }
    bindings = {binding["id"] for row in result for binding in row["result"]}
    assert bindings == _ids(configs, readable)
    assert [row["total_pass_rate"] for row in result] == [100.0] * len(readable)


def test_eval_summary_is_empty_when_no_template_is_in_scope(
    auth_client, organization, workspace, templates
):
    """A version whose evals are all out of scope reads like one with no evals."""
    hidden = {key: templates[key] for key in ("second", "other-org", "no-org")}
    version, _ = _make_version(organization, workspace, hidden)

    assert _get_eval_summary(auth_client, version) == []


def test_eval_summary_without_a_workspace_covers_the_organization(
    organization, user, workspace, templates
):
    """An Owner with no active workspace reads every workspace's templates."""
    version, _ = _make_version(organization, workspace, templates)

    response = _get(
        AgentVersionEvalSummaryView.as_view(),
        user,
        organization,
        None,
        agent_id=version.agent_definition_id,
        version_id=version.id,
    )

    assert response.status_code == status.HTTP_200_OK
    readable = set(templates) - {"other-org", "other-org-legacy", "no-org"}
    summarized = {row["id"] for row in response.data["result"]}
    assert summarized == _ids(templates, readable)


@SCOPES
def test_version_diff_summarizes_only_templates_in_scope(
    auth_client,
    organization,
    user,
    workspace,
    second_workspace,
    templates,
    monkeypatch,
    role,
    active,
    readable,
):
    """The diff reads both versions' eval summaries in the caller's scope."""
    active_workspace = {"default": workspace, "second": second_workspace}[active]
    version, _ = _make_version(organization, active_workspace, templates)
    _sign_in(auth_client, organization, active_workspace, role, user)
    summarize = agent_version_diff._get_version_eval_summary
    summarized = []

    def record(*args, **kwargs):
        summary = summarize(*args, **kwargs)
        summarized.append({row["id"] for row in summary})
        return summary

    monkeypatch.setattr(agent_version_diff, "_get_version_eval_summary", record)

    response = auth_client.get(
        f"/simulate/agent-definitions/{version.agent_definition_id}/versions/diff/",
        {"base_version_id": str(version.id), "target_version_id": str(version.id)},
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert summarized == [_ids(templates, readable)] * 2


def test_version_summary_without_a_caller_covers_built_in_templates_only(
    organization, workspace, templates
):
    """With no workspace and no user, only the built-in templates are read."""
    version, _ = _make_version(organization, workspace, templates)

    summary = agent_version_diff._get_version_eval_summary(version)

    assert {row["id"] for row in summary} == _ids(templates, {"builtin"})
