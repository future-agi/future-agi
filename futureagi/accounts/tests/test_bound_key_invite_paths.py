"""Invite and workspace administration with an API key stays out of other
workspaces.

Two layers apply. Every change to members, invitations and roles asks for a
person's own sign-in when it is made with any API key, so a bound key changes
nothing on those routes, in its own workspace or another. The workspace detail
routes, which keys may use, keep a bound key to its own workspace.
"""

import uuid
from types import SimpleNamespace

import pytest
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.models.organization_invite import OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.token_service import issue_tokens
from accounts.services.workspace_membership import create_workspace_membership
from accounts.tests._api_key_tenant import add_user, make_key, make_organization
from accounts.views.workspace import WorkspaceManagementView
from accounts.views.workspace_management import WorkspaceListAPIView
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.permissions.rbac import BOUND_KEY_OTHER_WORKSPACE

pytestmark = pytest.mark.django_db

SIGN_IN_CODE = "api_key_session"
SELECTION_CODE = "tenant_selection_unavailable"
PENDING_EMAIL = "pending-invitee@example.invalid"
NEW_EMAIL = "new-invitee@example.invalid"


@pytest.fixture(autouse=True)
def _clear_context():
    yield
    clear_workspace_context()


def _grant(user, workspace, level):
    return create_workspace_membership(
        workspace=workspace,
        user=user,
        role=Level.to_ws_role(level),
        level=level,
        is_active=True,
    )


def _key_client(key):
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _session_client(user):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_tokens(user)['access']}")
    return client


class Tenant:
    """An organization with an Owner's key bound to one workspace, a second
    workspace, a Member of the second workspace only, and a pending invite for
    the second workspace."""

    def __init__(self, key_type="user"):
        self.organization = make_organization()
        self.owner = add_user(self.organization, level=Level.OWNER)
        self.key = make_key(
            self.organization,
            self.owner,
            key_type=key_type,
            user=self.owner if key_type == "user" else None,
        )
        self.own = self.key.workspace
        self.other = Workspace.no_workspace_objects.create(
            name="Second workspace",
            organization=self.organization,
            created_by=self.owner,
            is_active=True,
            is_default=False,
        )
        self.member = add_user(self.organization, level=Level.MEMBER)
        _grant(self.member, self.other, Level.WORKSPACE_MEMBER)
        self.invite = OrganizationInvite.objects.create(
            organization=self.organization,
            target_email=PENDING_EMAIL,
            level=Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(self.other.id), "level": Level.WORKSPACE_MEMBER}
            ],
        )
        self.own_invite = OrganizationInvite.objects.create(
            organization=self.organization,
            target_email="own-pending@example.invalid",
            level=Level.MEMBER,
            workspace_access=[
                {"workspace_id": str(self.own.id), "level": Level.WORKSPACE_MEMBER}
            ],
        )

    def snapshot(self):
        """Every row an invite, role or workspace change could write."""
        return (
            list(
                OrganizationInvite.objects.filter(organization=self.organization)
                .order_by("pk")
                .values()
            ),
            list(
                OrganizationMembership._base_manager.filter(
                    organization=self.organization
                )
                .order_by("pk")
                .values()
            ),
            list(
                WorkspaceMembership._base_manager.filter(
                    workspace__organization=self.organization
                )
                .order_by("pk")
                .values()
            ),
            list(
                Workspace.no_workspace_objects.filter(organization=self.organization)
                .order_by("pk")
                .values()
            ),
            list(
                User.objects.filter(organization=self.organization)
                .order_by("pk")
                .values_list("pk", "is_active", "organization_role")
            ),
        )


