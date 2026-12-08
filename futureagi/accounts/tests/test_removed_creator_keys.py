"""A removed member's own API keys keep working inside the key's workspace only.

A removed member keeps an active account and a preserved membership of the key's
organization: inactive and not deleted. Their user keys act at that membership's
level, capped at Member, only in the workspace taken from the key. Member,
invite, API key, workspace and organization management stay closed to them, and
no request creates or reactivates a membership row. System keys keep their own
rule.
"""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.authentication import WORKSPACE_WRITE_DENIED
from accounts.models.organization import Organization
from accounts.models.organization_invite import OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.permissions import KEY_ACTING_CLOSED
from accounts.services.api_key_user import (
    BOUND_KEY_WORKSPACE_UNAVAILABLE,
    INVALID_API_KEY_MESSAGE,
)
from accounts.services.key_acting import (
    KEY_SELECTOR_DENIED,
    KeyActing,
    clear_key_acting,
    get_key_acting,
    reset_key_acting,
    set_key_acting,
)
from accounts.tests._api_key_tenant import SYSTEM_KEY_CASES, system_key_tenant
from accounts.tests.test_rbac_regressions import _jwt_client, _make_workspace_user
from model_hub.models.develop_dataset import Dataset
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

CREATE_DATASET = "/model-hub/develops/create-empty-dataset/"
LIST_DATASETS = "/model-hub/develops/get-datasets/"
SECRET_KEYS = "/accounts/key/get_secret_keys/"
USER_INFO = "/accounts/user-info/"
NOT_A_MEMBER = "You're not a member of this organization."
KEY_ACTING_MIDDLEWARE = "tfc.middleware.key_acting.KeyActingMiddleware"


@pytest.fixture(autouse=True)
def _key_acting_middleware(settings):
    """Requests run through the middleware that clears the acting level, first,
    as in the deployed middleware list."""
    settings.MIDDLEWARE = [
        KEY_ACTING_MIDDLEWARE,
        *(name for name in settings.MIDDLEWARE if name != KEY_ACTING_MIDDLEWARE),
    ]


@pytest.fixture(autouse=True)
def _fresh_context():
    yield
    clear_key_acting()
    clear_workspace_context()


def _send(client, method, path, data=None, **headers):
    """Send one request with no workspace context left from an earlier one."""
    clear_workspace_context()
    if data is None:
        return getattr(client, method)(path, **headers)
    return getattr(client, method)(path, data, format="json", **headers)


def _key_client(key):
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _session(user, organization, workspace):
    """A signed-in session of ``user``, through the real sign-in endpoint."""
    clear_workspace_context()
    return _jwt_client(user, organization, workspace)


def _workspace(organization, created_by, name):
    """A non-default workspace of ``organization``."""
    clear_workspace_context()
    return Workspace.no_workspace_objects.create(
        name=name,
        organization=organization,
        created_by=created_by,
        is_active=True,
        is_default=False,
    )


def _member(organization, workspace, *, level=Level.MEMBER, prefix="removed"):
    """An active user holding ``level``, with a matching role in ``workspace``."""
    ws_level = Level.get_default_ws_level(level)
    return _make_workspace_user(
        organization,
        workspace,
        org_role=Level.LEVEL_TO_ORG_STRING[level],
        org_level=level,
        ws_role=Level.to_ws_role(ws_level),
        ws_level=ws_level,
        prefix=prefix,
    )


def _key(organization, user, workspace=None):
    """A user key of ``user``, bound to ``workspace`` or, without one, unbound."""
    clear_workspace_context()
    key = OrgApiKey.no_workspace_objects.create(
        name=f"Member key {uuid4().hex[:8]}",
        organization=organization,
        workspace=workspace,
        type="user",
        user=user,
    )
    if workspace is None:
        OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=None)
        key.refresh_from_db()
    return key


