"""
Multi-Organization Auth Tests — Phase 2

Tests for organization-aware authentication:
- X-Organization-Id header resolution
- Org resolution priority (header → config → FK → first membership)
- Workspace resolution within the resolved org
- orgWorkspaceMap per-org workspace memory
- Cross-org isolation (can't access org B's workspace via org A)

These are integration tests that hit the actual auth layer.
"""

import base64
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from rest_framework.test import APIClient

from accounts.authentication import (
    APIKeyAuthentication,
    LangfuseBasicAuthentication,
    generate_encrypted_message,
)
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.run_prompt import PromptTemplate
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    get_current_organization,
    get_current_workspace,
    set_workspace_context,
)
from tfc.permissions.rbac import BOUND_KEY_OTHER_WORKSPACE

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def org_primary(db):
    return Organization.objects.create(name="Primary Org")


@pytest.fixture
def org_invited(db):
    return Organization.objects.create(name="Invited Org")


@pytest.fixture
def org_no_access(db):
    return Organization.objects.create(name="No Access Org")


@pytest.fixture
def auth_user(db, org_primary, org_invited):
    """User: Owner of Primary, Member of Invited."""
    clear_workspace_context()
    set_workspace_context(organization=org_primary)
    user = User.objects.create_user(
        email="authuser@test.com",
        password="testpass123",
        name="Auth User",
        organization=org_primary,
        organization_role=OrganizationRoles.OWNER,
        config={},
    )
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org_primary,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org_invited,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    return user


@pytest.fixture
def ws_primary(db, org_primary, auth_user):
    clear_workspace_context()
    set_workspace_context(organization=org_primary)
    return Workspace.objects.create(
        name="Primary WS",
        organization=org_primary,
        is_default=True,
        is_active=True,
        created_by=auth_user,
    )


@pytest.fixture
def ws_primary_staging(db, org_primary, auth_user):
    clear_workspace_context()
    set_workspace_context(organization=org_primary)
    return Workspace.objects.create(
        name="Primary Staging",
        organization=org_primary,
        is_default=False,
        is_active=True,
        created_by=auth_user,
    )


@pytest.fixture
def ws_invited(db, org_invited, auth_user):
    clear_workspace_context()
    set_workspace_context(organization=org_invited)
    ws = Workspace.objects.create(
        name="Invited WS",
        organization=org_invited,
        is_default=True,
        is_active=True,
        created_by=auth_user,
    )
    org_mem = OrganizationMembership.no_workspace_objects.get(
        user=auth_user,
        organization=org_invited,
    )
    WorkspaceMembership.no_workspace_objects.get_or_create(
        workspace=ws,
        user=auth_user,
        defaults={
            "role": OrganizationRoles.WORKSPACE_MEMBER,
            "level": Level.WORKSPACE_MEMBER,
            "organization_membership": org_mem,
            "is_active": True,
        },
    )
    return ws


@pytest.fixture
def auth_instance():
    return APIKeyAuthentication()


def _make_request(headers=None, method="GET", path="/api/test/", query_params=None):
    """Build a mock request with the given headers and method."""
    request = MagicMock(spec=[])  # spec=[] prevents auto-attributes
    request.method = method
    request.path = path
    request.headers = headers or {}
    request.GET = query_params or {}
    request.META = {}
    return request


def _client_for(user, org, workspace, kind):
    client = APIClient()
    if kind == "session":
        row = AuthToken.no_workspace_objects.create(
            user=user,
            auth_type=AuthTokenType.ACCESS.value,
            last_used_at=timezone.now(),
            is_active=True,
        )
        token = generate_encrypted_message({"user_id": str(user.pk), "id": str(row.pk)})
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    else:
        key = OrgApiKey.no_workspace_objects.create(
            organization=org,
            workspace=workspace,
            type=kind,
            user=user if kind == "user" else None,
        )
        client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


@pytest.mark.parametrize("kind", ["session", "user"])
@pytest.mark.parametrize("scope", ["organization", "workspace"])
def test_all_explicit_selectors_must_identify_one_scope(
    auth_user, org_primary, org_invited, ws_primary, ws_primary_staging, kind, scope
):
    client = _client_for(auth_user, org_primary, ws_primary, kind)
    url = "/accounts/organizations/current/"
    param = f"{scope}_id"
    header = f"HTTP_X_{scope.upper()}_ID"
    if scope == "organization":
        target, other = org_primary.pk, org_invited.pk
    else:
        target, other = ws_primary.pk, ws_primary_staging.pk
    headers = {header: str(target)}
    if scope == "workspace":
        headers["HTTP_X_ORGANIZATION_ID"] = str(org_primary.pk)
    # Equivalent forms and repeated matching parameters are unambiguous.
    response = client.get(url, {param: [target.hex.upper(), str(target)]}, **headers)
    assert response.status_code == 200
    assert response.data["result"]["organization"]["id"] == str(org_primary.pk)

    for values in ([str(other)], [str(other), str(target)], [""], ["invalid"]):
        response = client.get(url, {param: values}, **headers)
        assert response.status_code == 403
        assert response.data["code"] == "tenant_selection_unavailable"


def test_conflicting_selection_does_not_write_in_either_organization(
    auth_user, org_primary, org_invited, ws_primary
):
    client = _client_for(auth_user, org_primary, ws_primary, "session")
    names = (org_primary.name, org_invited.name)
    response = client.patch(
        f"/accounts/organizations/update/?organization_id={org_invited.pk}",
        {"name": "Example update"},
        format="json",
        HTTP_X_ORGANIZATION_ID=str(org_primary.pk),
    )
    assert response.status_code == 403
    org_primary.refresh_from_db()
    org_invited.refresh_from_db()
    assert (org_primary.name, org_invited.name) == names


