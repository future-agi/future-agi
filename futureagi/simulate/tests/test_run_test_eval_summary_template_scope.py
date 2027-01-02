"""Eval summaries of a run cover the eval templates the caller may read.

The summary and its comparison use the template scope of the run grid: built-in
templates, the active workspace's templates (soft-deleted ones included) and the
organization's legacy no-workspace templates on the default workspace, or on any
workspace for an Admin/Owner.
"""

import json
import uuid

import pytest
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from accounts.tests.test_rbac_regressions import _make_workspace_user
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate
from simulate.models import (
    CallExecution,
    RunTest,
    Scenarios,
    SimulateEvalConfig,
    TestExecution,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db

SYSTEM = OwnerChoices.SYSTEM.value
USER = OwnerChoices.USER.value


@pytest.fixture
def second_workspace(organization, user):
    return Workspace.no_workspace_objects.create(
        name="Summary scope second workspace",
        organization=organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )


@pytest.fixture
def other_org_workspace(user):
    return Workspace.no_workspace_objects.create(
        name="Summary scope other workspace",
        organization=Organization.objects.create(name="Summary scope other org"),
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
        name=f"summary-scope-{key}-{uuid.uuid4().hex[:8]}",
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


def _make_run(organization, workspace, templates):
    """A run with one completed call that passed an eval of each template."""
    run_test = RunTest.no_workspace_objects.create(
        name="Summary scope run", organization=organization, workspace=workspace
    )
    execution = TestExecution.objects.create(
        run_test=run_test, status=TestExecution.ExecutionStatus.COMPLETED
    )
    scenario = Scenarios.no_workspace_objects.create(
        name="Summary scope scenario",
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
    return run_test, execution, configs


def _get_result(client, endpoint, run_test, execution):
    params = {
        "eval-summary": {"execution_id": str(execution.id)},
        "eval-summary-comparison": {"execution_ids": json.dumps([str(execution.id)])},
    }[endpoint]
    response = client.get(f"/simulate/run-tests/{run_test.id}/{endpoint}/", params)
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["result"]


@pytest.mark.parametrize("endpoint", ["eval-summary", "eval-summary-comparison"])
@pytest.mark.parametrize(
    ("role", "active", "readable"),
    [
        ("owner", "default", {"builtin", "default", "default-deleted", "legacy"}),
        ("owner", "second", {"builtin", "second", "second-deleted", "legacy"}),
        ("member", "second", {"builtin", "second", "second-deleted"}),
    ],
)
def test_summary_covers_only_templates_in_scope(
    auth_client,
    organization,
    workspace,
    second_workspace,
    templates,
    endpoint,
    role,
    active,
    readable,
):
    """Evals bound to a template outside the caller's scope are left out."""
    active_workspace = {"default": workspace, "second": second_workspace}[active]
    run_test, execution, configs = _make_run(organization, active_workspace, templates)
    if role == "member":
        member = _make_workspace_user(
            organization,
            active_workspace,
            org_role=OrganizationRoles.MEMBER,
            org_level=Level.MEMBER,
            ws_role=OrganizationRoles.WORKSPACE_MEMBER,
            ws_level=Level.WORKSPACE_MEMBER,
            prefix="summary-scope-member",
        )
        auth_client.force_authenticate(user=member)
    auth_client.set_workspace(active_workspace)

    result = _get_result(auth_client, endpoint, run_test, execution)

    if endpoint == "eval-summary-comparison":
        assert set(result) == {str(execution.id)}
        result = result[str(execution.id)]
    assert {row["id"]: row["name"] for row in result} == {
        str(templates[key].id): templates[key].name for key in readable
    }
    assert {binding["id"] for row in result for binding in row["result"]} == {
        str(configs[key].id) for key in readable
    }
    assert [row["total_pass_rate"] for row in result] == [100.0] * len(readable)


@pytest.mark.parametrize(
    ("endpoint", "empty"), [("eval-summary", []), ("eval-summary-comparison", {})]
)
def test_summary_is_empty_when_no_template_is_in_scope(
    auth_client, organization, workspace, templates, endpoint, empty
):
    """A run whose evals are all out of scope reads like a run with no evals."""
    hidden = {key: templates[key] for key in ("second", "other-org", "no-org")}
    run_test, execution, _ = _make_run(organization, workspace, hidden)

    assert _get_result(auth_client, endpoint, run_test, execution) == empty
