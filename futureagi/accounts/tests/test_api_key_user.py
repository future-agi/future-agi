"""The user an API key acts as, on the X-Api-Key and Basic credential paths."""

import base64
import time
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from unittest.mock import MagicMock

import pytest
from django.db import connections, transaction
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from rest_framework.test import APIClient

from accounts.authentication import (
    APIKeyAuthentication,
    LangfuseBasicAuthentication,
    _is_workspace_write,
    generate_encrypted_message,
)
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.no_workspace_access import NO_WORKSPACE_ACCESS_CODE
from accounts.services.api_key_user import INVALID_API_KEY_MESSAGE, api_key_user
from accounts.services.member_role_service import update_member_role
from accounts.services.workspace_membership import create_workspace_membership
from accounts.tests._api_key_tenant import (
    SEATLESS_SYSTEM_KEY_CASES,
    SYSTEM_KEY_CASES,
    add_user,
    join,
    make_key,
    make_organization,
    system_key_tenant,
    user_key_tenant,
)
from model_hub.models.annotation_queues import AnnotationQueue, AnnotationQueueAnnotator
from model_hub.models.choices import AnnotatorRole
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    get_current_workspace,
)
from tfc.tests.lagging_replica import lagging_replica  # noqa: F401

pytestmark = pytest.mark.django_db

REFUSED = f"^{INVALID_API_KEY_MESSAGE}$"
NOT_A_MEMBER = "^You're not a member of this organization.$"

#: A path with no route name, so not on the no-workspace allowlist.
DATA_PATH = "/api/test/"
#: The start-up user fetch (``user-info``), which a member with no workspace
#: seat still reaches.
USER_INFO_PATH = "/accounts/user-info/"


@pytest.fixture(autouse=True)
def _clear_context():
    yield
    clear_workspace_context()


def _request(path=DATA_PATH, method="GET"):
    request = MagicMock(spec=[])
    request.method = method
    request.path = path
    request.headers = {}
    request.GET = {}
    request.META = {}
    return request


def _unbind(key):
    key.workspace = None
    key.save(update_fields=["workspace"])


def _header_auth(key, path=DATA_PATH, *, method="GET", header=None, query=None):
    request = _request(path, method)
    request.headers = {"X-Api-Key": key.api_key, "X-Secret-Key": key.secret_key}
    if header:
        request.headers["X-Workspace-Id"] = header
    if query:
        request.GET = {"workspace_id": query}
    return APIKeyAuthentication().authenticate(request)


def _basic_auth(key, path=DATA_PATH, *, method="GET", header=None, query=None):
    pair = f"{key.api_key}:{key.secret_key}".encode()
    request = _request(path, method)
    request.META = {"HTTP_AUTHORIZATION": f"Basic {base64.b64encode(pair).decode()}"}
    if header:
        request.headers = {"X-Workspace-Id": header}
    if query:
        request.GET = {"workspace_id": query}
    return LangfuseBasicAuthentication().authenticate(request)


each_path = pytest.mark.parametrize(
    "authenticate", [_header_auth, _basic_auth], ids=["api-key", "basic"]
)
each_system_key_case = pytest.mark.parametrize("case", list(SYSTEM_KEY_CASES))


@each_path
@pytest.mark.parametrize("key_type", ["user", "mcp"])
def test_key_of_active_user_authenticates(authenticate, key_type):
    key, user = user_key_tenant(key_type=key_type, active=True)

    authenticated, _ = authenticate(key)

    assert authenticated == user


def test_api_key_binding_precedes_headers_query_and_preference():
    key, user = user_key_tenant(key_type="user", active=True)
    other_workspace = Workspace.no_workspace_objects.create(
        name="Preferred workspace", organization=key.organization, created_by=user
    )
    User.objects.filter(pk=user.pk).update(
        config={"currentWorkspaceId": str(other_workspace.pk)}
    )
    request = _request()
    request.headers = {
        "X-Api-Key": key.api_key,
        "X-Secret-Key": key.secret_key,
        "X-Workspace-Id": str(other_workspace.pk),
    }
    request.GET = {"workspace_id": str(other_workspace.pk)}

    assert APIKeyAuthentication().authenticate(request) == (user, None)
    assert request.organization == key.organization
    assert request.workspace == key.workspace