@pytest.mark.parametrize("kind", ["system", "user", "session"])
def test_organization_listing_uses_credential_scope(
    auth_user, org_primary, org_invited, ws_primary, kind
):
    client = _client_for(auth_user, org_primary, ws_primary, kind)
    response = client.get("/accounts/organizations/")
    assert response.status_code == 200
    result = response.data["result"]
    expected = {str(org_primary.pk)}
    if kind == "session":
        expected.add(str(org_invited.pk))
    assert {org["id"] for org in result["organizations"]} == expected
    assert result["total_count"] == len(expected)


@pytest.mark.parametrize("kind", ["system", "user"])
@pytest.mark.parametrize(
    "path,field",
    [
        ("/accounts/organizations/create/", "organization_name"),
        ("/accounts/organizations/new/", "name"),
    ],
)
def test_organization_keys_cannot_create_an_organization(
    auth_user, org_primary, ws_primary, kind, path, field
):
    client = _client_for(auth_user, org_primary, ws_primary, kind)
    before = Organization.objects.count()
    config = auth_user.config.copy()
    response = client.post(path, {field: "Sample group"}, format="json")
    assert response.status_code == 403
    assert Organization.objects.count() == before
    auth_user.refresh_from_db()
    assert auth_user.organization_id == org_primary.pk
    assert auth_user.config == config


def test_key_bindings_apply_to_directory_paths(
    auth_user, org_primary, org_invited, ws_primary, ws_primary_staging
):
    client = _client_for(auth_user, org_primary, ws_primary, "user")
    for ws, expected in ((ws_primary, 200), (ws_primary_staging, 403)):
        response = client.get(f"/accounts/workspace/{ws.pk}/members/")
        assert response.status_code == expected
    response = client.get(f"/model-hub/organizations/{org_invited.pk}/users/")
    assert response.status_code == 403
    assert response.data["code"] == "tenant_selection_unavailable"


@pytest.mark.parametrize("with_workspace", [False, True])
def test_select_sibling_workspace_with_system_key(
    auth_user, org_primary, ws_primary, ws_primary_staging, with_workspace
):
    # The system key acts for its whole organization; its own workspace is only
    # the default when nothing is selected.
    key_workspace = ws_primary if with_workspace else None
    client = _client_for(auth_user, org_primary, key_workspace, "system")
    response = client.get(
        "/accounts/user-info/",
        HTTP_X_WORKSPACE_ID=str(ws_primary_staging.pk),
    )
    assert response.status_code == 200
    assert response.data["default_workspace_id"] == str(ws_primary_staging.pk)


def test_bound_key_naming_a_sibling_workspace_stays_in_its_own(
    auth_user, org_primary, ws_primary, ws_primary_staging
):
    client = _client_for(auth_user, org_primary, ws_primary, "user")
    response = client.get(
        "/accounts/user-info/",
        HTTP_X_WORKSPACE_ID=str(ws_primary_staging.pk),
    )
    assert response.status_code == 200
    assert response.data["default_workspace_id"] == str(ws_primary.pk)


@pytest.mark.parametrize("named_by", ["header", "query"])
def test_bound_key_naming_another_workspace_reads_and_writes_its_own(
    auth_user, org_primary, ws_primary, ws_primary_staging, named_by
):
    """A bound key naming another workspace reads and writes in its own."""
    own = PromptTemplate.no_workspace_objects.create(
        name="Own prompt", organization=org_primary, workspace=ws_primary
    )
    other = PromptTemplate.no_workspace_objects.create(
        name="Other prompt", organization=org_primary, workspace=ws_primary_staging
    )
    # The key is bound to the default workspace; each request names the other one.
    client = _client_for(auth_user, org_primary, ws_primary, "user")
    url = "/model-hub/prompt-templates/"
    selection = {}
    if named_by == "header":
        selection["HTTP_X_WORKSPACE_ID"] = str(ws_primary_staging.pk)
    else:
        url = f"{url}?workspace_id={ws_primary_staging.pk}"

    listed = client.get(url, **selection)

    assert listed.status_code == 200, listed.data
    listed_ids = {row["id"] for row in listed.data["results"]}
    assert str(own.pk) in listed_ids
    assert str(other.pk) not in listed_ids

    clear_workspace_context()
    created = client.post(url, {"name": "Key prompt"}, format="json", **selection)

    assert created.status_code == 201, created.data
    row = PromptTemplate.no_workspace_objects.get(pk=created.data["id"])
    assert row.workspace_id == ws_primary.pk
    staging = PromptTemplate.no_workspace_objects.filter(workspace=ws_primary_staging)
    assert list(staging) == [other]


def _seat(membership, workspace):
    """Give the member of ``membership`` a Member seat in ``workspace``."""
    WorkspaceMembership.no_workspace_objects.create(
        workspace=workspace,
        user=membership.user,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=membership,
    )


