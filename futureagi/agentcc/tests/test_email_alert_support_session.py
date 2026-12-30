"""Email alert writes enforce support-session restrictions."""

from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from rest_framework import status

from accounts.models.user import OrgApiKey
from accounts.services.sos_service import start_sos_session
from accounts.tests.test_rbac_regressions import _make_workspace_user
from agentcc.models.email_alert import AgentccEmailAlert
from integrations.services.credentials import CredentialManager
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]

ALERTS_URL = "/agentcc/email-alerts/"


def _payload(name="Checkout errors"):
    return {
        "name": name,
        "recipients": ["ops@example.com"],
        "events": ["error.occurred"],
        "provider": "sendgrid",
        "provider_config": {
            "api_key": "sg.test",
            "from_email": "alerts@example.com",
        },
    }


def _saved_alert(organization, name="Saved alert"):
    return AgentccEmailAlert.no_workspace_objects.create(
        organization=organization,
        name=name,
        recipients=["ops@example.com"],
        events=["error.occurred"],
        provider="sendgrid",
        encrypted_config=CredentialManager.encrypt(
            {"api_key": "sg.saved", "from_email": "alerts@example.com"}
        ),
    )


def _support_client(user, workspace):
    access = start_sos_session(user, source="email-alert-tests")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _role_user(organization, workspace, role):
    if role == "member":
        return _make_workspace_user(
            organization,
            workspace,
            org_role=OrganizationRoles.MEMBER,
            org_level=Level.MEMBER,
            ws_role=OrganizationRoles.WORKSPACE_MEMBER,
            ws_level=Level.WORKSPACE_MEMBER,
            prefix="email-alert-member",
        )
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.ADMIN,
        org_level=Level.ADMIN,
        ws_role=OrganizationRoles.WORKSPACE_ADMIN,
        ws_level=Level.WORKSPACE_ADMIN,
        prefix="email-alert-admin",
    )


@pytest.fixture(autouse=True)
def _alert_environment(settings, monkeypatch):
    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()
    monkeypatch.setattr("tfc.ee_gating.check_ee_can_create", lambda *a, **kw: None)


def _request(client, operation, alert=None):
    if operation == "create":
        return client.post(ALERTS_URL, _payload(), format="json")
    if operation == "update":
        return client.put(
            f"{ALERTS_URL}{alert.id}/",
            _payload(name="Updated alert"),
            format="json",
        )
    if operation == "partial_update":
        return client.patch(
            f"{ALERTS_URL}{alert.id}/", {"name": "Updated alert"}, format="json"
        )
    if operation == "destroy":
        return client.delete(f"{ALERTS_URL}{alert.id}/")
    return client.post(f"{ALERTS_URL}{alert.id}/test/", {}, format="json")


@pytest.mark.parametrize("role", ["member", "admin"])
@pytest.mark.parametrize(
    "operation", ["create", "update", "partial_update", "destroy", "test"]
)
def test_support_session_write_is_refused_without_side_effects(
    organization, workspace, role, operation
):
    actor = _role_user(organization, workspace, role)
    alert = None if operation == "create" else _saved_alert(organization)
    saved_state = (
        None
        if alert is None
        else {
            "name": alert.name,
            "deleted": alert.deleted,
            "encrypted_config": bytes(alert.encrypted_config),
        }
    )

    with patch("agentcc.views.email_alert.send_test_email") as send_test_email:
        response = _request(_support_client(actor, workspace), operation, alert)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == "support_session"
    send_test_email.assert_not_called()
    if alert is None:
        assert not AgentccEmailAlert.no_workspace_objects.filter(
            organization=organization, name="Checkout errors"
        ).exists()
    else:
        alert.refresh_from_db()
        assert {
            "name": alert.name,
            "deleted": alert.deleted,
            "encrypted_config": bytes(alert.encrypted_config),
        } == saved_state


@pytest.mark.parametrize(
    "operation", ["create", "update", "partial_update", "destroy", "test"]
)
def test_signed_in_user_can_write_email_alert(operation, user, workspace):
    alert = None if operation == "create" else _saved_alert(user.organization)
    client = sign_in(user, workspace=workspace)

    with patch(
        "agentcc.views.email_alert.send_test_email", return_value={"success": True}
    ):
        response = _request(client, operation, alert)

    assert response.status_code < 300, response.content
    if operation == "create":
        assert AgentccEmailAlert.no_workspace_objects.filter(
            organization=user.organization, name="Checkout errors"
        ).exists()
    elif operation == "destroy":
        alert.refresh_from_db()
        assert alert.deleted is True
    elif operation in {"update", "partial_update"}:
        alert.refresh_from_db()
        assert alert.name == "Updated alert"


def test_api_key_can_create_email_alert(user, workspace):
    key = OrgApiKey.no_workspace_objects.create(
        name="Email alert API key",
        organization=user.organization,
        workspace=workspace,
        type="user",
        user=user,
        api_key="email-alert-api-key",
        secret_key="email-alert-secret-key",
    )
    client = SignedInClient()
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        HTTP_X_ORGANIZATION_ID=str(user.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )

    response = client.post(ALERTS_URL, _payload(), format="json")

    assert response.status_code < 300, response.content
    assert AgentccEmailAlert.no_workspace_objects.filter(
        organization=user.organization, name="Checkout errors"
    ).exists()


def test_support_session_can_read_email_alerts(organization, workspace):
    actor = _role_user(organization, workspace, "member")
    alert = _saved_alert(organization)
    client = _support_client(actor, workspace)

    listed = client.get(ALERTS_URL)
    retrieved = client.get(f"{ALERTS_URL}{alert.id}/")

    assert listed.status_code == status.HTTP_200_OK, listed.content
    assert retrieved.status_code == status.HTTP_200_OK, retrieved.content
