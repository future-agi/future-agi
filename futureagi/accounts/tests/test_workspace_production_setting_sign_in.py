"""Allowing scenarios from production is decided by a person's own sign-in.

An API key, a call made for the user by a connected app, and a session support
started for the user cannot send ``allow_production_scenarios`` on a workspace
update. The whole request is refused, so the fields sent with it are not saved.
An API key can update the other workspace details.
"""

from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace
from accounts.services.sos_service import start_sos_session
from accounts.services.workspace_membership import create_workspace_membership
from accounts.tests._api_key_tenant import add_user, make_key, make_organization
from accounts.utils import resolve_org_role
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.integration, pytest.mark.api, pytest.mark.django_db]

SIGN_IN_CODE = "api_key_not_allowed"
SUPPORT_CODE = "support_session"
STORED_NAME = "Stored name"
STORED_DESCRIPTION = "Stored description"

# What a caller may send with the setting; every one is refused as a whole.
OTHER_FIELDS = [{}, {"display_name": "Renamed", "description": "Rewritten"}]


@pytest.fixture(autouse=True)
def _clear_context():
    yield
    clear_workspace_context()


def _tenant(level=Level.OWNER, *, key_type="user"):
    """A user at ``level`` and a key that acts as them in their workspace."""
    organization = make_organization()
    user = add_user(organization, level=level)
    key = make_key(
        organization,
        user,
        key_type=key_type,
        user=None if key_type == "system" else user,
    )
    return user, key


def _key_client(key):
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _support_client(user, workspace):
    access = start_sos_session(user, source="test")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _store(workspace, *, allowed):
    Workspace.no_workspace_objects.filter(pk=workspace.pk).update(
        display_name=STORED_NAME,
        description=STORED_DESCRIPTION,
        allow_production_scenarios=allowed,
    )


def _stored(workspace):
    clear_workspace_context()
    return Workspace.no_workspace_objects.values_list(
        "display_name", "description", "allow_production_scenarios"
    ).get(pk=workspace.pk)


def _update(client, workspace, body, **options):
    options.setdefault("format", "json")
    return client.put(f"/accounts/workspaces/{workspace.id}/", body, **options)


def _assert_refused(response, code):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == code


@pytest.mark.parametrize("others", OTHER_FIELDS, ids=["alone", "mixed"])
@pytest.mark.parametrize("sent", [True, False])
@pytest.mark.parametrize(
    ("level", "key_type"),
    [
        (Level.OWNER, "user"),
        (Level.ADMIN, "user"),
        (Level.OWNER, "system"),
        (Level.OWNER, "mcp"),
    ],
    ids=["owner-key", "admin-key", "system-key", "mcp-key"],
)
def test_an_api_key_cannot_change_the_setting(level, key_type, sent, others):
    _, key = _tenant(level, key_type=key_type)
    _store(key.workspace, allowed=not sent)

    response = _update(
        _key_client(key),
        key.workspace,
        {**others, "allow_production_scenarios": sent},
    )

    _assert_refused(response, SIGN_IN_CODE)
    assert _stored(key.workspace) == (STORED_NAME, STORED_DESCRIPTION, not sent)


def test_a_key_without_a_workspace_cannot_change_the_setting():
    _, key = _tenant()
    workspace = key.workspace
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=None)
    _store(workspace, allowed=False)

    response = _update(
        _key_client(key), workspace, {"allow_production_scenarios": True}
    )

    _assert_refused(response, SIGN_IN_CODE)
    assert _stored(workspace) == (STORED_NAME, STORED_DESCRIPTION, False)


def test_a_key_is_refused_when_it_sends_the_stored_value():
    _, key = _tenant()
    _store(key.workspace, allowed=True)

    response = _update(
        _key_client(key),
        key.workspace,
        {"display_name": "Renamed", "allow_production_scenarios": True},
    )

    _assert_refused(response, SIGN_IN_CODE)
    assert _stored(key.workspace) == (STORED_NAME, STORED_DESCRIPTION, True)


def test_a_key_cannot_turn_the_setting_off_with_a_form_that_omits_it():
    """A boolean left out of a form body is read as false, so the form changes
    the setting too."""
    _, key = _tenant()
    _store(key.workspace, allowed=True)

    response = _update(
        _key_client(key),
        key.workspace,
        {"display_name": "Renamed"},
        format="multipart",
    )

    _assert_refused(response, SIGN_IN_CODE)
    assert _stored(key.workspace) == (STORED_NAME, STORED_DESCRIPTION, True)