def test_bound_key_lists_no_members_of_another_workspace(
    auth_user, org_primary, ws_primary, ws_primary_staging
):
    """A bound key that asks for another workspace's member list is refused
    and is shown none of its members; its own workspace's list still answers."""
    other_member = User.objects.create_user(
        email="other-workspace-member@futureagi.com",
        password="testpassword123",
        name="Other Workspace Member",
        organization=org_primary,
        # A role the list does not include everywhere, so only the seat lists
        # this member.
        organization_role=OrganizationRoles.WORKSPACE_MEMBER,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=other_member,
        organization=org_primary,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    _seat(membership, ws_primary_staging)
    client = _client_for(auth_user, org_primary, ws_primary, "user")

    refused = client.get(f"/accounts/user/list/?workspace_id={ws_primary_staging.pk}")

    assert refused.status_code == 403, refused.data
    assert BOUND_KEY_OTHER_WORKSPACE in str(refused.data)
    assert other_member.email not in refused.content.decode()

    clear_workspace_context()
    own = client.get(f"/accounts/user/list/?workspace_id={ws_primary.pk}")

    assert own.status_code == 200, own.data
    assert other_member.email not in own.content.decode()


def test_bound_key_cannot_switch_the_saved_workspace_to_another(
    auth_user, org_primary, ws_primary, ws_primary_staging
):
    """A bound key that switches to another workspace is refused and leaves
    the person's saved workspaces as they were; switching to its own
    workspace answers."""
    client = _client_for(auth_user, org_primary, ws_primary, "user")
    before = User.objects.get(pk=auth_user.pk).config

    refused = client.post(
        "/accounts/workspace/switch/",
        {"new_workspace_id": str(ws_primary_staging.pk)},
        format="json",
    )

    assert refused.status_code == 403, refused.data
    assert BOUND_KEY_OTHER_WORKSPACE in str(refused.data)
    assert User.objects.get(pk=auth_user.pk).config == before

    clear_workspace_context()
    own = client.post(
        "/accounts/workspace/switch/",
        {"new_workspace_id": str(ws_primary.pk)},
        format="json",
    )

    assert own.status_code == 200, own.data


def test_system_key_selects_only_a_workspace_its_user_can_use(
    auth_user, org_primary, ws_primary, ws_primary_staging
):
    """The system key may select only a workspace its user can use."""
    # The key's user is a Member with a seat in the key's own workspace only.
    membership = OrganizationMembership.no_workspace_objects.get(
        user=auth_user, organization=org_primary
    )
    membership.role = OrganizationRoles.MEMBER
    membership.level = Level.MEMBER
    membership.save()
    _seat(membership, ws_primary)
    client = _client_for(auth_user, org_primary, ws_primary, "system")
    selection = {"HTTP_X_WORKSPACE_ID": str(ws_primary_staging.pk)}

    response = client.get("/accounts/user-info/", **selection)

    assert response.status_code == 403, response.data
    assert response.data["code"] == "permission_denied"
    assert response.data["detail"] == "Access denied to this workspace"

    _seat(membership, ws_primary_staging)
    response = client.get("/accounts/user-info/", **selection)

    assert response.status_code == 200, response.data
    assert response.data["default_workspace_id"] == str(ws_primary_staging.pk)


def test_system_key_default_is_its_workspace_only_while_active(
    auth_instance, auth_user, org_primary, ws_primary, ws_primary_staging
):
    """With no selection, the system key uses its workspace only while active."""
    key = OrgApiKey.no_workspace_objects.create(
        organization=org_primary, workspace=ws_primary_staging, type="system"
    )
    pair = {"X-Api-Key": key.api_key, "X-Secret-Key": key.secret_key}

    request = _make_request(headers=dict(pair))
    assert auth_instance.authenticate(request) == (auth_user, None)
    assert request.workspace.pk == ws_primary_staging.pk

    Workspace.no_workspace_objects.filter(pk=ws_primary_staging.pk).update(
        is_active=False
    )
    clear_workspace_context()
    request = _make_request(headers=dict(pair))
    auth_instance.authenticate(request)

    # The user's default workspace answers instead of the inactive one.
    assert request.workspace.pk == ws_primary.pk


@pytest.mark.parametrize("scope", ["organization", "workspace"])
def test_leftover_selection_is_refused_outside_self_service_routes(
    org_primary, ws_primary, scope
):
    """A leftover selection from someone in no organization is refused, except on
    the routes where they manage their own account and sign-in."""
    user = User.objects.create_user(
        email="departed@test.com",
        password="testpass123",
        name="Departed",
        organization=org_primary,
        organization_role=OrganizationRoles.MEMBER,
        config={},
    )
    # They have left the organization that their selection still names.
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=org_primary,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
    )
    client = _client_for(user, None, None, "session")
    target = org_primary if scope == "organization" else ws_primary
    selection = {f"HTTP_X_{scope.upper()}_ID": str(target.pk)}
    assert client.get("/accounts/organizations/").status_code == 200

    response = client.get("/accounts/organizations/", **selection)

    assert response.status_code == 403, response.data
    assert response.data["code"] == "tenant_selection_unavailable"
    assert response.data["detail"] == f"Access denied to this {scope}"

    response = client.get("/accounts/user-info/", **selection)

    assert response.status_code == 200, response.data
    assert response.data["requires_org_setup"] is True


