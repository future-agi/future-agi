"""Regression tests for ported Omega 1.0 dataset views, schema, comments & eval routes."""

from __future__ import annotations

import uuid

import pytest
from django.urls import resolve
from rest_framework.test import APIClient

PORTED_DATASET_AND_EVAL_ROUTES = [
    "/model-hub/r4/endpoints/test/",
    "/model-hub/r4/mcp/list-tools/",
    "/model-hub/r4/mcp/call/",
    "/model-hub/develops/{u}/user-evals/{u}/status/",
    "/model-hub/eval-templates/{u}/versions/compare/",
    "/model-hub/datasets/{u}/experiment-trend/",
    "/model-hub/datasets/{u}/external-metrics/",
    "/model-hub/r4/runs/{u}/paths/",
    "/model-hub/r4/datasets/{u}/voice-summary/",
    "/model-hub/r3/saved-views/",
    "/model-hub/r3/saved-views/{u}/",
    "/model-hub/datasets/{u}/schema/",
    "/model-hub/eval-mapping-preview/",
    "/model-hub/datasets/{u}/rows/{u}/",
    "/model-hub/datasets/{u}/comments/",
    "/model-hub/datasets/{u}/rows/{u}/comments/",
    "/model-hub/datasets/{u}/rows/{u}/comments/{u}/",
]


def test_all_ported_dataset_and_eval_routes_resolve() -> None:
    u = str(uuid.uuid4())
    for template in PORTED_DATASET_AND_EVAL_ROUTES:
        match = resolve(template.format(u=u))
        assert match.func is not None


@pytest.mark.parametrize(
    "method,template",
    [
        ("post", "/model-hub/r4/endpoints/test/"),
        ("post", "/model-hub/r4/mcp/list-tools/"),
        ("post", "/model-hub/r4/mcp/call/"),
        ("get", "/model-hub/develops/{u}/user-evals/{u}/status/"),
        ("get", "/model-hub/eval-templates/{u}/versions/compare/"),
        ("get", "/model-hub/datasets/{u}/experiment-trend/"),
        ("get", "/model-hub/datasets/{u}/external-metrics/"),
        ("get", "/model-hub/r4/runs/{u}/paths/"),
        ("get", "/model-hub/r4/datasets/{u}/voice-summary/"),
        ("get", "/model-hub/r3/saved-views/"),
        ("get", "/model-hub/datasets/{u}/schema/"),
        ("post", "/model-hub/eval-mapping-preview/"),
        ("get", "/model-hub/datasets/{u}/rows/{u}/"),
        ("get", "/model-hub/datasets/{u}/comments/"),
    ],
)
def test_private_dataset_and_eval_routes_require_auth(
    method: str, template: str
) -> None:
    client = APIClient()
    url = template.format(u=str(uuid.uuid4()))
    resp = getattr(client, method)(url, data={}, format="json")
    assert resp.status_code in (401, 403), (url, resp.status_code)


def test_schedule_dispatch_task_and_scoring_validators_importable() -> None:
    from model_hub.services.experiment_schedules import run_schedule_tick
    from model_hub.tasks import dispatch_experiment_schedules
    from model_hub.utils.scoring import (
        ChoiceScoreOverrideError,
        validate_choice_score_override,
    )

    assert callable(run_schedule_tick)
    assert callable(dispatch_experiment_schedules)
    assert issubclass(ChoiceScoreOverrideError, ValueError)
    assert callable(validate_choice_score_override)


