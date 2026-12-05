"""The ``platform_emit`` key sends one workspace's platform spans and nothing else.

The platform sends a provider call to the collector with the key of the call's
project's workspace. The key never calls the API, is never listed to users,
and each workspace of an organisation holds at most one.
"""

import base64
from unittest.mock import MagicMock

import pytest
from django.db import IntegrityError, transaction
from rest_framework import status
from rest_framework.exceptions import AuthenticationFailed

from accounts.authentication import LangfuseBasicAuthentication
from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace

USER_INFO_URL = "/accounts/user-info/"
SECRET_KEYS_URL = "/accounts/key/get_secret_keys/"


def _emit_key(organization, workspace, **extra):
    return OrgApiKey.no_workspace_objects.create(
        name="platform_emit_key",
        organization=organization,
        workspace=workspace,
        type="platform_emit",
        user=None,
        **extra,
    )


def _second_workspace(organization, user):
    return Workspace.objects.create(
        name="Second Workspace",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )


def _basic_request(key):
    encoded = base64.b64encode(f"{key.api_key}:{key.secret_key}".encode()).decode(
        "ascii"
    )
    request = MagicMock(spec=[])
    request.method = "GET"
    request.path = "/api/test/"
    request.headers = {}
    request.GET = {}
    request.META = {"HTTP_AUTHORIZATION": f"Basic {encoded}"}
    return request


@pytest.mark.integration
@pytest.mark.django_db
def test_platform_emit_key_is_refused_by_the_api_key_class(
    api_client, user, organization, workspace
):
    emit = _emit_key(organization, workspace)

    refused = api_client.get(
        USER_INFO_URL,
        HTTP_X_API_KEY=emit.api_key,
        HTTP_X_SECRET_KEY=emit.secret_key,
    )

    assert refused.status_code == status.HTTP_401_UNAUTHORIZED
    assert "platform emit keys cannot call the API" in refused.content.decode()


@pytest.mark.integration
@pytest.mark.django_db
@pytest.mark.parametrize("with_user", [False, True], ids=["no_user", "user_attached"])
def test_platform_emit_key_is_refused_by_langfuse_basic_and_mcp(
    user, organization, workspace, with_user
):
    from mcp_server import mcp_app

    emit = _emit_key(organization, workspace)
    if with_user:
        # The refusal comes from the key's type, not from a missing user.
        emit.user = user
        emit.save(update_fields=["user"])

    with pytest.raises(
        AuthenticationFailed, match="platform emit keys cannot call the API"
    ):
        LangfuseBasicAuthentication().authenticate(_basic_request(emit))
    assert mcp_app._authenticate_and_set_context(emit.api_key, emit.secret_key) is None


@pytest.mark.integration
@pytest.mark.django_db
def test_one_platform_emit_key_per_organisation_and_workspace(
    user, organization, workspace
):
    first = _emit_key(organization, workspace)

    with pytest.raises(IntegrityError), transaction.atomic():
        _emit_key(organization, workspace)

    # Another workspace of the organisation gets its own key.
    other = _emit_key(organization, _second_workspace(organization, user))
    assert other.id != first.id

    # The organisation's system key sits beside them.
    OrgApiKey.no_workspace_objects.create(organization=organization, type="system")

    # A deleted key no longer blocks a new one.
    OrgApiKey.no_workspace_objects.filter(id=first.id).update(deleted=True)
    replacement = _emit_key(organization, workspace)
    assert replacement.id != first.id


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
def test_keys_page_leaves_out_platform_emit_keys(
    auth_client, user, organization, workspace
):
    system = OrgApiKey.objects.create(
        name="listed-system-key",
        organization=organization,
        workspace=workspace,
        type="system",
    )
    # Created last, so it would sort first.
    emit = _emit_key(organization, workspace)

    response = auth_client.get(SECRET_KEYS_URL)

    assert response.status_code == status.HTTP_200_OK
    ids = {row["id"] for row in response.json()["result"]["table"]}
    assert str(system.id) in ids
    assert str(emit.id) not in ids

    by_name = auth_client.get(f"{SECRET_KEYS_URL}?search=platform_emit_key")
    assert by_name.json()["result"]["table"] == []


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
@pytest.mark.parametrize(
    "method,path",
    [
        ("post", "/accounts/key/enable_key/"),
        ("post", "/accounts/key/disable_key/"),
        ("delete", "/accounts/key/delete_secret_key/"),
    ],
    ids=["enable", "disable", "delete"],
)
def test_members_cannot_switch_or_delete_a_platform_emit_key(
    signed_in_client, user, organization, workspace, method, path
):
    # Enabling is tried on a disabled key; the others on an enabled one.
    # Turning a key on needs the user's own sign-in, so all three use it.
    enabled = path != "/accounts/key/enable_key/"
    emit = _emit_key(organization, workspace, enabled=enabled)

    response = getattr(signed_in_client, method)(
        path, {"key_id": str(emit.id)}, format="json"
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    emit.refresh_from_db()
    assert emit.enabled is enabled
    assert emit.deleted is False