# ---------------------------------------------------------------------------
# authenticate tests
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestAPIKeyAuthentication:
    def test_deleted_api_key_is_rejected(self, auth_instance, auth_user, org_primary):
        key = OrgApiKey.no_workspace_objects.create(
            name="Deleted API auth key",
            organization=org_primary,
            type="user",
            user=auth_user,
            deleted=True,
        )
        request = _make_request(
            headers={
                "X-Api-Key": key.api_key,
                "X-Secret-Key": key.secret_key,
            }
        )

        with pytest.raises(AuthenticationFailed):
            auth_instance.authenticate(request)

    def test_deleted_basic_api_key_is_rejected(self, auth_user, org_primary):
        key = OrgApiKey.no_workspace_objects.create(
            name="Deleted basic auth key",
            organization=org_primary,
            type="user",
            user=auth_user,
            deleted=True,
        )
        encoded = base64.b64encode(f"{key.api_key}:{key.secret_key}".encode()).decode(
            "ascii"
        )
        request = _make_request()
        request.META = {"HTTP_AUTHORIZATION": f"Basic {encoded}"}

        with pytest.raises(AuthenticationFailed):
            LangfuseBasicAuthentication().authenticate(request)

    def test_expired_api_key_is_rejected(self, auth_instance, auth_user, org_primary):
        key = OrgApiKey.no_workspace_objects.create(
            name="Expired API auth key",
            organization=org_primary,
            type="user",
            user=auth_user,
            expires_at=timezone.now() - timedelta(days=1),
        )
        request = _make_request(
            headers={
                "X-Api-Key": key.api_key,
                "X-Secret-Key": key.secret_key,
            }
        )

        with pytest.raises(AuthenticationFailed, match="API key has expired") as exc:
            auth_instance.authenticate(request)

        assert exc.value.get_codes() == "api_key_expired"
        key.refresh_from_db()
        assert key.enabled is False

    def test_expired_basic_api_key_is_rejected(self, auth_user, org_primary):
        key = OrgApiKey.no_workspace_objects.create(
            name="Expired basic auth key",
            organization=org_primary,
            type="user",
            user=auth_user,
            expires_at=timezone.now() - timedelta(days=1),
        )
        encoded = base64.b64encode(f"{key.api_key}:{key.secret_key}".encode()).decode(
            "ascii"
        )
        request = _make_request()
        request.META = {"HTTP_AUTHORIZATION": f"Basic {encoded}"}

        with pytest.raises(AuthenticationFailed, match="API key has expired") as exc:
            LangfuseBasicAuthentication().authenticate(request)

        assert exc.value.get_codes() == "api_key_expired"
        key.refresh_from_db()
        assert key.enabled is False

    def test_expired_api_key_message_persists_after_auto_disable(
        self, auth_instance, auth_user, org_primary
    ):
        """The "expired" message must not degrade to a generic one once the
        key gets auto-disabled — otherwise only the first request after
        expiry is diagnosable and every retry looks like a wrong key."""
        key = OrgApiKey.no_workspace_objects.create(
            name="Repeatedly expired key",
            organization=org_primary,
            type="user",
            user=auth_user,
            expires_at=timezone.now() - timedelta(days=1),
        )
        request = _make_request(
            headers={
                "X-Api-Key": key.api_key,
                "X-Secret-Key": key.secret_key,
            }
        )

        with pytest.raises(AuthenticationFailed, match="API key has expired"):
            auth_instance.authenticate(request)

        # Second attempt, after auto-disable — still "expired", not
        # "Invalid API key or secret key".
        with pytest.raises(AuthenticationFailed, match="API key has expired") as exc:
            auth_instance.authenticate(request)
        assert exc.value.get_codes() == "api_key_expired"

    def test_api_key_with_future_expiry_authenticates(
        self, auth_instance, auth_user, org_primary
    ):
        key = OrgApiKey.no_workspace_objects.create(
            name="Future expiry key",
            organization=org_primary,
            type="user",
            user=auth_user,
            expires_at=timezone.now() + timedelta(days=1),
        )
        request = _make_request(
            headers={
                "X-Api-Key": key.api_key,
                "X-Secret-Key": key.secret_key,
            }
        )

        user, _ = auth_instance.authenticate(request)

        assert user == auth_user
        assert request.org_api_key == key

    def test_api_key_without_expiry_authenticates(
        self, auth_instance, auth_user, org_primary
    ):
        key = OrgApiKey.no_workspace_objects.create(
            name="No expiry key",
            organization=org_primary,
            type="user",
            user=auth_user,
        )
        assert key.expires_at is None
        request = _make_request(
            headers={
                "X-Api-Key": key.api_key,
                "X-Secret-Key": key.secret_key,
            }
        )

        user, _ = auth_instance.authenticate(request)

        assert user == auth_user

    def test_basic_api_key_with_future_expiry_authenticates(
        self, auth_user, org_primary
    ):
        key = OrgApiKey.no_workspace_objects.create(
            name="Future expiry basic key",
            organization=org_primary,
            type="user",
            user=auth_user,
            expires_at=timezone.now() + timedelta(days=1),
        )
        encoded = base64.b64encode(f"{key.api_key}:{key.secret_key}".encode()).decode(
            "ascii"
        )
        request = _make_request()
        request.META = {"HTTP_AUTHORIZATION": f"Basic {encoded}"}

        user, _ = LangfuseBasicAuthentication().authenticate(request)

        assert user == auth_user

    def test_disabled_non_expired_api_key_is_rejected(
        self, auth_instance, auth_user, org_primary
    ):
        key = OrgApiKey.no_workspace_objects.create(
            name="Manually disabled key",
            organization=org_primary,
            type="user",
            user=auth_user,
            enabled=False,
        )
        request = _make_request(
            headers={
                "X-Api-Key": key.api_key,
                "X-Secret-Key": key.secret_key,
            }
        )

        with pytest.raises(AuthenticationFailed, match="API key is disabled"):
            auth_instance.authenticate(request)

    def test_disabled_non_expired_basic_api_key_is_rejected(
        self, auth_user, org_primary
    ):
        key = OrgApiKey.no_workspace_objects.create(
            name="Manually disabled basic key",
            organization=org_primary,
            type="user",
            user=auth_user,
            enabled=False,
        )
        encoded = base64.b64encode(f"{key.api_key}:{key.secret_key}".encode()).decode(
            "ascii"
        )
        request = _make_request()
        request.META = {"HTTP_AUTHORIZATION": f"Basic {encoded}"}

        with pytest.raises(AuthenticationFailed, match="API key is disabled"):
            LangfuseBasicAuthentication().authenticate(request)


