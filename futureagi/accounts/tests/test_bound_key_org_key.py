"""Only organization-wide callers read the organization key with an API key."""

from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.models.workspace import Workspace
from accounts.services.workspace_membership import create_workspace_membership
from accounts.tests._api_key_tenant import add_user, make_key, make_organization
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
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


def _mint(client, name, **data):
    data = {"key_name": name, **data}
    response = client.post("/accounts/key/generate_secret_key/", data, format="json")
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


def test_an_expiring_key_cannot_read_an_existing_system_key():
    key = _admin_key()
    expiry = timezone.now() + timedelta(hours=2)
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(
        workspace=None, expires_at=expiry
    )
    OrgApiKey.no_workspace_objects.create(
        name="Synthetic system key",
        organization=key.organization,
        type="system",
    )
    key.refresh_from_db()

    response = _read_organization_key(key)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert response.data["code"] == "expiring_api_key_system_key_forbidden"


def test_an_expiring_key_cannot_create_an_organization_system_key():
    key = _admin_key()
    expiry = timezone.now() + timedelta(hours=2)
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(
        workspace=None, expires_at=expiry
    )
    key.refresh_from_db()

    response = _read_organization_key(key)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert response.data["code"] == "expiring_api_key_system_key_forbidden"
    assert not OrgApiKey.no_workspace_objects.filter(
        organization=key.organization, type="system"
    ).exists()


def test_a_session_mints_a_user_key_in_its_selected_workspace(auth_client, workspace):
    minted = _mint(auth_client, "minted-by-session")

    assert minted.workspace_id == workspace.id
    assert minted.expires_at is None
    response = _read_organization_key(minted)
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data


def test_a_workspace_member_mints_and_manages_a_key_in_a_non_default_workspace():
    from conftest import WorkspaceAwareAPIClient

    organization = make_organization()
    owner = add_user(organization, level=Level.OWNER)
    Workspace.no_workspace_objects.create(
        name="Synthetic Default Workspace",
        organization=organization,
        created_by=owner,
        is_active=True,
        is_default=True,
    )
    team = Workspace.no_workspace_objects.create(
        name="Synthetic Team Workspace",
        organization=organization,
        created_by=owner,
        is_active=True,
        is_default=False,
    )
    member = add_user(organization, level=Level.MEMBER)
    create_workspace_membership(
        workspace=team, user=member, role=OrganizationRoles.WORKSPACE_MEMBER
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=member)
    client.set_workspace(team)
    try:
        minted = _mint(client, "minted-in-team-workspace")

        assert minted.workspace_id == team.id
        listed = client.get("/accounts/key/get_secret_keys/")
        assert listed.status_code == status.HTTP_200_OK, listed.data
        assert str(minted.id) in str(listed.data)
        disabled = client.post(
            "/accounts/key/disable_key/", {"key_id": str(minted.id)}, format="json"
        )
        assert disabled.status_code == status.HTTP_200_OK, disabled.data
    finally:
        client.stop_workspace_injection()


def test_an_expiring_key_mints_a_key_with_the_same_expiry_when_omitted():
    key = _admin_key()
    expiry = timezone.now() + timedelta(hours=2)
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(expires_at=expiry)
    key.refresh_from_db()

    minted = _mint(_key_client(key), "minted-with-inherited-expiry")

    assert minted.expires_at == expiry


def test_an_expiring_key_mints_a_key_with_the_same_explicit_expiry():
    key = _admin_key()
    expiry = timezone.now() + timedelta(hours=2)
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(expires_at=expiry)
    key.refresh_from_db()

    minted = _mint(
        _key_client(key),
        "minted-with-explicit-equal-expiry",
        expires_at=expiry.isoformat(),
    )

    assert minted.expires_at == expiry


def test_an_expiring_key_mints_a_key_with_a_shorter_expiry():
    key = _admin_key()
    caller_expiry = timezone.now() + timedelta(hours=2)
    requested_expiry = timezone.now() + timedelta(hours=1)
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(expires_at=caller_expiry)

    minted = _mint(
        _key_client(key),
        "minted-with-shorter-expiry",
        expires_at=requested_expiry.isoformat(),
    )

    assert minted.expires_at == requested_expiry


def test_an_expiring_key_mints_a_key_with_null_expiry_at_its_own_expiry():
    key = _admin_key()
    expiry = timezone.now() + timedelta(hours=2)
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(expires_at=expiry)
    key.refresh_from_db()

    minted = _mint(_key_client(key), "minted-with-null-expiry", expires_at=None)

    assert minted.expires_at == expiry


def test_an_expiring_key_cannot_mint_a_key_with_a_longer_expiry():
    key = _admin_key()
    caller_expiry = timezone.now() + timedelta(hours=1)
    requested_expiry = timezone.now() + timedelta(hours=2)
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(expires_at=caller_expiry)

    response = _key_client(key).post(
        "/accounts/key/generate_secret_key/",
        {
            "key_name": "rejected-longer-expiry",
            "expires_at": requested_expiry.isoformat(),
        },
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "expires_at" in response.data["details"]
    assert not OrgApiKey.no_workspace_objects.filter(
        name="rejected-longer-expiry"
    ).exists()


def test_a_non_expiring_key_mints_a_non_expiring_key():
    key = _admin_key()

    minted = _mint(_key_client(key), "minted-without-expiry")

    assert minted.expires_at is None