def _remove(user, organization):
    """Remove ``user`` from ``organization`` as removal does: rows kept, all off."""
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(is_active=False)
    WorkspaceMembership.no_workspace_objects.filter(
        user=user, workspace__organization=organization
    ).update(is_active=False)


def _memberships(user):
    """Every membership row of ``user`` as stored, deleted rows included."""
    fields = ("pk", "is_active", "deleted", "level", "role")
    organization_rows = OrganizationMembership._base_manager.filter(user=user)
    workspace_rows = WorkspaceMembership._base_manager.filter(user=user)
    return (
        list(organization_rows.order_by("pk").values_list(*fields)),
        list(workspace_rows.order_by("pk").values_list(*fields)),
    )


def _owner_elsewhere(user):
    """Another organization ``user`` owns, and its default workspace."""
    clear_workspace_context()
    other = Organization.objects.create(name=f"Other org {uuid4().hex[:8]}")
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=other,
        role=Level.LEVEL_TO_ORG_STRING[Level.OWNER],
        level=Level.OWNER,
        is_active=True,
    )
    workspace = Workspace.no_workspace_objects.create(
        name="Other default",
        organization=other,
        created_by=user,
        is_active=True,
        is_default=True,
    )
    return other, workspace


def _dataset(organization, workspace, name):
    clear_workspace_context()
    return Dataset.no_workspace_objects.create(
        name=name, organization=organization, workspace=workspace
    )


def _create_dataset(client, name, **headers):
    body = {"new_dataset_name": name}
    return _send(client, "post", CREATE_DATASET, body, **headers)


def _dataset_names(response):
    return {row["name"] for row in response.data["result"]["datasets"]}


def _written(name):
    return Dataset.no_workspace_objects.filter(name=name).exists()


def _management_rows(organization):
    """API key and invite rows of ``organization``, deleted ones included."""
    return (
        OrgApiKey._base_manager.filter(organization=organization).count(),
        OrganizationInvite._base_manager.filter(organization=organization).count(),
    )


def test_a_removed_members_key_writes_in_the_key_workspace(organization, user):
    own = _workspace(organization, user, "Key workspace")
    member = _member(organization, own)
    key = _key(organization, member, own)
    _remove(member, organization)
    before = _memberships(member)

    response = _create_dataset(_key_client(key), "Written with the key")

    assert response.status_code == status.HTTP_200_OK, response.data
    dataset_id = response.data["result"]["dataset_id"]
    dataset = Dataset.no_workspace_objects.get(id=dataset_id)
    assert dataset.workspace_id == own.id
    assert dataset.organization_id == organization.id
    assert _memberships(member) == before


def test_a_removed_members_key_reads_the_key_workspace_only(organization, user):
    own = _workspace(organization, user, "Key workspace")
    member = _member(organization, own)
    key = _key(organization, member, own)
    _remove(member, organization)
    _dataset(organization, own, "In the key workspace")
    _dataset(organization, _workspace(organization, user, "Other"), "Elsewhere")
    before = _memberships(member)

    response = _send(_key_client(key), "get", LIST_DATASETS)

    assert response.status_code == status.HTTP_200_OK, response.data
    names = _dataset_names(response)
    assert "In the key workspace" in names
    assert "Elsewhere" not in names
    assert _memberships(member) == before


def test_a_removed_viewers_key_reads_but_does_not_write(organization, user):
    own = _workspace(organization, user, "Key workspace")
    viewer = _member(organization, own, level=Level.VIEWER, prefix="removed-viewer")
    key = _key(organization, viewer, own)
    _remove(viewer, organization)
    client = _key_client(key)

    read = _send(client, "get", LIST_DATASETS)
    write = _create_dataset(client, "Written by a viewer")

    assert read.status_code == status.HTTP_200_OK, read.data
    assert write.status_code == status.HTTP_403_FORBIDDEN, write.data
    assert write.data["detail"] == WORKSPACE_WRITE_DENIED
    assert not _written("Written by a viewer")