# ---------------------------------------------------------------------------
# _reject_if_expired tests
# ---------------------------------------------------------------------------


class TestRejectIfExpired:
    """Tests for APIKeyAuthentication._reject_if_expired()."""

    def test_no_expiry_is_a_noop(self, auth_instance, auth_user, org_primary):
        key = OrgApiKey.no_workspace_objects.create(
            name="Never expires key",
            organization=org_primary,
            type="user",
            user=auth_user,
        )
        assert key.expires_at is None

        auth_instance._reject_if_expired(key)  # should not raise

        key.refresh_from_db()
        assert key.enabled is True

    def test_future_expiry_is_a_noop(self, auth_instance, auth_user, org_primary):
        key = OrgApiKey.no_workspace_objects.create(
            name="Not yet expired key",
            organization=org_primary,
            type="user",
            user=auth_user,
            expires_at=timezone.now() + timedelta(days=1),
        )

        auth_instance._reject_if_expired(key)  # should not raise

        key.refresh_from_db()
        assert key.enabled is True

    def test_past_expiry_raises_and_disables_key(
        self, auth_instance, auth_user, org_primary
    ):
        key = OrgApiKey.no_workspace_objects.create(
            name="Expired key",
            organization=org_primary,
            type="user",
            user=auth_user,
            expires_at=timezone.now() - timedelta(seconds=1),
        )

        with pytest.raises(AuthenticationFailed, match="API key has expired"):
            auth_instance._reject_if_expired(key)

        key.refresh_from_db()
        assert key.enabled is False

    def test_already_disabled_expired_key_is_not_written_again(
        self, auth_instance, auth_user, org_primary
    ):
        """Retries against an expired key must not each cost an UPDATE."""
        key = OrgApiKey.no_workspace_objects.create(
            name="Expired and disabled key",
            organization=org_primary,
            type="user",
            user=auth_user,
            enabled=False,
            expires_at=timezone.now() - timedelta(days=1),
        )

        with patch.object(OrgApiKey, "save") as save:
            with pytest.raises(AuthenticationFailed, match="API key has expired"):
                auth_instance._reject_if_expired(key)

        save.assert_not_called()


# ---------------------------------------------------------------------------
# _resolve_organization tests
# ---------------------------------------------------------------------------


class TestResolveOrganization:
    """Tests for APIKeyAuthentication._resolve_organization()."""

    def test_header_takes_priority(
        self, auth_instance, auth_user, org_primary, org_invited
    ):
        """X-Organization-Id header overrides everything."""
        # User's config points to Primary, but header says Invited
        auth_user.config["currentOrganizationId"] = str(org_primary.id)
        auth_user.save(update_fields=["config"])

        request = _make_request(headers={"X-Organization-Id": str(org_invited.id)})
        org = auth_instance._resolve_organization(request, auth_user)
        assert org.id == org_invited.id

    def test_config_used_when_no_header(self, auth_instance, auth_user, org_invited):
        """Falls back to user.config['currentOrganizationId'] when no header."""
        auth_user.config["currentOrganizationId"] = str(org_invited.id)
        auth_user.save(update_fields=["config"])

        request = _make_request()
        org = auth_instance._resolve_organization(request, auth_user)
        assert org.id == org_invited.id

    def test_first_membership_when_no_header_no_config(self, auth_instance, auth_user):
        """Falls back to first active membership when no header/config."""
        request = _make_request()
        org = auth_instance._resolve_organization(request, auth_user)
        # Should resolve to any active membership's org
        assert org is not None
        assert OrganizationMembership.no_workspace_objects.filter(
            user=auth_user, organization=org, is_active=True
        ).exists()

    def test_first_membership_when_no_fk(self, db, auth_instance, org_invited):
        """User with no FK gets first active membership's org."""
        clear_workspace_context()
        user = User.objects.create_user(
            email="nofk@test.com",
            password="testpass123",
            name="No FK User",
            organization=None,
            config={},
        )
        OrganizationMembership.no_workspace_objects.create(
            user=user,
            organization=org_invited,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=True,
        )

        request = _make_request()
        org = auth_instance._resolve_organization(request, user)
        assert org.id == org_invited.id

    def test_returns_none_when_no_org_at_all(self, db, auth_instance):
        """User with no FK and no memberships gets None."""
        user = User.objects.create_user(
            email="orphan@test.com",
            password="testpass123",
            name="Orphan",
            config={},
        )
        request = _make_request()
        org = auth_instance._resolve_organization(request, user)
        assert org is None

    @pytest.mark.parametrize("value", ["", "not-an-id", "0" * 32])
    def test_invalid_header_is_refused(self, auth_instance, auth_user, value):
        request = _make_request(headers={"X-Organization-Id": value})
        with pytest.raises(PermissionDenied):
            auth_instance._resolve_organization(request, auth_user)

    def test_no_access_org_in_header_is_refused(
        self, auth_instance, auth_user, org_no_access
    ):
        request = _make_request(headers={"X-Organization-Id": str(org_no_access.id)})
        with pytest.raises(PermissionDenied):
            auth_instance._resolve_organization(request, auth_user)

    def test_stale_config_falls_through(self, auth_instance, auth_user):
        """Stale org in config (deleted) falls through to first membership."""
        auth_user.config["currentOrganizationId"] = (
            "00000000-0000-0000-0000-999999999999"
        )
        auth_user.save(update_fields=["config"])

        request = _make_request()
        org = auth_instance._resolve_organization(request, auth_user)
        # Should resolve to any active membership's org
        assert org is not None
        assert OrganizationMembership.no_workspace_objects.filter(
            user=auth_user, organization=org, is_active=True
        ).exists()

    def test_query_param_works(self, auth_instance, auth_user, org_invited):
        """organization_id query param is also supported."""
        request = _make_request(query_params={"organization_id": str(org_invited.id)})
        org = auth_instance._resolve_organization(request, auth_user)
        assert org.id == org_invited.id

    def test_api_key_org_takes_priority(self, auth_instance, auth_user, org_invited):
        """API key's organization overrides everything."""
        request = _make_request(headers={"X-Organization-Id": str(org_invited.id)})
        mock_api_key = MagicMock()
        mock_api_key.organization = org_invited
        mock_api_key.organization_id = org_invited.id
        request.org_api_key = mock_api_key

        org = auth_instance._resolve_organization(request, auth_user)
        assert org.id == org_invited.id