def test_a_call_made_by_a_connected_app_cannot_change_the_setting():
    user, key = _tenant()
    _store(key.workspace, allowed=False)
    # Let in for the user with no token, as a connected app's call is.
    client = APIClient()
    client.force_authenticate(user=user)

    response = _update(client, key.workspace, {"allow_production_scenarios": True})

    _assert_refused(response, SIGN_IN_CODE)
    assert _stored(key.workspace) == (STORED_NAME, STORED_DESCRIPTION, False)


@pytest.mark.parametrize("others", OTHER_FIELDS, ids=["alone", "mixed"])
@pytest.mark.parametrize("sent", [True, False])
def test_a_support_session_cannot_change_the_setting(sent, others):
    user, key = _tenant()
    _store(key.workspace, allowed=not sent)

    response = _update(
        _support_client(user, key.workspace),
        key.workspace,
        {**others, "allow_production_scenarios": sent},
    )

    _assert_refused(response, SUPPORT_CODE)
    assert _stored(key.workspace) == (STORED_NAME, STORED_DESCRIPTION, not sent)


@pytest.mark.parametrize("allowed", [True, False])
@pytest.mark.parametrize(
    ("level", "key_type"),
    [(Level.OWNER, "user"), (Level.ADMIN, "user"), (Level.OWNER, "system")],
    ids=["owner-key", "admin-key", "system-key"],
)
def test_an_api_key_updates_the_other_details(level, key_type, allowed):
    _, key = _tenant(level, key_type=key_type)
    _store(key.workspace, allowed=allowed)

    response = _update(_key_client(key), key.workspace, {"display_name": "Renamed"})

    assert response.status_code == status.HTTP_200_OK, response.content
    assert _stored(key.workspace) == ("Renamed", STORED_DESCRIPTION, allowed)


@pytest.mark.parametrize("changed_to", [True, False])
@pytest.mark.parametrize(
    "body",
    [
        {"display_name": "Renamed"},
        {"description": "Rewritten"},
        {"display_name": "Renamed", "description": "Rewritten"},
    ],
    ids=["name", "description", "name-and-description"],
)
def test_an_api_key_update_keeps_a_setting_changed_meanwhile(body, changed_to):
    """The setting changes once the key's request has read the workspace and is
    yet to save it."""
    _, key = _tenant()
    _store(key.workspace, allowed=not changed_to)

    def change_setting_then_resolve(user, organization):
        Workspace.no_workspace_objects.filter(pk=key.workspace_id).update(
            allow_production_scenarios=changed_to
        )
        return resolve_org_role(user, organization)

    with (
        patch(
            "accounts.views.workspace.resolve_org_role",
            side_effect=change_setting_then_resolve,
        ) as resolve,
        patch.object(
            Workspace, "save", autospec=True, side_effect=Workspace.save
        ) as save,
    ):
        response = _update(_key_client(key), key.workspace, body)

    assert response.status_code == status.HTTP_200_OK, response.content
    resolve.assert_called_once()
    assert _stored(key.workspace) == (
        body.get("display_name", STORED_NAME),
        body.get("description", STORED_DESCRIPTION),
        changed_to,
    )
    save.assert_called_once()
    assert set(save.call_args.kwargs["update_fields"]) == {*body, "updated_at"}


@pytest.mark.parametrize("sent", [True, False])
@pytest.mark.parametrize(
    "level",
    [Level.OWNER, Level.ADMIN, Level.MEMBER],
    ids=["owner", "admin", "workspace-admin"],
)
def test_a_signed_in_admin_changes_the_setting(level, sent):
    user, key = _tenant(level)
    if level == Level.MEMBER:
        create_workspace_membership(
            workspace=key.workspace,
            user=user,
            role=Level.to_ws_role(Level.WORKSPACE_ADMIN),
            level=Level.WORKSPACE_ADMIN,
        )
    _store(key.workspace, allowed=not sent)

    response = _update(
        sign_in(user, workspace=key.workspace),
        key.workspace,
        {"display_name": "Renamed", "allow_production_scenarios": sent},
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["workspace"]["allow_production_scenarios"] is sent
    assert _stored(key.workspace) == ("Renamed", STORED_DESCRIPTION, sent)