def test_api_key_refuses_a_conflicting_organization_header():
    """A key acts only in its own organization; a header naming another is
    refused with the tenant-selection message, and nothing is granted."""
    key, user = user_key_tenant(key_type="user", active=True)
    other_org = make_organization()
    join(user, other_org, level=Level.OWNER)
    request = _request()
    request.headers = {
        "X-Api-Key": key.api_key,
        "X-Secret-Key": key.secret_key,
        "X-Organization-Id": str(other_org.pk),
    }

    with pytest.raises(PermissionDenied, match="^Access denied to this organization$"):
        APIKeyAuthentication().authenticate(request)

    assert get_current_workspace() is None
    assert not WorkspaceMembership.all_objects.filter(user=user).exists()


@each_path
@pytest.mark.parametrize("key_type", ["user", "mcp"])
def test_key_of_inactive_user_is_refused(authenticate, key_type):
    key, _ = user_key_tenant(key_type=key_type, active=False)

    with pytest.raises(AuthenticationFailed, match=REFUSED):
        authenticate(key)


@each_path
@pytest.mark.parametrize("key_type", ["user", "mcp"])
def test_key_of_removed_member_is_refused(authenticate, key_type):
    key, _ = user_key_tenant(key_type=key_type, active=True, membership_active=False)

    with pytest.raises(PermissionDenied, match=NOT_A_MEMBER):
        authenticate(key)


@each_path
@pytest.mark.parametrize("key_type", ["user", "mcp"])
def test_key_of_hard_deleted_member_is_refused(authenticate, key_type, mocker):
    key, user = user_key_tenant(key_type=key_type, active=True)
    memberships = OrganizationMembership.all_objects.filter(
        user=user, organization=key.organization
    )
    memberships.delete()

    assert not memberships.exists()
    user.refresh_from_db()
    assert user.is_active
    assert user.organization_id == key.organization_id
    resolve_workspace = mocker.spy(APIKeyAuthentication, "_get_requested_workspace")
    with pytest.raises(PermissionDenied, match=NOT_A_MEMBER):
        authenticate(key)
    resolve_workspace.assert_not_called()


@each_path
@pytest.mark.django_db(transaction=True)
def test_key_requires_membership_on_primary(
    authenticate,
    lagging_replica,  # noqa: F811
    settings,
):
    key, user = user_key_tenant(key_type="user", active=True)
    settings.READ_REPLICA_OPT_IN = ["OrganizationMembership"]
    lagging_replica.freeze()
    memberships = OrganizationMembership.all_objects.using("default").filter(
        user=user, organization=key.organization
    )
    memberships.delete()

    assert not memberships.exists()
    assert user.get_membership(key.organization) is not None
    with pytest.raises(PermissionDenied, match=NOT_A_MEMBER):
        authenticate(key)


@each_path
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", [{"is_active": False}, {"deleted": True}])
@pytest.mark.parametrize("named_by", [None, "header", "query"])
def test_key_requires_usable_bound_workspace_on_primary(
    authenticate,
    change,
    named_by,
    lagging_replica,  # noqa: F811
    mocker,
    settings,
):
    key, user = user_key_tenant(key_type="user", active=True)
    assigned = Workspace.no_workspace_objects.create(
        name="Assigned workspace", organization=key.organization, created_by=user
    )
    create_workspace_membership(
        workspace=assigned, user=user, role=Level.to_ws_role(Level.WORKSPACE_MEMBER)
    )
    settings.READ_REPLICA_OPT_IN = ["OrgApiKey", "Workspace"]
    lagging_replica.freeze()
    bound = Workspace.no_workspace_objects.using("default").filter(pk=key.workspace_id)
    assert bound.update(**change) == 1
    replica_key = OrgApiKey.objects.select_related("workspace").get(pk=key.pk)
    assert replica_key.workspace.is_active and not replica_key.workspace.deleted

    # The assigned workspace is accessible, and is named in the request when
    # the case asks for it; the bound key still has no other candidate.
    named = {named_by: str(assigned.pk)} if named_by else {}
    fallback = mocker.spy(APIKeyAuthentication, "_get_user_default_workspace")
    with pytest.raises(PermissionDenied, match="Access denied to this workspace"):
        authenticate(key, **named)
    fallback.assert_not_called()
    assert get_current_workspace() is None