# ---------------------------------------------------------------------------
# _get_requested_workspace tests
# ---------------------------------------------------------------------------


class TestGetRequestedWorkspace:
    """Tests for _get_requested_workspace with org parameter."""

    def test_workspace_header_within_org(
        self, auth_instance, auth_user, org_primary, ws_primary
    ):
        """X-Workspace-Id resolves within the given org."""
        request = _make_request(headers={"X-Workspace-Id": str(ws_primary.id)})
        ws = auth_instance._get_requested_workspace(request, auth_user, org_primary)
        assert ws.id == ws_primary.id

    def test_workspace_header_wrong_org_is_refused(
        self, auth_instance, auth_user, org_primary, ws_invited
    ):
        request = _make_request(headers={"X-Workspace-Id": str(ws_invited.id)})
        with pytest.raises(PermissionDenied):
            auth_instance._get_requested_workspace(request, auth_user, org_primary)

    def test_no_header_returns_none(self, auth_instance, auth_user, org_primary):
        request = _make_request()
        ws = auth_instance._get_requested_workspace(request, auth_user, org_primary)
        assert ws is None

    @pytest.mark.parametrize("value", ["", "not-an-id", "0" * 32])
    def test_invalid_workspace_is_refused(
        self, auth_instance, auth_user, org_primary, value
    ):
        request = _make_request(headers={"X-Workspace-Id": value})
        with pytest.raises(PermissionDenied):
            auth_instance._get_requested_workspace(request, auth_user, org_primary)


# ---------------------------------------------------------------------------
# _get_user_default_workspace tests
# ---------------------------------------------------------------------------


class TestGetUserDefaultWorkspace:
    """Tests for _get_user_default_workspace with org parameter."""

    def test_org_workspace_map_preferred(
        self, auth_instance, auth_user, org_primary, ws_primary, ws_primary_staging
    ):
        """orgWorkspaceMap takes priority over legacy config."""
        auth_user.config["orgWorkspaceMap"] = {
            str(org_primary.id): str(ws_primary_staging.id)
        }
        auth_user.config["currentWorkspaceId"] = str(ws_primary.id)
        auth_user.save(update_fields=["config"])

        ws = auth_instance._get_user_default_workspace(auth_user, org_primary)
        assert ws.id == ws_primary_staging.id

    def test_legacy_config_fallback(
        self, auth_instance, auth_user, org_primary, ws_primary
    ):
        """Legacy currentWorkspaceId used when orgWorkspaceMap has no entry."""
        auth_user.config["currentWorkspaceId"] = str(ws_primary.id)
        auth_user.save(update_fields=["config"])

        ws = auth_instance._get_user_default_workspace(auth_user, org_primary)
        assert ws.id == ws_primary.id

    def test_legacy_config_wrong_org_ignored(
        self, auth_instance, auth_user, org_invited, ws_primary, ws_invited
    ):
        """Legacy workspace from different org is not used for this org."""
        auth_user.config["currentWorkspaceId"] = str(ws_primary.id)
        auth_user.save(update_fields=["config"])

        ws = auth_instance._get_user_default_workspace(auth_user, org_invited)
        # Should get invited org's default workspace, not primary's
        assert ws.id == ws_invited.id

    def test_member_of_invited_org_does_not_bootstrap_it(
        self, auth_instance, auth_user, org_invited
    ):
        # The workspace list is a route a member with no seat still reaches.
        request = _make_request(
            headers={"X-Organization-Id": str(org_invited.id)},
            path="/accounts/workspace/list/",
        )
        auth_instance._set_workspace_context(request, auth_user)

        assert request.organization == org_invited
        assert request.workspace is None
        assert request.no_workspace_access is True
        assert not Workspace.objects.filter(organization=org_invited).exists()
        assert not WorkspaceMembership.no_workspace_objects.filter(
            user=auth_user, workspace__organization=org_invited
        ).exists()

    def test_returns_none_when_no_org(self, auth_instance, auth_user):
        ws = auth_instance._get_user_default_workspace(auth_user, None)
        assert ws is None


# ---------------------------------------------------------------------------
# Full _set_workspace_context integration tests
# ---------------------------------------------------------------------------


