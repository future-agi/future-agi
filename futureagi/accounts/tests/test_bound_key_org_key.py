"""Only organization-wide callers read the organization key with an API key."""

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.tests._api_key_tenant import add_user, make_key, make_organization
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

ORGANIZATION_KEY = "/accounts/keys/"


@pytest.fixture(autouse=True)
def _clear_context():
    clear_workspace_context()
    yield
    clear_workspace_context()


@pytest.fixture(autouse=True)
def _no_product_events(monkeypatch):
    # An X-Api-Key read records a product event; no analytics call in tests.
    monkeypatch.setattr("accounts.views.keys.get_mixpanel_properties", lambda **_: {})
    monkeypatch.setattr("accounts.views.keys.track_mixpanel_event", lambda *_: None)


def _read_organization_key(key):
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client.get(ORGANIZATION_KEY)


def _admin_key(key_type="user"):
    """An organization Admin's key, bound to a workspace of the organization."""
    organization = make_organization()
    admin = add_user(organization, level=Level.ADMIN)
    user = None if key_type == "system" else admin
    return make_key(organization, admin, key_type=key_type, user=user)


def test_a_workspace_bound_key_cannot_read_the_organization_key():
    key = _admin_key()
    assert key.workspace_id is not None

    response = _read_organization_key(key)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert response.data["detail"] == "This API key can act only in its own workspace."
    assert "secret_key" not in str(response.data)
    assert not OrgApiKey.no_workspace_objects.filter(
        organization_id=key.organization_id, type="system"
    ).exists()


def test_a_key_without_a_workspace_reads_the_organization_key():
    key = _admin_key()
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=None)

    response = _read_organization_key(key)

    assert response.status_code == status.HTTP_200_OK, response.data
    assert "*" not in response.data["data"]["secret_key"]


def test_the_system_key_reads_the_organization_key():
    key = _admin_key(key_type="system")
    assert key.workspace_id is not None

    response = _read_organization_key(key)

    assert response.status_code == status.HTTP_200_OK, response.data


def test_a_signed_in_admin_reads_the_organization_key():
    organization = make_organization()
    admin = add_user(organization, level=Level.ADMIN)
    client = APIClient()
    client.force_authenticate(user=admin)

    response = client.get(ORGANIZATION_KEY)

    assert response.status_code == status.HTTP_200_OK, response.data


def _mint(client, name):
    response = client.post(
        "/accounts/key/generate_secret_key/", {"key_name": name}, format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    return OrgApiKey.no_workspace_objects.get(name=name)


def _key_client(key):
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def test_a_key_minted_with_a_workspace_bound_key_is_bound_to_that_workspace():
    key = _admin_key()

    minted = _mint(_key_client(key), "minted-by-bound-key")

    assert minted.workspace_id == key.workspace_id
    response = _read_organization_key(minted)
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data


def test_a_key_minted_without_a_workspace_bound_caller_is_not_bound():
    key = _admin_key()
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=None)

    minted = _mint(_key_client(key), "minted-by-unbound-key")

    assert minted.workspace_id is None
    assert _read_organization_key(minted).status_code == status.HTTP_200_OK


def test_a_session_with_a_selected_workspace_mints_an_unbound_user_key(auth_client):
    minted = _mint(auth_client, "minted-by-session")

    assert minted.workspace_id is None
    assert _read_organization_key(minted).status_code == status.HTTP_200_OK
