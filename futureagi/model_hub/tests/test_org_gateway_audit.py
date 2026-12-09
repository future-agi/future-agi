"""Org-scope gateway key audit events are readable by org Owner/Admin only."""

import uuid

import pytest
from django.db import transaction

from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from accounts.models.organization_membership import OrganizationMembership
from agentcc.models import AgentccAPIKey
from agentcc.services.key_audit import record_key_event
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.tests.test_dsx_l1_dataset_list_tenancy import _client, _tenant
from tfc.middleware.workspace_context import clear_workspace_context

URL = "/model-hub/audit/"
SCOPE_ERROR = "Give a scope: dataset:<id>, experiment:<id> or workspace:<id>."


@pytest.fixture
def tenants(db):
    a, b = _tenant("gw-a"), _tenant("gw-b")
    clients = {"a": _client(a), "b": _client(b)}
    yield a, b, clients
    for client in clients.values():
        client.stop_workspace_injection()
    clear_workspace_context()


def _key(tenant, label):
    return AgentccAPIKey.no_workspace_objects.create(
        organization=tenant["org"],
        user=tenant["user"],
        gateway_key_id=f"gw-{label}-{uuid.uuid4().hex[:8]}",
        name=f"key {label}",
    )


def _lifecycle(tenant):
    with transaction.atomic():
        old = _key(tenant, "old")
        record_key_event(old, tenant["user"], AuditAction.GATEWAY_KEY_CREATED)
    with transaction.atomic():
        new = _key(tenant, "new")
        record_key_event(
            new, tenant["user"], AuditAction.GATEWAY_KEY_ROTATED, previous_key=old
        )
    return old, new


def _scope(tenant):
    return {"scope": f"organization:{tenant['org'].pk}"}


def test_org_admin_reads_created_and_rotated_key_events(tenants):
    a, _, clients = tenants
    old, new = _lifecycle(a)
    response = clients["a"].get(URL, _scope(a))
    assert response.status_code == 200, response.content
    body = response.json()
    assert body["scope"]["kind"] == "organization"
    assert body["scope"]["id"] == str(a["org"].pk)
    assert body["total"] == 2
    by_action = {entry["action"]: entry for entry in body["entries"]}
    assert set(by_action) == {"gateway_key.created", "gateway_key.rotated"}
    rotated = by_action["gateway_key.rotated"]
    assert rotated["changes"] == {
        "old_key_id": str(old.pk),
        "new_key_id": str(new.pk),
    }
    assert rotated["target"]["kind"] == "gateway_key"
    assert rotated["target"]["id"] == str(new.pk)
    assert by_action["gateway_key.created"]["target"]["id"] == str(old.pk)
    for entry in body["entries"]:
        assert "metadata" not in entry
        assert "replacement_created" not in str(entry)


def test_other_org_rows_and_actions_are_not_listed(tenants):
    a, b, clients = tenants
    _lifecycle(b)
    AuditLog.no_workspace_objects.create(
        organization_id=a["org"].pk,
        actor_id=a["user"].pk,
        action=AuditAction.MEMBER_INVITED,
        scope=AuditScope.ORGANIZATION,
        target_id=uuid.uuid4(),
        changes={"email": "x@example.com"},
        metadata={},
    )
    response = clients["a"].get(URL, _scope(a))
    assert response.status_code == 200, response.content
    assert response.json()["entries"] == []


def test_member_gets_403(tenants):
    a, _, clients = tenants
    _lifecycle(a)
    OrganizationMembership.no_workspace_objects.filter(
        user=a["user"], organization=a["org"]
    ).update(level=3, role="Member")
    response = clients["a"].get(URL, _scope(a))
    assert response.status_code == 403
    assert response.json()["code"] == "permission_denied"


def test_another_orgs_id_is_not_found(tenants):
    a, b, clients = tenants
    _lifecycle(b)
    response = clients["a"].get(URL, _scope(b))
    assert response.status_code == 404


def test_dataset_scope_response_is_unchanged(tenants):
    a, _, clients = tenants
    _lifecycle(a)
    DatasetVersion.objects.create(
        dataset=a["dataset"], created_by=a["user"], description="Snap"
    )
    response = clients["a"].get(URL, {"scope": f"dataset:{a['dataset'].pk}"})
    assert response.status_code == 200, response.content
    body = response.json()
    assert body["total"] == 1
    assert [e["action"] for e in body["entries"]] == ["dataset.version_saved"]
    assert body["scope"]["kind"] == "dataset"


def test_unknown_kind_keeps_scope_error(tenants):
    a, _, clients = tenants
    response = clients["a"].get(URL, {"scope": f"team:{a['org'].pk}"})
    assert response.status_code == 400
    assert response.json()["error"] == SCOPE_ERROR