class TestSetWorkspaceContextIntegration:
    """Integration tests for the full _set_workspace_context flow."""

    def test_org_header_sets_context(
        self, auth_instance, auth_user, org_invited, ws_invited
    ):
        """X-Organization-Id header correctly sets request.organization."""
        request = _make_request(
            headers={
                "X-Organization-Id": str(org_invited.id),
                "X-Workspace-Id": str(ws_invited.id),
            }
        )
        auth_instance._set_workspace_context(request, auth_user)

        assert request.organization.id == org_invited.id
        assert request.workspace.id == ws_invited.id

    def test_default_org_resolution(
        self, auth_instance, auth_user, org_primary, ws_primary
    ):
        """Config org → resolves to that org + default workspace."""
        # Set config to org_primary (as login flow would)
        auth_user.config["currentOrganizationId"] = str(org_primary.id)
        auth_user.save(update_fields=["config"])

        request = _make_request()
        auth_instance._set_workspace_context(request, auth_user)

        assert request.organization.id == org_primary.id
        assert request.workspace is not None

    def test_thread_local_matches_request(
        self, auth_instance, auth_user, org_invited, ws_invited
    ):
        """Thread-local context matches request attributes."""
        request = _make_request(
            headers={
                "X-Organization-Id": str(org_invited.id),
                "X-Workspace-Id": str(ws_invited.id),
            }
        )
        auth_instance._set_workspace_context(request, auth_user)

        assert get_current_organization().id == org_invited.id
        assert get_current_workspace().id == ws_invited.id

    def test_workspace_cross_org_rejected(
        self, auth_instance, auth_user, org_primary, ws_invited
    ):
        """Workspace from Org B rejected when Org A is current."""
        request = _make_request(
            headers={
                "X-Organization-Id": str(org_primary.id),
                "X-Workspace-Id": str(ws_invited.id),  # belongs to invited, not primary
            }
        )
        with pytest.raises(PermissionDenied):
            auth_instance._set_workspace_context(request, auth_user)

    def test_orgless_user_gets_none_under_accounts(self, db, auth_instance):
        """User with no org at all gets None for both on an /accounts/ read."""
        user = User.objects.create_user(
            email="noorg@test.com",
            password="testpass123",
            name="No Org",
            config={},
        )
        request = _make_request(path="/accounts/organizations/")
        auth_instance._set_workspace_context(request, user)

        assert request.organization is None
        assert request.workspace is None

        request = _make_request(
            path="/accounts/organizations/",
            headers={"X-Workspace-Id": "0" * 32},
        )
        with pytest.raises(PermissionDenied):
            auth_instance._set_workspace_context(request, user)

    def test_orgless_user_is_refused_a_read_outside_accounts(self, db, auth_instance):
        user = User.objects.create_user(
            email="noorg-read@test.com",
            password="testpass123",
            name="No Org",
            config={},
        )

        with pytest.raises(PermissionDenied):
            auth_instance._set_workspace_context(_make_request(), user)

    def test_config_org_switches_workspace_context(
        self, auth_instance, auth_user, org_invited, ws_invited
    ):
        """User with config pointing to Invited org gets Invited workspace."""
        auth_user.config["currentOrganizationId"] = str(org_invited.id)
        auth_user.config["orgWorkspaceMap"] = {str(org_invited.id): str(ws_invited.id)}
        auth_user.save(update_fields=["config"])

        request = _make_request()
        auth_instance._set_workspace_context(request, auth_user)

        assert request.organization.id == org_invited.id
        assert request.workspace.id == ws_invited.id


# ---------------------------------------------------------------------------
# E2E Scenarios
# ---------------------------------------------------------------------------


class TestE2EAuthScenarios:
    """End-to-end auth scenarios for multi-org."""

    def test_scenario_two_tabs_different_orgs(
        self, auth_instance, auth_user, org_primary, org_invited, ws_primary, ws_invited
    ):
        """
        Scenario: User has two browser tabs open.
        Tab 1 sends X-Organization-Id for Primary.
        Tab 2 sends X-Organization-Id for Invited.
        Each should resolve independently.
        """
        # Tab 1
        request1 = _make_request(
            headers={
                "X-Organization-Id": str(org_primary.id),
                "X-Workspace-Id": str(ws_primary.id),
            }
        )
        auth_instance._set_workspace_context(request1, auth_user)
        assert request1.organization.id == org_primary.id
        assert request1.workspace.id == ws_primary.id

        clear_workspace_context()

        # Tab 2
        request2 = _make_request(
            headers={
                "X-Organization-Id": str(org_invited.id),
                "X-Workspace-Id": str(ws_invited.id),
            }
        )
        auth_instance._set_workspace_context(request2, auth_user)
        assert request2.organization.id == org_invited.id
        assert request2.workspace.id == ws_invited.id

    def test_scenario_user_removed_during_session(
        self, auth_instance, auth_user, org_invited, org_primary, ws_primary
    ):
        """
        The explicit org is refused after removal, even with another membership.
        """
        # Deactivate invited membership
        membership = OrganizationMembership.no_workspace_objects.get(
            user=auth_user, organization=org_invited
        )
        membership.is_active = False
        membership.save()

        request = _make_request(headers={"X-Organization-Id": str(org_invited.id)})
        with pytest.raises(PermissionDenied):
            auth_instance._set_workspace_context(request, auth_user)

    def test_scenario_fresh_login_uses_last_org(
        self, auth_instance, auth_user, org_invited, ws_invited
    ):
        """
        Scenario: User logs in (no headers). Their config has
        currentOrganizationId from last session. Should use it.
        """
        auth_user.config["currentOrganizationId"] = str(org_invited.id)
        auth_user.config["orgWorkspaceMap"] = {str(org_invited.id): str(ws_invited.id)}
        auth_user.save(update_fields=["config"])

        request = _make_request()
        auth_instance._set_workspace_context(request, auth_user)

        assert request.organization.id == org_invited.id
        assert request.workspace.id == ws_invited.id

    def test_scenario_org_workspace_map_memory(
        self,
        auth_instance,
        auth_user,
        org_primary,
        org_invited,
        ws_primary,
        ws_primary_staging,
        ws_invited,
    ):
        """
        Scenario: User switches between orgs. Each org remembers
        the last-used workspace via orgWorkspaceMap.
        """
        auth_user.config["orgWorkspaceMap"] = {
            str(org_primary.id): str(ws_primary_staging.id),
            str(org_invited.id): str(ws_invited.id),
        }
        auth_user.save(update_fields=["config"])

        # Request to primary org
        request1 = _make_request(headers={"X-Organization-Id": str(org_primary.id)})
        auth_instance._set_workspace_context(request1, auth_user)
        assert request1.workspace.id == ws_primary_staging.id

        clear_workspace_context()

        # Request to invited org
        request2 = _make_request(headers={"X-Organization-Id": str(org_invited.id)})
        auth_instance._set_workspace_context(request2, auth_user)
        assert request2.workspace.id == ws_invited.id