@pytest.mark.parametrize("header", ["HTTP_X_WORKSPACE_ID", "HTTP_X_ORGANIZATION_ID"])
@pytest.mark.parametrize("bound", [True, False], ids=["bound", "unbound"])
def test_a_removed_members_key_refuses_another_organization_of_theirs(
    organization, workspace, header, bound
):
    member = _member(organization, workspace)
    key = _key(organization, member, workspace if bound else None)
    _remove(member, organization)
    other, other_workspace = _owner_elsewhere(member)
    named = other_workspace if header == "HTTP_X_WORKSPACE_ID" else other
    client = _key_client(key)
    before = _memberships(member)

    control = _create_dataset(client, "Written in the key workspace")
    refused = _create_dataset(client, "Written elsewhere", **{header: str(named.id)})

    assert control.status_code == status.HTTP_200_OK, control.data
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.data
    assert refused.data["detail"] == KEY_SELECTOR_DENIED
    assert not _written("Written elsewhere")
    assert not Dataset.no_workspace_objects.filter(organization=other).exists()
    assert _memberships(member) == before


def test_a_removed_members_unbound_key_acts_in_the_existing_default_workspace(
    organization, workspace, user
):
    second = _workspace(organization, user, "Second workspace")
    member = _member(organization, second)
    key = _key(organization, member)
    _remove(member, organization)
    before = _memberships(member)
    workspaces = Workspace.no_workspace_objects.filter(organization=organization)
    count = workspaces.count()

    response = _create_dataset(_key_client(key), "Written without a header")

    assert response.status_code == status.HTTP_200_OK, response.data
    dataset_id = response.data["result"]["dataset_id"]
    dataset = Dataset.no_workspace_objects.get(id=dataset_id)
    assert dataset.workspace_id == workspace.id
    assert workspaces.count() == count
    assert _memberships(member) == before


def _named_by_header(client, workspace_id):
    return _create_dataset(client, "By header", HTTP_X_WORKSPACE_ID=workspace_id)


def _named_by_query(client, workspace_id):
    return _send(client, "get", f"{LIST_DATASETS}?workspace_id={workspace_id}")


def _named_by_body(client, workspace_id):
    body = {"new_dataset_name": "By body", "workspace_id": workspace_id}
    return _send(client, "post", CREATE_DATASET, body)


NAMED_BY = {
    "header": _named_by_header,
    "query": _named_by_query,
    "body": _named_by_body,
}


@pytest.mark.parametrize("how", list(NAMED_BY))
def test_a_removed_members_unbound_key_refuses_another_workspace_it_names(
    organization, user, how
):
    second = _workspace(organization, user, "Second workspace")
    member = _member(organization, second)
    key = _key(organization, member)
    _remove(member, organization)
    client = _key_client(key)

    control = _send(client, "get", LIST_DATASETS)
    refused = NAMED_BY[how](client, str(second.id))

    assert control.status_code == status.HTTP_200_OK, control.data
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.data
    assert refused.data["detail"] == KEY_SELECTOR_DENIED
    assert not Dataset.no_workspace_objects.filter(workspace=second).exists()
    assert not _written("By header")
    assert not _written("By body")


def test_a_removed_members_unbound_key_is_refused_without_a_default_workspace(
    organization, workspace
):
    member = _member(organization, workspace)
    key = _key(organization, member)
    _remove(member, organization)
    client = _key_client(key)
    control = _send(client, "get", LIST_DATASETS)
    Workspace.no_workspace_objects.filter(pk=workspace.pk).update(is_active=False)
    workspaces = Workspace.no_workspace_objects.filter(organization=organization)
    count = workspaces.count()

    refused = _create_dataset(client, "Written with no default workspace")

    assert control.status_code == status.HTTP_200_OK, control.data
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.data
    assert refused.data["detail"] == BOUND_KEY_WORKSPACE_UNAVAILABLE
    assert workspaces.count() == count
    assert not _written("Written with no default workspace")