@each_path
@pytest.mark.parametrize("named_by", [None, "header", "query"])
def test_system_key_with_an_unusable_stored_workspace_uses_a_usable_one(
    authenticate, named_by
):
    organization = make_organization()
    admin = add_user(organization, level=Level.ADMIN)
    key = make_key(organization, admin, key_type="system")
    Workspace.no_workspace_objects.filter(pk=key.workspace_id).update(
        is_active=False, is_default=False
    )
    usable = Workspace.no_workspace_objects.create(
        name="Usable workspace",
        organization=organization,
        created_by=admin,
        is_active=True,
        is_default=True,
    )
    create_workspace_membership(
        workspace=usable, user=admin, role=Level.to_ws_role(Level.WORKSPACE_ADMIN)
    )
    named = {named_by: str(usable.pk)} if named_by else {}

    authenticated, _ = authenticate(key, **named)

    assert authenticated == admin
    assert get_current_workspace() == usable


@each_path
@pytest.mark.parametrize("own_grant", [False, True], ids=["no-grant", "own-grant"])
def test_system_key_default_never_selects_a_stored_workspace_without_a_grant(
    authenticate, own_grant
):
    organization = make_organization()
    member = add_user(organization, level=Level.MEMBER)
    key = make_key(organization, member, key_type="system")
    stored = key.workspace
    Workspace.no_workspace_objects.filter(pk=stored.pk).update(is_default=False)
    own = Workspace.no_workspace_objects.create(
        name="Member workspace",
        organization=organization,
        created_by=member,
        is_active=True,
        is_default=True,
    )
    if own_grant:
        create_workspace_membership(
            workspace=own, user=member, role=Level.to_ws_role(Level.WORKSPACE_MEMBER)
        )

    if own_grant:
        authenticated, _ = authenticate(key)
        assert authenticated == member
        assert get_current_workspace() == own
    else:
        # A member's seat is never created here: the request has no workspace.
        with pytest.raises(PermissionDenied) as refusal:
            authenticate(key)
        assert refusal.value.get_codes() == NO_WORKSPACE_ACCESS_CODE
        assert get_current_workspace() is None
        assert not WorkspaceMembership.all_objects.filter(user=member).exists()

    assert not WorkspaceMembership.all_objects.filter(
        user=member, workspace=stored
    ).exists()


@each_path
@pytest.mark.parametrize("named_by", ["header", "query"])
def test_system_key_naming_an_ungranted_workspace_is_refused_without_a_grant(
    authenticate, named_by
):
    organization = make_organization()
    member = add_user(organization, level=Level.MEMBER)
    key = make_key(organization, member, key_type="system")
    stored = key.workspace
    Workspace.no_workspace_objects.filter(pk=stored.pk).update(is_default=False)
    default = Workspace.no_workspace_objects.create(
        name="Organization default",
        organization=organization,
        created_by=member,
        is_active=True,
        is_default=True,
    )
    named = Workspace.no_workspace_objects.create(
        name="Named workspace",
        organization=organization,
        created_by=member,
        is_active=True,
        is_default=False,
    )

    assert default.is_default and not named.is_default

    # The named workspace is not granted to the key's user: the request is
    # refused, and no workspace is chosen or granted in its place.
    with pytest.raises(PermissionDenied, match="^Access denied to this workspace$"):
        authenticate(key, **{named_by: str(named.pk)})

    assert get_current_workspace() is None
    assert not WorkspaceMembership.all_objects.filter(user=member).exists()


@each_path
def test_system_key_with_an_inactive_membership_gets_no_grant(authenticate):
    key, expected = system_key_tenant("refused_inactive_membership")
    assert expected is None

    with pytest.raises(AuthenticationFailed, match=REFUSED):
        authenticate(key)

    assert not WorkspaceMembership.all_objects.filter(
        workspace__organization=key.organization
    ).exists()


