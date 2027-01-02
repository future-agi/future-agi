"""GET /model-hub/audit/ reads durable dataset, experiment, workspace and
organization history and never crosses the caller's tenant."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentRun, ExperimentsTable
from model_hub.models.row_activity import RowActivity
from model_hub.serializers.dataset_audit import (
    SCOPE_ERROR,
    DatasetAuditResponseSerializer,
)
from model_hub.tests.dataset_collab_tenants import make_client, make_tenant
from model_hub.views.dataset_audit import DatasetAuditView
from tfc.middleware.workspace_context import clear_workspace_context

URL = "/model-hub/audit/"


@pytest.fixture(autouse=True)
def _audit_logs_licensed():
    with patch("model_hub.views.dataset_audit.check_audit_log_entitlement"):
        yield


@pytest.fixture
def tenants(db):
    a, b = make_tenant("audit-a"), make_tenant("audit-b")
    clients = {"a": make_client(a), "b": make_client(b)}
    RowActivity.objects.filter(row__dataset__in=[a["dataset"], b["dataset"]]).delete()
    yield a, b, clients
    for client in clients.values():
        client.stop_workspace_injection()
    clear_workspace_context()


def query(tenant, kind="dataset", **extra):
    return {"scope": f"{kind}:{tenant[kind].pk}", **extra}


def version(tenant, description="Saved snapshot"):
    return DatasetVersion.all_objects.create(
        dataset=tenant["dataset"],
        organization=tenant["org"],
        workspace=tenant["workspace"],
        created_by=tenant["user"],
        description=description,
    )


def read(client, params):
    response = client.get(URL, params)
    assert response.status_code == 200, response.content
    return response.json()


def demote_to_viewer(tenant):
    OrganizationMembership.no_workspace_objects.filter(
        user=tenant["user"], organization=tenant["org"]
    ).update(level=1, role="Viewer")
    WorkspaceMembership.no_workspace_objects.filter(
        user=tenant["user"], workspace=tenant["workspace"]
    ).update(level=1, role="workspace_viewer")
    tenant["user"].organization_role = "Viewer"
    tenant["user"].save(update_fields=["organization_role"])


def test_route_and_empty_flat_contract(tenants):
    a, _, clients = tenants
    body = read(clients["a"], query(a))
    assert resolve(URL).func.view_class is DatasetAuditView
    assert DatasetAuditResponseSerializer(data=body).is_valid()
    assert body["entries"] == []
    assert body["next_cursor"] is None
    assert body["total"] == 0
    assert body["page_size"] == 50
    assert body["scope"] == {
        "kind": "dataset",
        "id": str(a["dataset"].pk),
        "name": a["dataset"].name,
    }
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
    assert body["coverage"]["complete"] is False
    assert "dataset.access_changed" in body["coverage"]["unrecorded_actions"]


def test_saved_version_record_is_read_back_with_exact_fields(tenants):
    a, _, clients = tenants
    record = version(a, "Ready for review")
    body = read(clients["a"], query(a))
    assert body["total"] == 1
    [entry] = body["entries"]
    assert entry["id"] == f"version:{record.pk}"
    assert entry["action"] == "dataset.version_saved"
    assert entry["action_label"] == "saved a version"
    assert entry["actor"] == {
        "id": str(a["user"].pk),
        "name": a["user"].name,
        "kind": "user",
    }
    assert entry["target"] == {"kind": "version", "id": str(record.pk), "label": None}
    assert entry["summary"] == "Ready for review"
    assert entry["diff"] == [
        {"field": "description", "before": "—", "after": "Ready for review"}
    ]
    assert entry["source"] == "record"
    assert body["groups"][0]["count"] == 1
    assert body["actors"] == [{"id": str(a["user"].pk), "name": a["user"].name}]


def test_logged_version_replaces_its_record_projection(tenants):
    a, _, clients = tenants
    record = version(a, "First")
    log = AuditLog.objects.create(
        organization=a["org"],
        actor=a["user"],
        action=AuditAction.DATASET_VERSION_SAVED,
        scope=AuditScope.WORKSPACE,
        target_id=record.pk,
        changes={"after": {"description": "First"}},
        metadata={
            "dataset_id": str(a["dataset"].pk),
            "dataset_name": a["dataset"].name,
            "workspace_id": str(a["workspace"].pk),
            "actor_id": str(a["user"].pk),
            "actor_name": a["user"].name,
        },
    )
    body = read(clients["a"], query(a))
    assert body["total"] == 1
    assert body["entries"][0]["id"] == f"log:{log.pk}"
    assert body["entries"][0]["source"] == "log"


def test_other_tenant_and_other_workspace_are_not_found(tenants):
    a, b, clients = tenants
    version(a)
    for params in (
        query(a),
        query(a, "workspace"),
        {"scope": f"organization:{a['org'].pk}"},
    ):
        response = clients["b"].get(URL, params)
        assert response.status_code == 404, params
        assert response.json()["status"] is False
        assert a["dataset"].name not in str(response.content)
    assert read(clients["b"], query(b))["entries"] == []
    other = Workspace.objects.create(
        name="Other audit workspace", organization=a["org"], created_by=a["user"]
    )
    Dataset.no_workspace_objects.filter(pk=a["dataset"].pk).update(workspace=other)
    response = clients["a"].get(URL, query(a))
    assert response.status_code == 404
    assert response.json()["error"] == "Dataset not found"


def test_viewer_reads_dataset_but_not_workspace_or_organization(tenants):
    a, _, clients = tenants
    version(a)
    demote_to_viewer(a)
    assert read(clients["a"], query(a))["total"] == 1
    response = clients["a"].get(URL, query(a, "workspace"))
    assert response.status_code == 403
    assert response.json()["error"] == "Only workspace admins can do this."
    response = clients["a"].get(URL, {"scope": f"organization:{a['org'].pk}"})
    assert response.status_code == 403
    assert response.json()["code"] == "permission_denied"


def test_workspace_scope_lists_dataset_and_member_history(tenants):
    a, _, clients = tenants
    version(a)
    AuditLog.objects.create(
        organization=a["org"],
        actor=a["user"],
        action=AuditAction.WS_MEMBER_ROLE_UPDATED,
        scope=AuditScope.WORKSPACE,
        target_id=a["user"].pk,
        changes={
            "workspace_id": str(a["workspace"].pk),
            "before": {"level": 3},
            "after": {"level": 8, "secret": "x"},
        },
    )
    body = read(clients["a"], query(a, "workspace"))
    assert body["total"] == 2
    assert body["scope"]["kind"] == "workspace"
    member = next(e for e in body["entries"] if e["target"]["kind"] == "user")
    assert member["changes"] == {"before": {"level": 3}, "after": {"level": 8}}
    assert member["diff"] == [{"field": "level", "before": "Member", "after": "Admin"}]
    assert body["groups"][-1]["key"] == "members"


@pytest.mark.parametrize(
    ("action", "stored", "diff"),
    [
        pytest.param(
            # WorkspaceMemberRoleUpdateAPIView, the Members page.
            AuditAction.WS_MEMBER_ROLE_UPDATED,
            {"ws_level": {"old": 1, "new": 3}},
            [("level", "Viewer", "Member")],
            id="role-changed-on-members-page",
        ),
        pytest.param(
            # accounts/views/workspace.py, adding someone who is a member already.
            AuditAction.WS_MEMBER_ROLE_UPDATED,
            {
                "role": {"old": "workspace_viewer", "new": "workspace_admin"},
                "level": {"old": None, "new": 8},
            },
            [
                ("level", "—", "Admin"),
                ("role", "workspace_viewer", "workspace_admin"),
            ],
            id="role-changed-by-adding-again",
        ),
        pytest.param(
            AuditAction.WS_MEMBER_ADDED,
            {"role": "workspace_member", "level": 3},
            [("level", "—", "Member"), ("role", "—", "workspace_member")],
            id="added",
        ),
        pytest.param(
            # accounts/views/workspace_management.py stores no level.
            AuditAction.WS_MEMBER_ADDED,
            {"role": "workspace_member"},
            [("role", "—", "workspace_member")],
            id="added-without-level",
        ),
        pytest.param(
            # accounts/signals/membership_signals.py: the access that was taken.
            AuditAction.MEMBER_REMOVED,
            {"role": "workspace_member", "level": 3},
            [("level", "Member", "—"), ("role", "workspace_member", "—")],
            id="removed",
        ),
        pytest.param(AuditAction.WS_MEMBER_REMOVED, {}, [], id="removed-id-only"),
    ],
)
def test_workspace_scope_names_the_access_of_every_stored_member_shape(
    tenants, action, stored, diff
):
    """The shapes v1.68.0 and this release store beside the workspace id."""
    a, _, clients = tenants
    AuditLog.objects.create(
        organization=a["org"],
        actor=a["user"],
        action=action,
        scope=AuditScope.WORKSPACE,
        target_id=a["user"].pk,
        changes={"workspace_id": str(a["workspace"].pk), **stored},
    )
    [entry] = read(clients["a"], query(a, "workspace", action=action))["entries"]
    assert [(d["field"], d["before"], d["after"]) for d in entry["diff"]] == diff


def test_organization_scope_shows_gateway_key_history_to_admins(tenants):
    a, b, clients = tenants
    AuditLog.objects.create(
        organization=a["org"],
        actor=a["user"],
        action=AuditAction.GATEWAY_KEY_REVOKED,
        scope=AuditScope.ORGANIZATION,
        target_id=a["dataset"].pk,
        changes={"status": "revoked"},
    )
    AuditLog.objects.create(
        organization=b["org"],
        actor=b["user"],
        action=AuditAction.GATEWAY_KEY_CREATED,
        scope=AuditScope.ORGANIZATION,
        target_id=b["dataset"].pk,
        changes={"name": "other tenant key"},
    )
    body = read(clients["a"], {"scope": f"organization:{a['org'].pk}"})
    assert body["total"] == 1
    [entry] = body["entries"]
    assert entry["action"] == "gateway_api_key.revoked"
    assert entry["action_label"] == "revoked a gateway key"
    assert entry["changes"] == {"after": {"status": "revoked"}}
    assert [g["key"] for g in body["groups"]] == ["gateway"]
    assert "other tenant key" not in str(body)


def test_row_delete_and_run_start_records_are_listed(tenants):
    a, _, clients = tenants
    RowActivity.objects.create(
        row=a["rows"][0],
        subject="row",
        action="delete",
        actor_id=str(a["user"].pk),
        actor=a["user"].name,
    )
    experiment = ExperimentsTable.objects.create(
        name="audit experiment", dataset=a["dataset"], user=a["user"]
    )
    run = ExperimentRun.all_objects.create(
        experiment=experiment,
        dataset_version=version(a),
        started_at=timezone.now(),
        ordinal=1,
    )
    body = read(clients["a"], query(a, action="dataset.rows_deleted"))
    assert body["total"] == 1
    assert body["entries"][0]["target"]["id"] == str(a["rows"][0].pk)
    assert body["entries"][0]["actor"]["name"] == a["user"].name
    runs = read(clients["a"], {"scope": f"experiment:{experiment.pk}"})
    assert runs["total"] == 1
    assert runs["entries"][0]["target"] == {
        "kind": "run",
        "id": str(run.pk),
        "label": "#1",
    }
    assert runs["entries"][0]["actor"] is None
    assert runs["scope"]["kind"] == "experiment"


def test_pages_are_stable_and_cursor_is_bound_to_filters(tenants):
    a, _, clients = tenants
    now = timezone.now()
    for index in range(5):
        record = version(a, f"v{index}")
        DatasetVersion.all_objects.filter(pk=record.pk).update(
            created_at=now - timedelta(minutes=index)
        )
    first = read(clients["a"], query(a, page_size=2))
    assert first["total"] == 5 and first["next_cursor"]
    version(a, "arrived later")
    seen = [e["summary"] for e in first["entries"]]
    cursor = first["next_cursor"]
    while cursor:
        page = read(clients["a"], query(a, page_size=2, cursor=cursor))
        seen.extend(e["summary"] for e in page["entries"])
        cursor = page["next_cursor"]
    assert seen == ["v0", "v1", "v2", "v3", "v4"]
    response = clients["a"].get(
        URL, query(a, page_size=2, cursor=first["next_cursor"], action="x")
    )
    assert response.status_code == 400
    assert response.json()["status"] is False


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"scope": "dataset"},
        {"scope": "project:123"},
        {"page_size": 0},
        {"page_size": 201},
        {"since": "not-a-date"},
        {"since": "2026-12-02T00:00:00Z", "until": "2026-12-01T00:00:00Z"},
    ],
)
def test_invalid_query_is_refused(tenants, params):
    a, _, clients = tenants
    if "scope" not in params and params:
        params = {**query(a), **params}
    response = clients["a"].get(URL, params)
    assert response.status_code == 400, response.content
    if "scope" not in params or params["scope"] in ("dataset", "project:123"):
        assert response.json()["error"] == SCOPE_ERROR


def test_endpoint_is_read_only_and_requires_authentication(tenants):
    a, _, clients = tenants
    assert APIClient().get(URL, query(a)).status_code in (401, 403)
    assert clients["a"].post(URL, query(a), format="json").status_code == 405
    response = clients["a"].get(URL, {"scope": "dataset:not-a-uuid"})
    assert response.status_code == 404