def _delete_key(key, member, organization):
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(
        deleted=True, deleted_at=timezone.now()
    )


def _disable_key(key, member, organization):
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(enabled=False)


def _expire_key(key, member, organization):
    expired = timezone.now() - timedelta(minutes=1)
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(expires_at=expired)


def _deactivate_account(key, member, organization):
    User.objects.filter(pk=member.pk).update(is_active=False)


def _delete_membership_row(key, member, organization):
    # Cancelling an invite deletes the waiting membership row this way.
    OrganizationMembership._base_manager.filter(
        user=member, organization=organization
    ).update(deleted=True, deleted_at=timezone.now())


def _drop_membership_row(key, member, organization):
    # Linked to another organization, so no legacy organization link applies.
    other = Organization.objects.create(name=f"Own org {uuid4().hex[:8]}")
    User.objects.filter(pk=member.pk).update(organization=other)
    OrganizationMembership._base_manager.filter(
        user=member, organization=organization
    ).delete()


REFUSALS = {
    "deleted key": (_delete_key, 401, INVALID_API_KEY_MESSAGE),
    "disabled key": (_disable_key, 401, "API key is disabled"),
    "expired key": (_expire_key, 401, "API key has expired"),
    "deactivated account": (_deactivate_account, 401, INVALID_API_KEY_MESSAGE),
    "deleted membership row": (_delete_membership_row, 403, NOT_A_MEMBER),
    "no membership row": (_drop_membership_row, 403, NOT_A_MEMBER),
}


@pytest.mark.parametrize("case", list(REFUSALS))
def test_a_removed_members_key_keeps_every_other_refusal(organization, user, case):
    own = _workspace(organization, user, "Key workspace")
    member = _member(organization, own)
    key = _key(organization, member, own)
    _remove(member, organization)
    client = _key_client(key)
    control = _create_dataset(client, "Written before the change")
    make_unusable, status_code, detail = REFUSALS[case]
    make_unusable(key, member, organization)
    before = _memberships(member)

    refused = _create_dataset(client, "Written after the change")

    assert control.status_code == status.HTTP_200_OK, control.data
    assert refused.status_code == status_code, refused.data
    assert refused.data["detail"] == detail
    assert not _written("Written after the change")
    assert _memberships(member) == before


def _closed_surface(name, workspace):
    """The method, path and body of one management call."""
    surfaces = {
        "mint key": (
            "post",
            "/accounts/key/generate_secret_key/",
            {"key_name": "Minted with the key"},
        ),
        "invite member": (
            "post",
            "/accounts/organization/invite/",
            {"emails": ["invitee@example.com"], "org_level": Level.VIEWER},
        ),
        "list keys": ("get", SECRET_KEYS, None),
        "organization key": ("get", "/accounts/keys/", None),
        "list members": ("get", "/accounts/organization/members/", None),
        "list workspace members": (
            "get",
            f"/accounts/workspace/{workspace.id}/members/",
            None,
        ),
    }
    return surfaces[name]


CLOSED_SURFACES = [
    "mint key",
    "invite member",
    "list keys",
    "organization key",
    "list members",
    "list workspace members",
]


@pytest.mark.parametrize("surface", CLOSED_SURFACES)
def test_management_stays_closed_to_a_removed_admins_key(organization, user, surface):
    own = _workspace(organization, user, "Key workspace")
    admin = _member(organization, own, level=Level.ADMIN, prefix="removed-admin")
    key = _key(organization, admin, own)
    _remove(admin, organization)
    client = _key_client(key)
    method, path, body = _closed_surface(surface, own)
    rows = _management_rows(organization)
    before = _memberships(admin)

    control = _send(client, "get", LIST_DATASETS)
    refused = _send(client, method, path, body)

    assert control.status_code == status.HTTP_200_OK, control.data
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.data
    assert refused.data["detail"] == KEY_ACTING_CLOSED
    assert _management_rows(organization) == rows
    assert _memberships(admin) == before


