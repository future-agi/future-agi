"""Audit endpoint contract, tenant isolation, permissions, and cursor tests."""

import uuid
from datetime import timedelta

import pytest
from django.urls import resolve
from django.utils import timezone

from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from conftest import WorkspaceAwareAPIClient
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentsTable
from model_hub.services.dataset_audit_writes import record_label_move
from tfc.constants.levels import Level

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("clean_workspace_context"),
]

URL = "/model-hub/audit/"


def _tenant(name):
    org = Organization.objects.create(name=name)
    user = User.objects.create_user(
        email=f"{name.lower()}-{uuid.uuid4()}@example.test",
        name=f"{name} Admin",
        organization=org,
    )
    workspace = Workspace.objects.create(
        name=f"{name} WS", organization=org, created_by=user
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=org,
        defaults={"level": Level.OWNER, "role": "Owner", "is_active": True},
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=user,
        workspace=workspace,
        defaults={
            "level": Level.WORKSPACE_ADMIN,
            "role": "workspace_admin",
            "organization_membership": membership,
            "is_active": True,
        },
    )
    dataset = Dataset.no_workspace_objects.create(
        name=f"{name} Dataset",
        organization=org,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    return {
        "org": org,
        "workspace": workspace,
        "user": user,
        "dataset": dataset,
    }, client


@pytest.fixture
def tenants():
    a, client_a = _tenant("TenantA")
    b, client_b = _tenant("TenantB")
    yield a, b, {"a": client_a, "b": client_b}
    client_a.stop_workspace_injection()
    client_b.stop_workspace_injection()


def query(tenant, kind="dataset", **extra):
    target = tenant["dataset"] if kind == "dataset" else tenant["workspace"]
    return {"scope": f"{kind}:{target.pk}", **extra}


def read(client, params):
    response = client.get(URL, params)
    assert response.status_code == 200, response.content
    return response.json()


def test_audit_route_and_empty_flat_contract(tenants):
    a, _, clients = tenants
    body = read(clients["a"], query(a))
    from model_hub.serializers.dataset_audit import DatasetAuditResponseSerializer
    from model_hub.views.dataset_audit import DatasetAuditView

    assert resolve(URL).func.view_class is DatasetAuditView
    assert set(body) == {
        "entries",
        "next_cursor",
        "total",
        "page_size",
        "scope",
        "groups",
        "actors",
        "coverage",
    }
    assert body["entries"] == []
    assert body["next_cursor"] is None
    assert body["total"] == 0
    assert body["page_size"] == 50
    assert body["scope"] == {
        "kind": "dataset",
        "id": str(a["dataset"].pk),
        "name": a["dataset"].name,
    }
    assert body["actors"] == []
    assert [g["key"] for g in body["groups"]] == [
        "versions",
        "labels",
        "rows",
        "access",
        "sharing",
        "reviews",
        "runs",
        "evaluators",
    ]
    serializer = DatasetAuditResponseSerializer(data=body)
    assert serializer.is_valid(), serializer.errors


def test_retained_label_move_and_cursor_pagination(tenants):
    a, _, clients = tenants
    v1, v2 = uuid.uuid4(), uuid.uuid4()
    log1 = record_label_move(a["dataset"], a["user"], "prod", None, v1, note="first")
    log2 = record_label_move(a["dataset"], a["user"], "prod", v1, v2, note="second")
    AuditLog.objects.filter(pk=log1.pk).update(
        created_at=timezone.now() - timedelta(minutes=2)
    )
    AuditLog.objects.filter(pk=log2.pk).update(
        created_at=timezone.now() - timedelta(minutes=1)
    )

    page1 = read(clients["a"], query(a, page_size=1))
    assert page1["total"] == 2
    assert len(page1["entries"]) == 1
    assert page1["entries"][0]["note"] == "second"
    assert page1["next_cursor"]

    page2 = read(clients["a"], query(a, page_size=1, cursor=page1["next_cursor"]))
    assert len(page2["entries"]) == 1
    assert page2["entries"][0]["note"] == "first"
    assert page2["next_cursor"] is None

    for params in (query(a), query(a, "workspace")):
        resp = clients["b"].get(URL, params)
        assert resp.status_code == 404


def test_viewer_cannot_read_workspace_history_and_experiment_scope(tenants):
    a, _, clients = tenants
    experiment = ExperimentsTable.objects.create(
        dataset=a["dataset"], name="Scoped experiment", user=a["user"]
    )
    AuditLog.objects.create(
        organization=a["org"],
        actor=None,
        action=AuditAction.EXPERIMENT_RUN_STARTED,
        scope=AuditScope.WORKSPACE,
        target_id=uuid.uuid4(),
        changes={"after": {"run": "#1"}},
        metadata={
            "dataset_id": str(a["dataset"].pk),
            "dataset_name": a["dataset"].name,
            "workspace_id": str(a["workspace"].pk),
            "experiment_id": str(experiment.pk),
            "experiment_name": experiment.name,
            "actor_id": None,
            "actor_name": None,
        },
    )
    exp_body = read(clients["a"], {"scope": f"experiment:{experiment.pk}"})
    assert exp_body["total"] == 1
    assert exp_body["entries"][0]["changes"] == {"after": {"run": "#1"}}
    assert (
        clients["b"].get(URL, {"scope": f"experiment:{experiment.pk}"}).status_code
        == 404
    )

    OrganizationMembership.no_workspace_objects.filter(
        user=a["user"], organization=a["org"]
    ).update(level=1, role="Viewer")
    WorkspaceMembership.no_workspace_objects.filter(
        user=a["user"], workspace=a["workspace"]
    ).update(level=1, role="workspace_viewer")
    a["user"].organization_role = "Viewer"
    a["user"].save(update_fields=["organization_role"])

    assert read(clients["a"], query(a))["total"] == 1
    resp = clients["a"].get(URL, query(a, "workspace"))
    assert resp.status_code == 403
    assert resp.json()["code"] == "permission_denied"
