"""SIEM management and config history use the caller's organization scope."""

from unittest.mock import patch

import pytest

from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace
from accounts.services.workspace_membership import create_workspace_membership
from accounts.tests._api_key_tenant import add_user, make_key, make_organization
from agentcc.models import AgentccOrgConfig, AgentccSIEMDelivery, AgentccSIEMDestination
from agentcc.services.org_config_history import (
    record_activation,
    record_guardrail_change,
)
from tfc.constants.levels import Level
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]

DESTINATIONS = "/agentcc/siem/destinations/"
CONNECTION = f"{DESTINATIONS}test-connection/"
HOST = "https://collector.example.com:8443"
WEBHOOK = {
    "name": "Audit export",
    "kind": "webhook",
    "url": f"{HOST}/receive/audit",
    "streams": ["audit_events"],
}
PROBE = {"url": f"{HOST}/services/collector/event", "token": "synthetic"}


@pytest.fixture(params=[Level.OWNER, Level.ADMIN], ids=["owner", "admin"])
def admin_key(request, settings):
    settings.AGENTCC_SIEM_EXPORT_ENABLED = True
    org = make_organization()
    admin = add_user(org, level=request.param)
    return make_key(org, admin, key_type="user", user=admin)


def _key_client(key):
    client = SignedInClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _assert_destination_reads(client, destination, *, can_manage):
    listed = client.get(DESTINATIONS)
    detail = client.get(f"{DESTINATIONS}{destination.pk}/")
    assert (listed.status_code, detail.status_code) == (200, 200)
    result = listed.json()["result"]
    assert result["can_manage"] is can_manage
    expected = WEBHOOK["url"] if can_manage else HOST
    assert [row["url"] for row in result["destinations"]] == [expected]
    assert detail.json()["result"]["url"] == expected


def _assert_history(client, author, *, with_names, workspace=None):
    org = author.organization
    version = AgentccOrgConfig.no_workspace_objects.create(
        organization=org, workspace=workspace, created_by=author
    )
    record_activation(org, author, before=None, after=version)
    record_guardrail_change(org, author, version)

    response = client.get("/agentcc/org-configs/")
    assert response.status_code == 200, response.content
    (row,) = response.json()["result"]
    assert row["created_by"] == str(author.pk)
    expected = author.name if with_names else None
    assert row["created_by_name"] == expected
    assert row["last_activation"]["by"] == expected
    assert row["last_guardrail_change"]["by"] == expected


@pytest.mark.parametrize("default", [True, False], ids=["default", "second"])
def test_workspace_key_reads_without_paths_or_names(admin_key, default):
    org = admin_key.organization
    # The default workspace also lists organization versions with no workspace.
    workspace = None
    if not default:
        workspace = Workspace.no_workspace_objects.create(
            organization=org, name="Second", created_by=admin_key.user
        )
        admin_key.workspace = workspace
        admin_key.save(update_fields=["workspace"])
    assert admin_key.workspace.is_default is default
    client = _key_client(admin_key)
    destination = AgentccSIEMDestination.objects.create(organization=org, **WEBHOOK)
    _assert_destination_reads(client, destination, can_manage=False)
    _assert_history(client, admin_key.user, with_names=False, workspace=workspace)


def test_workspace_key_cannot_manage_destinations_or_deliveries(admin_key):
    org = admin_key.organization
    client = _key_client(admin_key)
    destination = AgentccSIEMDestination.objects.create(organization=org, **WEBHOOK)
    delivery = AgentccSIEMDelivery.objects.create(
        organization=org,
        destination=destination,
        stream="audit_events",
        status=AgentccSIEMDelivery.Status.DEAD_LETTER,
    )
    detail = f"{DESTINATIONS}{destination.pk}/"
    deliveries = "/agentcc/siem/deliveries/"
    actions = f"{deliveries}{delivery.pk}/"
    listed = client.get(deliveries)
    assert listed.status_code == 200, listed.content
    assert listed.json()["result"]["deliveries"][0]["id"] == str(delivery.pk)

    with (
        patch("agentcc.services.siem_transport.check_destination_url") as check,
        patch("agentcc.views.siem.test_connection") as probe,
    ):
        create = client.post(DESTINATIONS, {**WEBHOOK, "name": "New"}, format="json")
        assert create.status_code == 403
        assert client.post(CONNECTION, PROBE, format="json").status_code == 403
        check.assert_not_called()
        probe.assert_not_called()
    assert client.patch(detail, {"name": "Edited"}, format="json").status_code == 403
    assert client.post(f"{detail}rotate-secret/", {}, format="json").status_code == 403
    for action in ("retry", "discard"):
        assert client.post(f"{actions}{action}/", {}, format="json").status_code == 403
    assert client.delete(detail).status_code == 403

    destination.refresh_from_db()
    delivery.refresh_from_db()
    assert AgentccSIEMDestination.objects.filter(organization=org).count() == 1
    assert destination.name == WEBHOOK["name"]
    assert destination.encrypted_secret is None
    assert delivery.status == AgentccSIEMDelivery.Status.DEAD_LETTER


@pytest.mark.parametrize("credential", ["session", "unbound", "system"])
def test_organization_admin_manages_export_and_reads_names(admin_key, credential):
    admin = admin_key.user
    if credential == "session":
        client = sign_in(admin, workspace=admin_key.workspace)
    elif credential == "system":
        key = OrgApiKey.no_workspace_objects.create(
            organization=admin_key.organization,
            workspace=admin_key.workspace,
            type="system",
        )
        client = _key_client(key)
    else:
        OrgApiKey.no_workspace_objects.filter(pk=admin_key.pk).update(workspace=None)
        admin_key.refresh_from_db()
        assert admin_key.workspace_id is None
        client = _key_client(admin_key)

    with patch("agentcc.services.siem_transport.check_destination_url"):
        created = client.post(DESTINATIONS, WEBHOOK, format="json")
    assert created.status_code == 201, created.content
    destination = AgentccSIEMDestination.objects.get(pk=created.json()["result"]["id"])
    _assert_destination_reads(client, destination, can_manage=True)
    _assert_history(client, admin, with_names=True)

    with patch(
        "agentcc.views.siem.test_connection",
        return_value={"connected": True, "message": "OK"},
    ) as probe:
        assert client.post(CONNECTION, PROBE, format="json").status_code == 200
        probe.assert_called_once_with(PROBE)
    detail = f"{DESTINATIONS}{destination.pk}/"
    assert client.patch(detail, {"name": "Edited"}, format="json").status_code == 200
    rotated = client.post(f"{detail}rotate-secret/", {}, format="json")
    assert rotated.status_code == 200
    assert rotated.json()["result"]["signing_secret"]
    assert client.delete(detail).status_code == 200


@pytest.mark.parametrize("level", [Level.MEMBER, Level.VIEWER])
def test_non_admin_session_keeps_read_only_access(level, settings):
    settings.AGENTCC_SIEM_EXPORT_ENABLED = True
    org = make_organization()
    admin = add_user(org, level=Level.ADMIN)
    workspace = Workspace.no_workspace_objects.create(
        organization=org, name="Default", is_default=True, created_by=admin
    )
    reader = add_user(org, level=level)
    create_workspace_membership(
        user=reader, workspace=workspace, role=Level.to_ws_role(level), level=level
    )
    client = sign_in(reader, workspace=workspace)
    destination = AgentccSIEMDestination.objects.create(organization=org, **WEBHOOK)
    _assert_destination_reads(client, destination, can_manage=False)
    _assert_history(client, admin, with_names=False)
    assert client.delete(f"{DESTINATIONS}{destination.pk}/").status_code == 403