# ---------------------------------------------------------------------------
# Codes the web app recovers from when a scope is taken away mid-session
# ---------------------------------------------------------------------------


def test_revoked_workspace_seat_is_refused_as_workspace_unavailable(
    auth_user, org_invited, ws_invited
):
    """A member whose seat in the selected workspace is removed while the tab is
    open gets the code the web app moves the tab on from."""
    clear_workspace_context()
    set_workspace_context(organization=org_invited)
    revoked = Workspace.objects.create(
        name="Invited Revoked",
        organization=org_invited,
        is_default=False,
        is_active=True,
        created_by=auth_user,
    )
    seat = WorkspaceMembership.no_workspace_objects.create(
        workspace=revoked,
        user=auth_user,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=OrganizationMembership.no_workspace_objects.get(
            user=auth_user, organization=org_invited
        ),
        is_active=True,
    )
    client = _client_for(auth_user, None, None, "session")
    selection = {
        "HTTP_X_ORGANIZATION_ID": str(org_invited.pk),
        "HTTP_X_WORKSPACE_ID": str(revoked.pk),
    }
    url = "/accounts/organizations/current/"
    assert client.get(url, **selection).status_code == 200

    seat.is_active = False
    seat.save()

    def assert_moves_the_tab_on():
        for response in (
            client.get(url, **selection),
            client.post(url, {}, **selection),
        ):
            assert response.status_code == 403, response.data
            assert response.data["code"] == "workspace_unavailable"
            assert response.data["detail"] == "Access denied to this workspace"

    assert_moves_the_tab_on()
    # The start-up read keeps its own answer; the web app signs the tab out.
    response = client.get("/accounts/user-info/", **selection)
    assert response.status_code == 403, response.data
    assert response.data["code"] == "permission_denied"

    # Losing the last seat too still moves the tab on; only the start-up read
    # answers that the selection alone is unavailable.
    WorkspaceMembership.no_workspace_objects.filter(user=auth_user).update(
        is_active=False
    )
    assert_moves_the_tab_on()
    response = client.get("/accounts/user-info/", **selection)
    assert response.status_code == 403, response.data
    assert response.data["code"] == "tenant_selection_unavailable"


def test_user_in_no_organization_is_refused_as_no_active_organization(
    db, auth_instance
):
    """Someone whose last organization membership is removed gets the code that
    opens the organization-removed screen, for reads and writes alike."""
    user = User.objects.create_user(
        email="orgless-code@test.com",
        password="testpass123",
        name="No Org",
        config={},
    )
    for request in (
        _make_request(),
        _make_request(method="POST", path="/accounts/organizations/current/"),
    ):
        with pytest.raises(PermissionDenied) as exc_info:
            auth_instance._set_workspace_context(request, user)
        assert exc_info.value.get_codes() == "no_active_organization"


@pytest.mark.parametrize("deleted_in", ["home", "another"])
def test_only_a_deleted_home_membership_ends_the_legacy_home_organization(
    auth_instance, org_primary, org_invited, deleted_in
):
    """An account whose one membership, in its home organization, is soft-deleted
    is in no organization. A soft-deleted one elsewhere, such as a cancelled
    invite, leaves a legacy account in its home organization."""
    user = User.objects.create_user(
        email="deleted-membership@test.com",
        password="testpass123",
        name="Deleted Membership",
        organization=org_primary,
        organization_role=OrganizationRoles.MEMBER,
        config={},
    )
    OrganizationMembership._base_manager.create(
        user=user,
        organization=org_primary if deleted_in == "home" else org_invited,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
        deleted=True,
        deleted_at=timezone.now(),
    )
    account_page = _make_request(path="/accounts/organizations/")

    if deleted_in == "another":
        assert auth_instance._resolve_organization(account_page, user) == org_primary
        return
    auth_instance._set_workspace_context(account_page, user)
    assert account_page.organization is None
    assert account_page.workspace is None
    with pytest.raises(PermissionDenied) as exc_info:
        auth_instance._set_workspace_context(_make_request(), user)
    assert exc_info.value.get_codes() == "no_active_organization"
