"""Support sessions read an organization's retention but never change it."""

from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.services.sos_service import start_sos_session
from ee.usage.views import retention_policy
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = pytest.mark.django_db

POLICY = "/usage/retention-policy/"
BODY = {"data_type": "traces", "days": 30}


@pytest.fixture(autouse=True)
def self_hosted(monkeypatch):
    monkeypatch.setattr(retention_policy, "_cloud_retention_active", lambda: False)


@pytest.fixture
def support(user, workspace):
    access = start_sos_session(user, source="retention")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _writes(client):
    return (
        client.patch(POLICY, BODY, format="json"),
        client.post("/usage/v2/retention/update/", BODY, format="json"),
        client.post("/usage/v2/retention/preview/", BODY, format="json"),
    )


@pytest.fixture
def service():
    with (
        patch.object(
            retention_policy, "apply_retention_change", return_value={"saved": True}
        ) as change,
        patch.object(
            retention_policy, "preview_retention_change", return_value={"cost": 0}
        ) as preview,
    ):
        yield change, preview


def test_support_session_cannot_change_retention(support, service):
    for response in _writes(support):
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert response.json()["code"] == "support_session"

    for call in service:
        call.assert_not_called()


def test_support_session_reads_retention(support):
    for url in (POLICY, "/usage/v2/retention/"):
        response = support.get(url)
        assert response.status_code == status.HTTP_200_OK, (url, response.content)


def test_owner_still_changes_retention(user, workspace, service):
    for response in _writes(sign_in(user, workspace=workspace)):
        assert response.status_code == status.HTTP_200_OK, response.content

    change, preview = service
    assert change.call_count == 2
    assert preview.call_count == 1
