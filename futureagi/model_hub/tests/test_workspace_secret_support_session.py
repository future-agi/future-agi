"""Support sessions cannot change a workspace's secrets or send one anywhere."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.authentication import bearer_is_support_session
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from accounts.tests.test_rbac_regressions import _make_workspace_user
from model_hub.models.api_key import SecretModel
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]

SECRETS_URL = "/model-hub/secrets/"
ENDPOINT_TEST_URL = "/model-hub/r4/endpoints/test/"
STORED_NAME = "Provider key"
STORED_KEY = "stored-provider-key-value"
NEW_KEY = "replacement-provider-key-value"
BEARER_HEADER = {"name": "Authorization", "secret_ref": STORED_NAME, "scheme": "bearer"}

every_write = pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])


@pytest.fixture
def member(organization, workspace):
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="workspace-secret-member",
    )


@pytest.fixture
def secret(organization, workspace):
    return SecretModel.no_workspace_objects.create(
        name=STORED_NAME, organization=organization, workspace=workspace, key=STORED_KEY
    )


@pytest.fixture
def outbound():
    """The transport that would carry the request to the endpoint."""
    answer = SimpleNamespace(status_code=200, content=b'{"ok": true}', headers={})
    with patch(
        "tfc.utils.outbound_destination.request", return_value=answer
    ) as request:
        yield request


def _support_client(user, workspace):
    access = start_sos_session(user, source="test")["access"]
    assert bearer_is_support_session(user, access) is True
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _secret_url(secret):
    return f"{SECRETS_URL}{secret.pk}/"


def _write_secret(client, method, secret):
    if method == "post":
        body = {"name": "Added key", "key": NEW_KEY}
        return client.post(SECRETS_URL, body, format="json")
    if method == "put":
        body = {"name": "Renamed key", "key": NEW_KEY}
        return client.put(_secret_url(secret), body, format="json")
    if method == "patch":
        return client.patch(_secret_url(secret), {"key": NEW_KEY}, format="json")
    return client.delete(_secret_url(secret))


def _test_endpoint(client, headers):
    prepared = {
        "url": "https://public.example.com/hook",
        "method": "POST",
        "headers": headers,
        "body": "{}",
    }
    return client.post(ENDPOINT_TEST_URL, {"prepared_request": prepared}, format="json")


def _stored_rows(workspace):
    rows = SecretModel.no_workspace_objects.filter(workspace=workspace)
    return list(rows.order_by("pk").values())


def _live_keys(workspace):
    """The decrypted key of every secret that is not deleted, by name."""
    rows = SecretModel.no_workspace_objects.filter(workspace=workspace)
    return {row.name: row.actual_key for row in rows if not row.deleted}


def _assert_support_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message


@every_write
def test_support_session_cannot_change_secrets(member, workspace, secret, method):
    rows = _stored_rows(workspace)
    assert [row["id"] for row in rows] == [secret.pk]

    response = _write_secret(_support_client(member, workspace), method, secret)

    _assert_support_refused(response)
    assert _stored_rows(workspace) == rows
    assert _live_keys(workspace) == {STORED_NAME: STORED_KEY}


def test_support_session_reads_only_masked_secrets(member, workspace, secret):
    client = _support_client(member, workspace)

    for url in (SECRETS_URL, _secret_url(secret)):
        response = client.get(url)

        assert response.status_code == status.HTTP_200_OK, response.content
        text = response.content.decode()
        assert str(secret.pk) in text
        assert "masked_key" in text
        assert STORED_KEY not in text


@every_write
def test_signed_in_member_can_change_secrets(member, workspace, secret, method):
    response = _write_secret(sign_in(member, workspace=workspace), method, secret)

    expected_status = {
        "post": status.HTTP_201_CREATED,
        "put": status.HTTP_200_OK,
        "patch": status.HTTP_200_OK,
        "delete": status.HTTP_204_NO_CONTENT,
    }
    expected_keys = {
        "post": {STORED_NAME: STORED_KEY, "Added key": NEW_KEY},
        "put": {"Renamed key": NEW_KEY},
        "patch": {STORED_NAME: NEW_KEY},
        "delete": {},
    }
    assert response.status_code == expected_status[method], response.content
    assert _live_keys(workspace) == expected_keys[method]


@pytest.mark.parametrize(
    "headers", [[BEARER_HEADER], []], ids=["with-secret", "without-secret"]
)
def test_support_session_cannot_test_an_endpoint(
    member, workspace, secret, outbound, headers
):
    response = _test_endpoint(_support_client(member, workspace), headers)

    _assert_support_refused(response)
    outbound.assert_not_called()


def test_signed_in_member_can_test_an_endpoint(member, workspace, secret, outbound):
    client = sign_in(member, workspace=workspace)

    response = _test_endpoint(client, [BEARER_HEADER])

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["response"] == {"ok": True}
    outbound.assert_called_once()
    sent = outbound.call_args.kwargs
    assert sent["url"] == "https://public.example.com/hook"
    assert sent["headers"]["Authorization"] == f"Bearer {STORED_KEY}"
    assert STORED_KEY not in response.content.decode()