@pytest.mark.django_db
def test_version_compare_enforces_org_and_workspace_tenancy() -> None:
    from accounts.models.organization_membership import OrganizationMembership
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from conftest import WorkspaceAwareAPIClient
    from model_hub.models.choices import OwnerChoices
    from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
    from model_hub.tests.dataset_collab_tenants import make_client, make_tenant
    from tfc.constants.levels import Level

    tenant_a = make_tenant("ver-cmp-a")
    tenant_b = make_tenant("ver-cmp-b")

    membership_a = OrganizationMembership.no_workspace_objects.get(
        user=tenant_a["user"], organization=tenant_a["org"]
    )
    second_workspace = Workspace.objects.create(
        name="Collab Workspace Other",
        organization=tenant_a["org"],
        is_default=False,
        is_active=True,
        created_by=tenant_a["user"],
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        user=tenant_a["user"],
        workspace=second_workspace,
        defaults={
            "role": "workspace_admin",
            "level": Level.OWNER,
            "is_active": True,
            "organization_membership": membership_a,
        },
    )

    template = EvalTemplate.no_workspace_objects.create(
        name=f"tenant-a-eval-{uuid.uuid4().hex[:6]}",
        organization=tenant_a["org"],
        workspace=tenant_a["workspace"],
        owner=OwnerChoices.USER.value,
        config={"output": "Pass/Fail"},
        output_type_normalized="pass_fail",
        eval_tags=["llm"],
        visible_ui=True,
    )
    EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=1,
        criteria="secret-criteria-v1",
        model="gpt-4o-mini",
        config_snapshot={"step": 1},
        is_default=False,
        created_by=tenant_a["user"],
    )
    EvalTemplateVersion.objects.create(
        eval_template=template,
        version_number=2,
        criteria="secret-criteria-v2",
        model="gpt-4o",
        config_snapshot={"step": 2},
        is_default=True,
        created_by=tenant_a["user"],
    )

    url = f"/model-hub/eval-templates/{template.id}/versions/compare/?a=1&b=2"

    # Own workspace succeeds with 200 and returns diffs.
    own_client = make_client(tenant_a)
    own_resp = own_client.get(url)
    assert own_resp.status_code == 200, own_resp.data
    result = own_resp.data["result"]
    assert result["template_id"] == str(template.id)
    assert result["version_a"] == 1
    assert result["version_b"] == 2
    criteria_diff = next(d for d in result["diffs"] if d["field"] == "criteria")
    assert criteria_diff["version_a_value"] == "secret-criteria-v1"
    assert criteria_diff["version_b_value"] == "secret-criteria-v2"
    assert criteria_diff["changed"] is True

    # Cross-workspace (same organization, different workspace) returns 404.
    other_ws_client = WorkspaceAwareAPIClient()
    other_ws_client.force_authenticate(user=tenant_a["user"])
    other_ws_client.set_workspace(second_workspace)
    cross_ws_resp = other_ws_client.get(url)
    assert cross_ws_resp.status_code == 404, cross_ws_resp.data
    assert "secret-criteria" not in str(cross_ws_resp.content)

    # Reverse cross-workspace (non-default template accessed from default workspace) returns 404.
    other_ws_template = EvalTemplate.no_workspace_objects.create(
        name=f"tenant-a-other-ws-eval-{uuid.uuid4().hex[:6]}",
        organization=tenant_a["org"],
        workspace=second_workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "Pass/Fail"},
        output_type_normalized="pass_fail",
        eval_tags=["llm"],
        visible_ui=True,
    )
    EvalTemplateVersion.objects.create(
        eval_template=other_ws_template,
        version_number=1,
        criteria="other-ws-secret-v1",
        model="gpt-4o-mini",
        config_snapshot={},
        is_default=False,
        created_by=tenant_a["user"],
    )
    EvalTemplateVersion.objects.create(
        eval_template=other_ws_template,
        version_number=2,
        criteria="other-ws-secret-v2",
        model="gpt-4o",
        config_snapshot={},
        is_default=True,
        created_by=tenant_a["user"],
    )
    reverse_ws_url = (
        f"/model-hub/eval-templates/{other_ws_template.id}/versions/compare/?a=1&b=2"
    )
    reverse_ws_resp = own_client.get(reverse_ws_url)
    assert reverse_ws_resp.status_code == 404, reverse_ws_resp.data
    assert "other-ws-secret" not in str(reverse_ws_resp.content)

    # Cross-organization returns 404.
    foreign_client = make_client(tenant_b)
    cross_org_resp = foreign_client.get(url)
    assert cross_org_resp.status_code == 404, cross_org_resp.data
    assert "secret-criteria" not in str(cross_org_resp.content)


@pytest.mark.django_db
def test_saved_views_create_restore_and_reject_non_empty_expr() -> None:
    from model_hub.models.dataset_views import DatasetSavedView
    from model_hub.tests.dataset_collab_tenants import make_client, make_tenant

    tenant = make_tenant("saved-views")
    client = make_client(tenant)
    dataset_id = str(tenant["dataset"].id)

    # Create with empty/no expr succeeds without ImportError.
    create_resp = client.post(
        "/model-hub/r3/saved-views/",
        {
            "surface": "grid",
            "scope": dataset_id,
            "name": "Default Grid View",
            "state": {"density": "compact", "q": "hello", "expr": ""},
            "shared": False,
        },
        format="json",
    )
    assert create_resp.status_code in (200, 201), create_resp.data
    assert create_resp.data["status"] is True
    view_id = create_resp.data["result"]["id"]
    assert create_resp.data["result"]["name"] == "Default Grid View"
    assert create_resp.data["result"]["state"]["q"] == "hello"

    # Delete then restore succeeds without ImportError.
    del_resp = client.delete(f"/model-hub/r3/saved-views/{view_id}/")
    assert del_resp.status_code == 200, del_resp.data
    assert DatasetSavedView.objects.get(id=view_id).deleted is True

    restore_resp = client.post(
        "/model-hub/r3/saved-views/",
        {
            "surface": "grid",
            "scope": dataset_id,
            "restore_id": view_id,
        },
        format="json",
    )
    assert restore_resp.status_code in (200, 201), restore_resp.data
    assert restore_resp.data["status"] is True
    assert restore_resp.data["result"]["id"] == view_id
    assert DatasetSavedView.objects.get(id=view_id).deleted is False

    # Create with omitted expr also succeeds.
    no_expr_resp = client.post(
        "/model-hub/r3/saved-views/",
        {
            "surface": "grid",
            "scope": dataset_id,
            "name": "No Expr View",
            "state": {"density": "comfortable"},
            "shared": False,
        },
        format="json",
    )
    assert no_expr_resp.status_code in (200, 201), no_expr_resp.data
    assert no_expr_resp.data["status"] is True

    # Non-empty expr returns clean HTTP 400 when expression engine is unavailable.
    expr_resp = client.post(
        "/model-hub/r3/saved-views/",
        {
            "surface": "grid",
            "scope": dataset_id,
            "name": "Expression View",
            "state": {"density": "compact", "expr": "question == 'hi'"},
            "shared": False,
        },
        format="json",
    )
    assert expr_resp.status_code == 400, expr_resp.data
    assert not DatasetSavedView.objects.filter(
        dataset=tenant["dataset"], name="Expression View"
    ).exists()
