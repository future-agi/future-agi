"""The audit scopes each kind of API key reads at GET /model-hub/audit/.

A workspace-bound key reads its workspace's dataset, experiment and workspace
history. Organization history is for organization-wide keys and signed-in admins.
"""

from unittest.mock import patch

import pytest

from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from accounts.models.user import OrgApiKey
from accounts.permissions import RefusesWorkspaceBoundKey
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.experiments import ExperimentsTable
from model_hub.tests.dataset_collab_tenants import make_tenant
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [
    pytest.mark.django_db,
    pytest.mark.usefixtures("urlconf_loaded_without_workspace_context"),
]

URL = "/model-hub/audit/"


@pytest.fixture(autouse=True)
def _audit_logs_licensed():
    with patch("model_hub.views.dataset_audit.check_audit_log_entitlement"):
        yield


@pytest.fixture
def tenant():
    """An organization owner with one saved version, one experiment and one
    organization-scope event."""
    tenant = make_tenant("audit-key-scopes")
    tenant["version"] = DatasetVersion.all_objects.create(
        dataset=tenant["dataset"],
        organization=tenant["org"],
        workspace=tenant["workspace"],
        created_by=tenant["user"],
        description="Saved snapshot",
    )
    tenant["experiment"] = ExperimentsTable.objects.create(
        name="audit experiment", dataset=tenant["dataset"], user=tenant["user"]
    )
    tenant["event"] = AuditLog.objects.create(
        organization=tenant["org"],
        actor=tenant["user"],
        action=AuditAction.GATEWAY_KEY_REVOKED,
        scope=AuditScope.ORGANIZATION,
        target_id=tenant["dataset"].pk,
        changes={"status": "revoked"},
    )
    return tenant


def _key_client(tenant, *, key_type="user", workspace_bound=True):
    """A client using a key of the tenant's owner, in the tenant's workspace
    unless ``workspace_bound`` is false."""
    key = OrgApiKey.no_workspace_objects.create(
        name=f"Audit {key_type} key",
        organization=tenant["org"],
        workspace=tenant["workspace"],
        type=key_type,
        user=None if key_type == "system" else tenant["user"],
    )
    if not workspace_bound:
        OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=None)
    client = SignedInClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _read(client, kind, obj):
    return client.get(URL, {"scope": f"{kind}:{obj.pk}"})


def _assert_lists_organization_event(response, tenant):
    assert response.status_code == 200, response.content
    body = response.json()
    assert body["scope"]["kind"] == "organization"
    assert body["scope"]["id"] == str(tenant["org"].pk)
    assert [entry["id"] for entry in body["entries"]] == [f"log:{tenant['event'].pk}"]


def test_organization_scope_answers_a_workspace_bound_key_with_403(tenant):
    response = _read(_key_client(tenant), "organization", tenant["org"])

    assert response.status_code == 403, response.content
    body = response.json()
    assert body["status"] is False
    assert body["code"] == "permission_denied"
    assert body["detail"] == RefusesWorkspaceBoundKey.message
    assert "entries" not in body
    assert str(tenant["event"].pk) not in response.content.decode()


@pytest.mark.parametrize("kind", ["dataset", "experiment", "workspace"])
def test_workspace_bound_key_reads_its_workspace_scopes(tenant, kind):
    response = _read(_key_client(tenant), kind, tenant[kind])

    assert response.status_code == 200, response.content
    body = response.json()
    assert body["scope"]["kind"] == kind
    assert body["scope"]["id"] == str(tenant[kind].pk)
    listed = [entry["id"] for entry in body["entries"]]
    # An experiment lists its runs, and this one has none.
    saved = [] if kind == "experiment" else [f"version:{tenant['version'].pk}"]
    assert listed == saved


def test_key_without_a_workspace_reads_organization_scope(tenant):
    client = _key_client(tenant, workspace_bound=False)

    response = _read(client, "organization", tenant["org"])

    _assert_lists_organization_event(response, tenant)


def test_system_key_reads_organization_scope(tenant):
    # The system key's workspace is a default, not a limit.
    client = _key_client(tenant, key_type="system")

    response = _read(client, "organization", tenant["org"])

    _assert_lists_organization_event(response, tenant)


def test_signed_in_admin_reads_organization_scope(tenant):
    client = sign_in(tenant["user"], workspace=tenant["workspace"])

    response = _read(client, "organization", tenant["org"])

    _assert_lists_organization_event(response, tenant)