def _asks_for_sign_in(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert SIGN_IN_CODE in response.content.decode(), response.data


def _refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    assert BOUND_KEY_OTHER_WORKSPACE in str(response.data)


def _selection_denied(response, tenant):
    """Authentication refuses a bound key whose route names another workspace."""
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.data
    body = response.content.decode()
    assert SELECTION_CODE in body, body
    assert str(tenant.other.id) not in body
    assert tenant.other.name not in body


def _direct(view, method, path, tenant, *, workspace, body=None, **kwargs):
    """Call ``view`` as the key's user with authentication skipped and the
    request resolved to ``workspace``, so the view's own check is what runs."""
    factory = APIRequestFactory()
    if method == "get":
        request = factory.get(path)
    else:
        request = getattr(factory, method)(path, body, format="json")
    force_authenticate(request, user=tenant.key.user)
    request.org_api_key = tenant.key
    request.workspace = workspace
    return view.as_view()(request, **kwargs)


def _warmed_snapshot(client, tenant):
    """The snapshot after a first read, which is when authentication records
    the key user's own seat."""
    client.get("/accounts/workspaces/")
    return tenant.snapshot()


def _calls(t):
    """Each member, invitation or workspace change a key could attempt, as
    (id, method, path, body)."""
    other, own = str(t.other.id), str(t.own.id)
    member = str(t.member.id)
    invite = str(t.invite.id)
    ws_member = Level.WORKSPACE_MEMBER
    return [
        (
            "ws-invite-named",
            "post",
            "/accounts/workspace/invite/",
            {
                "emails": [NEW_EMAIL],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "workspace_ids": [other],
            },
        ),
        (
            "ws-invite-select-all",
            "post",
            "/accounts/workspace/invite/",
            {
                "emails": [NEW_EMAIL],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "select_all": True,
            },
        ),
        (
            "ws-invite-org-role",
            "post",
            "/accounts/workspace/invite/",
            {
                "emails": [NEW_EMAIL],
                "role": OrganizationRoles.ADMIN,
                "workspace_ids": [own],
            },
        ),
        (
            "invite-org-level-admin",
            "post",
            "/accounts/organization/invite/",
            {
                "emails": [NEW_EMAIL],
                "org_level": Level.ADMIN,
                "workspace_access": [{"workspace_id": own, "level": ws_member}],
            },
        ),
        (
            "invite-rewrites-pending",
            "post",
            "/accounts/organization/invite/",
            {
                "emails": [PENDING_EMAIL],
                "org_level": Level.MEMBER,
                "workspace_access": [{"workspace_id": other, "level": ws_member}],
            },
        ),
        (
            "role-org-admin",
            "post",
            "/accounts/user/role/update/",
            {"user_id": member, "new_role": OrganizationRoles.ADMIN},
        ),
        (
            "role-org-owner",
            "post",
            "/accounts/user/role/update/",
            {
                "user_id": member,
                "new_role": OrganizationRoles.OWNER,
                "workspace_id": own,
            },
        ),
        (
            "role-workspace-other",
            "post",
            "/accounts/user/role/update/",
            {
                "user_id": member,
                "new_role": OrganizationRoles.WORKSPACE_VIEWER,
                "workspace_id": other,
            },
        ),
        (
            "invite-resend",
            "post",
            "/accounts/organization/invite/resend/",
            {"invite_id": invite},
        ),
        (
            "invite-cancel",
            "delete",
            "/accounts/organization/invite/cancel/",
            {"invite_id": invite},
        ),
        (
            "reactivate-without-workspace",
            "post",
            "/accounts/organization/members/reactivate/",
            {"user_id": member},
        ),
        (
            "resend-without-workspace",
            "post",
            "/accounts/user/resend-invite/",
            {"user_id": member},
        ),
        (
            "delete-user-without-workspace",
            "post",
            "/accounts/user/delete/",
            {"user_id": member},
        ),
        (
            "team-delete-without-workspace",
            "delete",
            f"/accounts/team/users/{member}/",
            {},
        ),
        (
            "team-edit-by-name",
            "post",
            "/accounts/team/users/",
            {"workspace": {"name": t.other.name, "display_name": "Renamed"}},
        ),
        (
            "workspace-members-add",
            "post",
            f"/accounts/workspaces/{other}/members/",
            {"users": [{"user_id": member, "role": "Workspace Admin"}]},
        ),
        (
            "workspace-members-remove",
            "delete",
            f"/accounts/workspaces/{other}/members/{member}/",
            {},
        ),
        ("workspace-delete", "delete", f"/accounts/workspaces/{other}/", {}),
        (
            "own-ws-invite-named",
            "post",
            "/accounts/workspace/invite/",
            {
                "emails": [NEW_EMAIL],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "workspace_ids": [own],
            },
        ),
        (
            "own-ws-invite-select-all",
            "post",
            "/accounts/workspace/invite/",
            {
                "emails": [NEW_EMAIL],
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "select_all": True,
                "workspace_ids": [other],
            },
        ),
        (
            "own-invite-create",
            "post",
            "/accounts/organization/invite/",
            {
                "emails": [NEW_EMAIL],
                "org_level": Level.MEMBER,
                "workspace_access": [{"workspace_id": own, "level": ws_member}],
            },
        ),
        (
            "own-invite-resend",
            "post",
            "/accounts/organization/invite/resend/",
            {"invite_id": str(t.own_invite.id)},
        ),
        (
            "own-invite-cancel",
            "delete",
            "/accounts/organization/invite/cancel/",
            {"invite_id": str(t.own_invite.id)},
        ),
        (
            "own-role-workspace",
            "post",
            "/accounts/user/role/update/",
            {
                "user_id": member,
                "new_role": OrganizationRoles.WORKSPACE_VIEWER,
                "workspace_id": own,
            },
        ),
        (
            "own-team-delete",
            "delete",
            f"/accounts/team/users/{member}/?workspace_id={own}",
            {},
        ),
        (
            "own-team-edit-by-name",
            "post",
            "/accounts/team/users/",
            {"workspace": {"name": t.own.name, "display_name": "Renamed"}},
        ),
        (
            "own-workspace-members-add",
            "post",
            f"/accounts/workspaces/{own}/members/",
            {"users": [{"user_id": member, "role": "Workspace Admin"}]},
        ),
        (
            "own-workspace-members-remove",
            "delete",
            f"/accounts/workspaces/{own}/members/{member}/",
            {},
        ),
        ("own-workspace-delete", "delete", f"/accounts/workspaces/{own}/", {}),
    ]


def _stub(**fields):
    return SimpleNamespace(**fields)


CALL_IDS = [
    call[0]
    for call in _calls(
        _stub(
            other=_stub(id=uuid.uuid4(), name="name"),
            own=_stub(id=uuid.uuid4(), name="own"),
            member=_stub(id=uuid.uuid4()),
            invite=_stub(id=uuid.uuid4()),
            own_invite=_stub(id=uuid.uuid4()),
        )
    )
]


def _caller(kind):
    """A tenant and the client of the caller ``kind``."""
    tenant = Tenant("system" if kind == "system" else "user")
    if kind == "unbound":
        OrgApiKey.no_workspace_objects.filter(pk=tenant.key.pk).update(workspace=None)
    return tenant, _key_client(tenant.key)


NAMED_IN_THE_URL = {
    "workspace-members-add",
    "workspace-members-remove",
    "workspace-delete",
}


@pytest.mark.parametrize("kind", ["bound", "unbound", "system"])
@pytest.mark.parametrize("call_id", CALL_IDS)
def test_key_changes_ask_for_sign_in_and_write_nothing(kind, call_id):
    """Locks the sign-in rule that is already in place for key changes: it
    holds with this slice's view checks removed. The checks this slice adds
    are pinned by the create-refused, workspace-list, list-page and
    direct-call tests below."""
    tenant, client = _caller(kind)
    before = _warmed_snapshot(client, tenant)
    call = next(c for c in _calls(tenant) if c[0] == call_id)
    _, method, path, body = call

    response = getattr(client, method)(path, body, format="json")

    if kind == "bound" and call_id in NAMED_IN_THE_URL:
        _selection_denied(response, tenant)
    else:
        _asks_for_sign_in(response)
    assert tenant.snapshot() == before
    assert not User.objects.filter(email=NEW_EMAIL).exists()


@pytest.mark.parametrize("call_id", ["invite-resend", "invite-cancel"])
def test_session_user_still_reaches_the_invite_routes(call_id):
    tenant = Tenant()
    call = next(c for c in _calls(tenant) if c[0] == call_id)
    _, method, path, body = call

    response = getattr(_session_client(tenant.owner), method)(
        path, body, format="json"
    )

    # A person's own sign-in is not asked for a key; the route itself decides.
    assert response.status_code != status.HTTP_403_FORBIDDEN, response.data
    assert SIGN_IN_CODE not in response.content.decode()


@pytest.fixture(params=["bound-own", "bound-other", "unbound", "system", "session"])
def workspace_access(request):
    caller = request.param
    kind = caller if caller in {"unbound", "system"} else "bound"
    tenant, client = _caller(kind)
    if caller == "session":
        client = _session_client(tenant.owner)
    target = tenant.own if caller == "bound-own" else tenant.other
    return caller, tenant, client, target


def test_workspace_update_by_url_stays_in_the_keys_workspace(workspace_access):
    caller, tenant, client, target = workspace_access
    before = Workspace.no_workspace_objects.get(pk=target.pk).display_name

    response = client.put(
        f"/accounts/workspaces/{target.id}/",
        {"display_name": "Renamed workspace"},
        format="json",
    )

    stored = Workspace.no_workspace_objects.get(pk=target.pk)
    if caller == "bound-other":
        _selection_denied(response, tenant)
        assert stored.display_name == before
        return
    assert response.status_code == status.HTTP_200_OK, response.data
    assert stored.display_name == "Renamed workspace"
    untouched = Workspace.no_workspace_objects.exclude(pk=target.pk).filter(
        organization=tenant.organization
    )
    assert not untouched.filter(display_name="Renamed workspace").exists()


def test_workspace_detail_by_url_stays_in_the_keys_workspace(workspace_access):
    caller, tenant, client, target = workspace_access

    response = client.get(f"/accounts/workspaces/{target.id}/")

    if caller == "bound-other":
        _selection_denied(response, tenant)
        return
    assert response.status_code == status.HTTP_200_OK, response.data
    assert str(target.id) in str(response.data)


def test_workspace_update_of_an_unknown_workspace_by_a_bound_key_is_denied():
    tenant = Tenant()

    response = _key_client(tenant.key).put(
        f"/accounts/workspaces/{uuid.uuid4()}/",
        {"display_name": "Renamed workspace"},
        format="json",
    )

    _selection_denied(response, tenant)


# Authentication refuses a bound key whose route names another workspace, so the
# view checks below are called directly, with the request resolved as a bound
# key's request is. They keep a bound key in its workspace if that earlier
# refusal does not apply.


def test_view_update_refuses_a_workspace_other_than_the_keys():
    tenant = Tenant()
    path = f"/accounts/workspaces/{tenant.other.id}/"

    refused = _direct(
        WorkspaceManagementView,
        "put",
        path,
        tenant,
        workspace=tenant.own,
        body={"display_name": "Renamed workspace"},
        workspace_id=tenant.other.id,
    )
    unknown = _direct(
        WorkspaceManagementView,
        "put",
        path,
        tenant,
        workspace=tenant.own,
        body={"display_name": "Renamed workspace"},
        workspace_id=uuid.uuid4(),
    )
    own = _direct(
        WorkspaceManagementView,
        "put",
        f"/accounts/workspaces/{tenant.own.id}/",
        tenant,
        workspace=tenant.own,
        body={"display_name": "Renamed workspace"},
        workspace_id=tenant.own.id,
    )

    _refused(refused)
    _refused(unknown)
    other = Workspace.no_workspace_objects.get(pk=tenant.other.pk)
    assert other.display_name != "Renamed workspace"
    assert own.status_code == status.HTTP_200_OK, own.data
    stored = Workspace.no_workspace_objects.get(pk=tenant.own.pk)
    assert stored.display_name == "Renamed workspace"


def test_view_detail_refuses_a_workspace_other_than_the_keys():
    tenant = Tenant()

    refused = _direct(
        WorkspaceManagementView,
        "get",
        f"/accounts/workspaces/{tenant.other.id}/",
        tenant,
        workspace=tenant.own,
        workspace_id=tenant.other.id,
    )
    own = _direct(
        WorkspaceManagementView,
        "get",
        f"/accounts/workspaces/{tenant.own.id}/",
        tenant,
        workspace=tenant.own,
        workspace_id=tenant.own.id,
    )

    _refused(refused)
    assert tenant.other.name not in str(refused.data)
    assert own.status_code == status.HTTP_200_OK, own.data
    assert str(tenant.own.id) in str(own.data)


@pytest.mark.parametrize(
    ("view", "path"),
    [
        (WorkspaceManagementView, "/accounts/workspaces/"),
        (WorkspaceListAPIView, "/accounts/workspace/list/"),
    ],
    ids=["workspaces", "workspace-list"],
)
def test_view_lists_refuse_a_request_resolved_outside_the_keys_workspace(view, path):
    tenant = Tenant()

    response = _direct(view, "get", path, tenant, workspace=tenant.other)

    _refused(response)
    assert tenant.other.name not in str(response.data)
    assert str(tenant.other.id) not in str(response.data)


@pytest.fixture(params=["bound", "unbound", "system", "session"])
def list_caller(request):
    tenant, client = _caller("bound" if request.param == "session" else request.param)
    if request.param == "session":
        client = _session_client(tenant.owner)
    return request.param, tenant, client


def test_workspace_list_by_a_bound_key_holds_only_its_own_workspace(list_caller):
    caller, tenant, client = list_caller

    response = client.get("/accounts/workspaces/")

    assert response.status_code == status.HTTP_200_OK, response.data
    result = response.data["result"]
    listed = {row["id"] for row in result["workspaces"]}
    assert result["total"] == len(listed)
    if caller == "bound":
        assert listed == {str(tenant.own.id)}
    else:
        assert listed == {str(tenant.own.id), str(tenant.other.id)}


def test_workspace_list_page_by_a_bound_key_holds_only_its_own_workspace(
    list_caller,
):
    caller, tenant, client = list_caller

    response = client.get("/accounts/workspace/list/")

    assert response.status_code == status.HTTP_200_OK, response.data
    body = response.content.decode()
    assert str(tenant.own.id) in body
    assert (str(tenant.other.id) in body) == (caller != "bound")


def test_workspace_create_by_a_bound_key_is_refused(list_caller):
    caller, tenant, client = list_caller
    before = _warmed_snapshot(client, tenant)

    response = client.post(
        "/accounts/workspaces/", {"name": "Created workspace"}, format="json"
    )

    created = Workspace.no_workspace_objects.filter(name="Created workspace")
    if caller == "bound":
        _refused(response)
        # No workspace, and no membership or admin seat in one, was written.
        assert tenant.snapshot() == before
        assert not created.exists()
        assert not WorkspaceMembership._base_manager.filter(
            workspace__name="Created workspace"
        ).exists()
        return
    assert response.status_code == status.HTTP_201_CREATED, response.data
    assert created.count() == 1