@each_path
def test_system_key_cannot_reach_a_workspace_its_user_has_no_grant_in(authenticate):
    organization = make_organization()
    member = add_user(organization, level=Level.MEMBER)
    key = make_key(organization, member, key_type="system")
    create_workspace_membership(
        workspace=key.workspace,
        user=member,
        role=Level.to_ws_role(Level.WORKSPACE_MEMBER),
    )
    foreign = Workspace.no_workspace_objects.create(
        name="Workspace without a grant",
        organization=organization,
        created_by=member,
        is_active=True,
        is_default=False,
    )

    with pytest.raises(PermissionDenied, match="Access denied to this workspace"):
        authenticate(key, header=str(foreign.pk))

    assert get_current_workspace() is None
    assert not WorkspaceMembership.all_objects.filter(
        user=member, workspace=foreign
    ).exists()


def test_viewer_key_removes_its_own_queue_membership_only():
    """A viewer-level key may remove its user's own queue membership; removing
    another member still needs write access to the workspace."""
    organization = make_organization()
    owner = add_user(organization, level=Level.OWNER)
    viewer = add_user(organization, level=Level.MEMBER)
    colleague = add_user(organization, level=Level.MEMBER)
    key = make_key(organization, owner, key_type="user", user=viewer)
    for member in (viewer, colleague):
        level = Level.WORKSPACE_VIEWER if member == viewer else Level.WORKSPACE_MEMBER
        create_workspace_membership(
            workspace=key.workspace, user=member, role=Level.to_ws_role(level)
        )
    queue = AnnotationQueue.objects.create(
        name="Viewer key queue", organization=organization, workspace=key.workspace
    )
    own, other = (
        AnnotationQueueAnnotator.objects.create(
            queue=queue,
            user=member,
            role=AnnotatorRole.MANAGER.value,
            roles=[AnnotatorRole.MANAGER.value],
        )
        for member in (viewer, colleague)
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    url = f"/model-hub/annotation-queues/{queue.pk}/remove-member/"

    refused = client.post(url, {"member_id": str(other.pk)}, format="json")

    assert refused.status_code == 403
    assert AnnotationQueueAnnotator.objects.filter(pk=other.pk).exists()

    removed = client.post(url, {"member_id": str(own.pk)}, format="json")

    assert removed.status_code == 200, removed.data
    assert not AnnotationQueueAnnotator.objects.filter(pk=own.pk).exists()
    assert AnnotationQueueAnnotator.objects.filter(pk=other.pk).exists()


@each_path
def test_key_requires_access_to_its_bound_workspace(authenticate, mocker):
    organization = make_organization()
    user = add_user(organization, level=Level.MEMBER)
    key = make_key(organization, user, key_type="user", user=user)
    fallback = mocker.spy(APIKeyAuthentication, "_get_user_default_workspace")

    with pytest.raises(PermissionDenied, match="Access denied to this workspace"):
        authenticate(key)

    fallback.assert_not_called()
    assert not WorkspaceMembership.all_objects.filter(user=user).exists()


@each_path
@pytest.mark.django_db(transaction=True)
def test_key_uses_workspace_grant_on_primary(
    authenticate,
    lagging_replica,  # noqa: F811
    settings,
):
    organization = make_organization()
    user = add_user(organization, level=Level.MEMBER)
    key = make_key(organization, user, key_type="user", user=user)
    _unbind(key)
    assigned = Workspace.no_workspace_objects.create(
        name="Assigned workspace", organization=organization, created_by=user
    )
    settings.READ_REPLICA_OPT_IN = ["WorkspaceMembership"]
    lagging_replica.freeze()
    grant = create_workspace_membership(
        workspace=assigned, user=user, role=Level.to_ws_role(Level.WORKSPACE_MEMBER)
    )
    grants = WorkspaceMembership.all_objects.filter(user=user)
    assert not grants.exists()

    with lagging_replica.capture() as replica_queries:
        assert authenticate(key, method="POST") == (user, None)

    assert len(replica_queries) == 0
    assert get_current_workspace() == assigned
    assert grants.using("default").get() == grant


@each_path
@pytest.mark.parametrize(
    ("level", "role_level"),
    [
        (Level.WORKSPACE_VIEWER, Level.WORKSPACE_MEMBER),
        (Level.WORKSPACE_MEMBER, Level.WORKSPACE_VIEWER),
    ],
    ids=["numeric-viewer", "numeric-member"],
)
def test_key_write_uses_numeric_workspace_level(authenticate, level, role_level):
    organization = make_organization()
    user = add_user(organization, level=Level.MEMBER)
    key = make_key(organization, user, key_type="user", user=user)
    grant = create_workspace_membership(
        workspace=key.workspace, user=user, role=Level.to_ws_role(role_level)
    )
    WorkspaceMembership.no_workspace_objects.filter(pk=grant.pk).update(level=level)

    if level == Level.WORKSPACE_VIEWER:
        with pytest.raises(PermissionDenied, match="Write access denied"):
            authenticate(key, method="POST")
    else:
        assert authenticate(key, method="POST") == (user, None)
        assert get_current_workspace() == key.workspace


@each_path
@pytest.mark.parametrize("remove_before_read", [True, False], ids=["before", "after"])
def test_key_workspace_write_requires_current_grants(
    authenticate, remove_before_read, monkeypatch
):
    org = make_organization()
    user = add_user(org, level=Level.MEMBER)
    key = make_key(org, user, key_type="user", user=user)
    create_workspace_membership(
        workspace=key.workspace,
        user=user,
        role=Level.to_ws_role(Level.WORKSPACE_VIEWER),
    )
    User.objects.filter(pk=user.pk).update(
        organization_role=Level.to_org_string(Level.ADMIN)
    )
    memberships = OrganizationMembership.all_objects.filter(user=user, organization=org)
    checking_write = False

    def classify_write(request):
        nonlocal checking_write
        checking_write = _is_workspace_write(request)
        return checking_write

    def remove_at_grant_read(execute, sql, params, many, context):
        nonlocal checking_write
        if checking_write and WorkspaceMembership._meta.db_table in sql:
            checking_write = False
            if remove_before_read:
                memberships.delete()
            result = execute(sql, params, many, context)
            if not remove_before_read:
                memberships.delete()
            return result
        return execute(sql, params, many, context)

    monkeypatch.setattr("accounts.authentication._is_workspace_write", classify_write)
    expected = NOT_A_MEMBER if remove_before_read else "Write access denied"
    with (
        connections["default"].execute_wrapper(remove_at_grant_read),
        pytest.raises(PermissionDenied, match=expected),
    ):
        authenticate(key, method="POST")
    assert not memberships.exists()


@each_path
def test_key_requires_current_org_membership_to_provision_workspace(
    authenticate, monkeypatch
):
    key, user = user_key_tenant(key_type="user", active=True)
    _unbind(key)
    memberships = OrganizationMembership.all_objects.filter(
        user=user, organization=key.organization
    )
    resolve_workspace = APIKeyAuthentication._get_requested_workspace

    def resolve_after_removal(auth, request, acting_user, organization):
        memberships.delete()
        return resolve_workspace(auth, request, acting_user, organization)

    monkeypatch.setattr(
        APIKeyAuthentication, "_get_requested_workspace", resolve_after_removal
    )
    with pytest.raises(PermissionDenied, match=NOT_A_MEMBER):
        authenticate(key)

    assert not memberships.exists()
    assert not WorkspaceMembership.all_objects.filter(
        user=user, workspace__organization=key.organization
    ).exists()


@each_path
@pytest.mark.django_db(transaction=True)
def test_key_uses_workspace_assigned_before_provisioning(authenticate):
    organization = make_organization()
    admin = add_user(organization, level=Level.ADMIN)
    user = add_user(organization, level=Level.MEMBER)
    key = make_key(organization, admin, key_type="user", user=user)
    _unbind(key)
    assigned = Workspace.no_workspace_objects.create(
        name="Assigned workspace", organization=organization, created_by=admin
    )
    worker_pid = Queue()

    def authenticated_workspace():
        try:
            with connections["default"].cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                worker_pid.put(cursor.fetchone()[0])
            assert authenticate(key) == (user, None)
            return get_current_workspace()
        finally:
            clear_workspace_context()
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            update_member_role(
                organization=organization,
                actor=admin,
                target_user_id=user.pk,
                ws_level=Level.WORKSPACE_MEMBER,
                workspace_id=assigned.pk,
            )
            result = pool.submit(authenticated_workspace)
            pid = worker_pid.get(timeout=10)
            deadline = time.monotonic() + 10
            with connections["default"].cursor() as cursor:
                while time.monotonic() < deadline:
                    cursor.execute(
                        "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [pid]
                    )
                    if cursor.fetchone()[0]:
                        break
                    assert not result.done(), "key must wait for the assignment"
                    time.sleep(0.05)
                else:
                    pytest.fail("key did not wait for the assigning transaction")
        assert result.result(timeout=10) == assigned

    grant = WorkspaceMembership.all_objects.get(user=user)
    assert grant.workspace_id == assigned.pk
    assert grant.is_active


@pytest.mark.django_db(transaction=True)
def test_key_and_session_share_first_workspace_grant():
    organization = make_organization()
    user = add_user(organization, level=Level.ADMIN)
    key = make_key(organization, user, key_type="user", user=user)
    default = key.workspace
    _unbind(key)
    membership = user.get_membership(organization)
    row = AuthToken.objects.create(
        user=user, auth_type=AuthTokenType.ACCESS, last_used_at=timezone.now()
    )
    token = generate_encrypted_message({"user_id": str(user.pk), "id": str(row.pk)})
    session = _request()
    session.META = {"HTTP_AUTHORIZATION": f"Bearer {token}"}
    worker_pid = Queue()

    def authenticate_key():
        try:
            with connections["default"].cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                worker_pid.put(cursor.fetchone()[0])
            return _header_auth(key)
        finally:
            clear_workspace_context()
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            # The session holds the account lock while it seats the user.
            assert APIKeyAuthentication().authenticate(session) == (user, token)
            assert session.workspace == default
            result = pool.submit(authenticate_key)
            pid = worker_pid.get(timeout=10)
            deadline = time.monotonic() + 10
            with connections["default"].cursor() as cursor:
                while time.monotonic() < deadline:
                    cursor.execute(
                        "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [pid]
                    )
                    if cursor.fetchone()[0]:
                        break
                    assert not result.done(), "key must wait for the session"
                    time.sleep(0.05)
                else:
                    pytest.fail("key did not wait for the session's transaction")
        assert result.result(timeout=10) == (user, None)

    grant = WorkspaceMembership.all_objects.get(user=user, workspace=default)
    assert grant.is_active
    assert grant.organization_membership == membership
    assert grant.level_or_legacy == Level.WORKSPACE_ADMIN


@each_system_key_case
def test_system_key_user(case):
    key, expected = system_key_tenant(case)

    assert api_key_user(key) == expected


@each_path
@each_system_key_case
def test_system_key_authenticates_as_its_user(authenticate, case):
    key, expected = system_key_tenant(case)

    if expected is None:
        with pytest.raises(AuthenticationFailed, match=REFUSED):
            authenticate(key)
        return
    seatless = case in SEATLESS_SYSTEM_KEY_CASES
    # A key acting as a member with no workspace seat reaches only the
    # allowlisted routes, so its user is read on one of them.
    path = USER_INFO_PATH if seatless else DATA_PATH
    first, _ = authenticate(key, path)
    clear_workspace_context()
    # The first request may add a workspace membership; the user must not move.
    second, _ = authenticate(key, path)
    clear_workspace_context()

    assert first == expected
    assert second == expected
    if seatless:
        # Any other route answers the no-workspace refusal.
        with pytest.raises(PermissionDenied) as refusal:
            authenticate(key)
        assert refusal.value.get_codes() == NO_WORKSPACE_ACCESS_CODE


@each_path
@pytest.mark.parametrize("user_deactivated", [True, False])
def test_system_key_is_refused_not_moved_to_a_later_owner(
    authenticate, user_deactivated
):
    # The earliest linked user is a Member; an Admin deactivates them, which
    # ends their membership and, without another organization, their account.
    organization = make_organization()
    earliest = add_user(organization, level=Level.MEMBER, days_old=3)
    owner = add_user(organization, level=Level.OWNER, days_old=2)
    admin = add_user(organization, level=Level.ADMIN, days_old=1)
    key = make_key(organization, admin, key_type="system")
    assert api_key_user(key) == earliest

    OrganizationMembership.no_workspace_objects.filter(
        user=earliest, organization=organization
    ).update(is_active=False)
    if user_deactivated:
        User.objects.filter(pk=earliest.pk).update(is_active=False)

    assert owner.get_membership_level(organization) == Level.OWNER
    assert api_key_user(key) is None
    with pytest.raises(AuthenticationFailed, match=REFUSED):
        authenticate(key)


@pytest.mark.parametrize("key_type", ["coding_agent", "rl_trainer"])
@pytest.mark.parametrize("active", [True, False])
def test_a_minted_key_acts_as_its_active_minter_only_when_asked(active, key_type):
    minter = User(email="minter@example.invalid", is_active=active)
    key = OrgApiKey(type=key_type, minted_by=minter)

    assert api_key_user(key, minter_acts=True) is (minter if active else None)
    assert api_key_user(key) is None


@each_path
def test_system_key_resolves_earliest_member_when_no_user_links_to_org(authenticate):
    """An org whose members all keep User.organization elsewhere still has a
    working system key acting as its earliest active OrganizationMembership."""
    other_org = make_organization()
    target_org = make_organization()
    first_member = add_user(other_org, level=Level.OWNER, days_old=5)
    later_owner = add_user(other_org, level=Level.OWNER, days_old=4)
    first_m = join(first_member, target_org, level=Level.ADMIN)
    later_m = join(later_owner, target_org, level=Level.OWNER)
    now = timezone.now()
    OrganizationMembership.no_workspace_objects.filter(pk=first_m.pk).update(
        created_at=now - timezone.timedelta(days=2)
    )
    OrganizationMembership.no_workspace_objects.filter(pk=later_m.pk).update(
        created_at=now - timezone.timedelta(days=1)
    )
    key = make_key(target_org, first_member, key_type="system")

    assert api_key_user(key) == first_member
    authenticated, _ = authenticate(key)
    assert authenticated == first_member


@each_path
@pytest.mark.parametrize(
    "refusal_kind", ["inactive_membership", "deleted_membership", "inactive_user"]
)
def test_system_key_in_invited_only_org_refuses_not_moves_to_later_owner(
    authenticate, refusal_kind
):
    """In an org with no User.organization link, deactivating or soft-deleting
    the earliest membership refuses the key rather than sliding to a later owner."""
    other_org = make_organization()
    target_org = make_organization()
    earliest = add_user(other_org, level=Level.MEMBER, days_old=5)
    later_owner = add_user(other_org, level=Level.OWNER, days_old=4)
    first_m = join(earliest, target_org, level=Level.MEMBER)
    later_m = join(later_owner, target_org, level=Level.OWNER)
    now = timezone.now()
    OrganizationMembership.no_workspace_objects.filter(pk=first_m.pk).update(
        created_at=now - timezone.timedelta(days=2)
    )
    OrganizationMembership.no_workspace_objects.filter(pk=later_m.pk).update(
        created_at=now - timezone.timedelta(days=1)
    )
    key = make_key(target_org, later_owner, key_type="system")
    assert api_key_user(key) == earliest

    if refusal_kind == "inactive_membership":
        OrganizationMembership._base_manager.filter(pk=first_m.pk).update(
            is_active=False
        )
    elif refusal_kind == "deleted_membership":
        OrganizationMembership._base_manager.filter(pk=first_m.pk).update(deleted=True)
    elif refusal_kind == "inactive_user":
        User.objects.filter(pk=earliest.pk).update(is_active=False)

    assert api_key_user(key) is None
    with pytest.raises(AuthenticationFailed, match=REFUSED):
        authenticate(key)