def test_the_acting_value_ends_with_the_key_request(organization, workspace, user):
    own = _workspace(organization, user, "Key workspace")
    member = _member(organization, own)
    key = _key(organization, member, own)
    _remove(member, organization)
    teammate = _member(organization, workspace, prefix="teammate")
    session = _session(teammate, organization, workspace)

    acted = _send(_key_client(key), "get", LIST_DATASETS)
    left_over = get_key_acting()
    after = _send(session, "get", SECRET_KEYS)

    assert acted.status_code == status.HTTP_200_OK, acted.data
    assert left_over is None
    # The key list is closed to a key acting for a removed member, so it opens
    # here only when the teammate's request starts with no acting value.
    assert after.status_code == status.HTTP_200_OK, after.data


def test_a_removed_members_session_still_has_no_organization(organization, user):
    own = _workspace(organization, user, "Key workspace")
    member = _member(organization, own)
    key = _key(organization, member, own)
    _remove(member, organization)
    session = _session(member, organization, own)
    rows = _memberships(member)
    before = _send(session, "get", LIST_DATASETS)

    acted = _send(_key_client(key), "get", LIST_DATASETS)
    after = _send(session, "get", LIST_DATASETS)
    info = _send(session, "get", USER_INFO)

    assert before.status_code == status.HTTP_403_FORBIDDEN, before.data
    assert acted.status_code == status.HTTP_200_OK, acted.data
    assert after.status_code == status.HTTP_403_FORBIDDEN, after.data
    assert after.data["detail"] == before.data["detail"]
    assert info.status_code == status.HTTP_200_OK, info.data
    assert info.data["requires_org_setup"] is True
    assert _memberships(member) == rows


@pytest.mark.parametrize("case", list(SYSTEM_KEY_CASES))
def test_a_system_key_keeps_its_own_user_rule(case):
    key, expected = system_key_tenant(case)

    response = _send(_key_client(key), "get", USER_INFO)

    if expected is None:
        assert response.status_code == status.HTTP_401_UNAUTHORIZED, response.data
        assert response.data["detail"] == INVALID_API_KEY_MESSAGE
    else:
        assert response.status_code == status.HTTP_200_OK, response.data
        assert expected.email in str(response.data)
    assert get_key_acting() is None


def test_a_system_key_still_reaches_key_management():
    key, _ = system_key_tenant("earliest_member")

    response = _send(_key_client(key), "get", SECRET_KEYS)

    assert response.status_code == status.HTTP_200_OK, response.data


def test_the_acting_level_names_one_user_in_one_organization(organization, user):
    own = _workspace(organization, user, "Acting workspace")
    second = _workspace(organization, user, "Second workspace")
    member = _member(organization, own, prefix="acting")
    colleague = _member(organization, own, prefix="colleague")
    _remove(member, organization)
    _remove(colleague, organization)
    elsewhere, elsewhere_workspace = _owner_elsewhere(user)
    rows = (_memberships(member), _memberships(colleague))

    token = set_key_acting(KeyActing(member.pk, organization.pk, Level.MEMBER, own.pk))
    try:
        assert member.get_membership_level(organization) == Level.MEMBER
        assert member.can_access_workspace(own) is True
        assert member.can_access_workspace(second) is False
        assert member.has_global_workspace_access(organization) is False
        assert member.get_membership_level(elsewhere) is None
        assert member.can_access_workspace(elsewhere_workspace) is False
        assert colleague.get_membership_level(organization) is None
        assert colleague.can_access_workspace(own) is False
        assert colleague.get_workspace_role(own) is None
        assert user.get_membership_level(elsewhere) == Level.OWNER
    finally:
        reset_key_acting(token)

    assert member.get_membership_level(organization) is None
    assert member.can_access_workspace(own) is False
    assert (_memberships(member), _memberships(colleague)) == rows
