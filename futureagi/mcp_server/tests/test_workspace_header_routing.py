"""Which workspace an API key's MCP request acts in when a workspace header is sent."""

from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
from asgiref.sync import sync_to_async
from django.utils import timezone
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace
from accounts.services.workspace_membership import create_workspace_membership
from accounts.tests._api_key_tenant import add_user, join, make_key, make_organization
from mcp_server import mcp_app
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _reset_request_context():
    yield
    mcp_app._clear_context()
    clear_workspace_context()


def _workspace(organization, user, *, name, is_active=True):
    return Workspace.no_workspace_objects.create(
        name=name,
        organization=organization,
        created_by=user,
        is_active=is_active,
        is_default=False,
    )


def _grant(user, workspace, *, level=Level.WORKSPACE_MEMBER):
    """An active membership of ``workspace`` for ``user``."""
    return create_workspace_membership(
        workspace=workspace,
        user=user,
        role=Level.to_ws_role(level),
        level=level,
        is_active=True,
    )


def _unbind(key):
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=None)
    key.refresh_from_db()


def _tenant(*, bound):
    """An owner, its key (bound to the default workspace or not), and workspaces."""
    organization = make_organization()
    owner = add_user(organization, level=Level.OWNER)
    key = make_key(organization, owner, key_type="mcp", user=owner)
    default = key.workspace
    if not bound:
        _unbind(key)
    other = _workspace(organization, owner, name="Second workspace")
    return organization, owner, key, default, other


def _member_tenant(*, grant_default=True):
    """An unbound Member key, optionally in the default workspace."""
    organization = make_organization()
    owner = add_user(organization, level=Level.OWNER)
    member = add_user(organization, level=Level.MEMBER)
    key = make_key(organization, owner, key_type="mcp", user=member)
    if grant_default:
        _grant(member, key.workspace)
    _unbind(key)
    other = _workspace(organization, owner, name="Second workspace")
    return organization, member, key, other


def _joined_foreign_workspace(user):
    """A workspace in another organization that ``user`` also belongs to.

    The user is an active Owner there and a member of the workspace, so the
    user may use it; only the key's organization rules it out.
    """
    foreign_org = make_organization()
    join(user, foreign_org, level=Level.OWNER)
    workspace = _workspace(foreign_org, user, name="Joined foreign")
    _grant(user, workspace, level=Level.WORKSPACE_ADMIN)
    return workspace


def _soft_deleted_workspace(organization, user):
    """An active workspace of ``organization`` that has been soft-deleted."""
    workspace = _workspace(organization, user, name="Soft-deleted")
    Workspace.no_workspace_objects.filter(pk=workspace.pk).update(
        deleted=True, deleted_at=timezone.now()
    )
    return workspace


def _authenticate(key, workspace_id):
    return mcp_app._authenticate_and_set_context(
        key.api_key, key.secret_key, workspace_id
    )


def test_unbound_key_acts_in_the_workspace_named_by_the_header():
    _, _, key, _, other = _tenant(bound=False)

    context = _authenticate(key, str(other.id))

    assert context is not None
    assert context.workspace.id == other.id


def _backdate_workspace(workspace, reference):
    Workspace.no_workspace_objects.filter(pk=workspace.pk).update(
        created_at=reference.created_at - timedelta(days=1)
    )


def test_unbound_key_without_a_header_acts_in_the_default_workspace():
    _, _, key, default, _ = _tenant(bound=False)

    context = _authenticate(key, None)

    assert context is not None
    assert context.workspace.id == default.id


def test_headerless_admin_key_uses_active_non_default_workspace_when_no_default():
    _, _, key, default, other = _tenant(bound=False)
    Workspace.no_workspace_objects.filter(pk=default.pk).update(is_active=False)

    context = _authenticate(key, None)

    assert context is not None
    assert context.workspace.id == other.id

    Workspace.no_workspace_objects.filter(pk=other.pk).update(is_active=False)
    with pytest.raises(mcp_app.WorkspaceDenied):
        _authenticate(key, None)


def test_headerless_member_key_keeps_working_after_promotion_to_admin():
    organization, member, key, other = _member_tenant(grant_default=False)
    default = Workspace.no_workspace_objects.get(
        organization=organization, is_default=True
    )
    Workspace.no_workspace_objects.filter(pk=default.pk).update(is_active=False)
    _grant(member, other)

    before = _authenticate(key, None)
    assert before is not None
    assert before.user.id == member.id
    assert before.workspace.id == other.id

    OrganizationMembership.no_workspace_objects.filter(
        user=member, organization=organization
    ).update(role=Level.LEVEL_TO_ORG_STRING[Level.ADMIN], level=Level.ADMIN)
    User.objects.filter(pk=member.pk).update(
        organization_role=Level.LEVEL_TO_ORG_STRING[Level.ADMIN]
    )

    after = _authenticate(key, None)
    assert after is not None
    assert after.user.id == member.id
    assert after.workspace.id == other.id


async def test_headerless_member_key_prefers_accessible_default_over_older_grant(
    monkeypatch,
):
    organization, member, key, other = await sync_to_async(_member_tenant)(
        grant_default=True
    )
    await sync_to_async(_grant)(member, other)
    default = await sync_to_async(Workspace.no_workspace_objects.get)(
        organization=organization, is_default=True
    )
    await sync_to_async(_backdate_workspace)(other, default)
    monkeypatch.setattr(mcp_app, "_streamable_app", None)
    monkeypatch.setattr(mcp_app, "_session_manager", None)
    mcp_app.get_mcp_streamable_app()
    async with (
        mcp_app._session_manager.run(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=mcp_app.mcp_streamable_with_auth),
            headers={"X-Api-Key": key.api_key, "X-Secret-Key": key.secret_key},
        ) as http,
        streamable_http_client("http://localhost/mcp", http_client=http) as streams,
        ClientSession(streams[0], streams[1]) as client,
    ):
        await client.initialize()
        result = await client.call_tool("whoami", {})

    assert not result.isError, result
    assert result.structuredContent["id"] == str(member.id)
    assert result.structuredContent["default_workspace_id"] == str(default.id)


async def test_headerless_member_key_calls_tool_in_its_workspace(monkeypatch):
    _, member, key, other = await sync_to_async(_member_tenant)(grant_default=False)
    await sync_to_async(_grant)(member, other)
    monkeypatch.setattr(mcp_app, "_streamable_app", None)
    monkeypatch.setattr(mcp_app, "_session_manager", None)
    mcp_app.get_mcp_streamable_app()
    async with (
        mcp_app._session_manager.run(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=mcp_app.mcp_streamable_with_auth),
            headers={"X-Api-Key": key.api_key, "X-Secret-Key": key.secret_key},
        ) as http,
        streamable_http_client("http://localhost/mcp", http_client=http) as streams,
        ClientSession(streams[0], streams[1]) as client,
    ):
        await client.initialize()
        result = await client.call_tool("whoami", {})

    assert not result.isError, result
    assert result.structuredContent["id"] == str(member.id)
    assert result.structuredContent["default_workspace_id"] == str(other.id)


def test_headerless_member_key_without_a_local_workspace_is_denied():
    _, member, key, _ = _member_tenant(grant_default=False)
    _joined_foreign_workspace(member)

    with pytest.raises(mcp_app.WorkspaceDenied):
        _authenticate(key, None)


def test_bound_key_ignores_the_workspace_header():
    _, _, key, default, other = _tenant(bound=True)

    context = _authenticate(key, str(other.id))

    assert context is not None
    assert context.workspace.id == default.id


def _unusable_targets(organization, owner):
    foreign_org = Organization.objects.create(name="Other org")
    foreign = _workspace(foreign_org, owner, name="Foreign")
    inactive = _workspace(organization, owner, name="Inactive", is_active=False)
    return [str(foreign.id), str(inactive.id), "not-a-uuid"]


def test_unbound_key_refuses_a_workspace_it_cannot_use():
    organization, owner, key, _, _ = _tenant(bound=False)

    for target in _unusable_targets(organization, owner):
        with pytest.raises(mcp_app.WorkspaceDenied):
            _authenticate(key, target)


def test_unbound_member_key_refuses_a_workspace_the_member_does_not_belong_to():
    organization, member, key, other = _member_tenant()
    # The target is active and in the key's organization, so the lookup finds
    # it; only the user's missing workspace access refuses it.
    assert other.is_active
    assert other.organization_id == organization.id
    assert not member.has_global_workspace_access(organization)
    assert not member.can_access_workspace(other)

    with pytest.raises(mcp_app.WorkspaceDenied):
        _authenticate(key, str(other.id))


def test_unbound_member_key_acts_in_a_workspace_the_member_belongs_to():
    _, member, key, other = _member_tenant()
    _grant(member, other)

    context = _authenticate(key, str(other.id))

    assert context is not None
    assert context.user.id == member.id
    assert context.workspace.id == other.id


@pytest.mark.parametrize("with_header", [True, False], ids=["header", "headerless"])
def test_unbound_member_key_accepts_workspace_grant_without_org_link(with_header):
    _, member, key, other = _member_tenant(grant_default=False)
    create_workspace_membership(
        workspace=other,
        user=member,
        role=Level.to_ws_role(Level.WORKSPACE_MEMBER),
        organization_membership=None,
    )

    context = _authenticate(key, str(other.id) if with_header else None)

    assert context is not None
    assert context.user.id == member.id
    assert context.workspace.id == other.id


@pytest.mark.parametrize("with_header", [True, False], ids=["header", "headerless"])
def test_unbound_member_key_denies_local_grant_linked_to_foreign_org_membership(
    with_header,
):
    _, member, key, other = _member_tenant(grant_default=False)
    foreign_org = make_organization()
    foreign_membership = join(member, foreign_org, level=Level.MEMBER)
    create_workspace_membership(
        workspace=other,
        user=member,
        role=Level.to_ws_role(Level.WORKSPACE_MEMBER),
        organization_membership=foreign_membership,
    )

    with pytest.raises(mcp_app.WorkspaceDenied):
        _authenticate(key, str(other.id) if with_header else None)


def test_unbound_key_refuses_another_organization_its_user_also_belongs_to():
    _, owner, key, _, _ = _tenant(bound=False)
    foreign = _joined_foreign_workspace(owner)
    # The user may use this workspace, so only the key's organization refuses it.
    assert foreign.is_active
    assert owner.can_access_workspace(foreign)

    with pytest.raises(mcp_app.WorkspaceDenied):
        _authenticate(key, str(foreign.id))


def test_unbound_key_refuses_a_soft_deleted_or_nonexistent_workspace():
    organization, owner, key, _, _ = _tenant(bound=False)
    deleted = _soft_deleted_workspace(organization, owner)
    assert owner.can_access_workspace(deleted)

    for target in [str(deleted.id), str(uuid4())]:
        with pytest.raises(mcp_app.WorkspaceDenied):
            _authenticate(key, target)


def _refusals():
    """Every refused (case, key, workspace id): not the caller's, or not there."""
    organization, owner, key, _, _ = _tenant(bound=False)
    foreign, inactive, malformed = _unusable_targets(organization, owner)
    joined_foreign = _joined_foreign_workspace(owner)
    deleted = _soft_deleted_workspace(organization, owner)
    _, _, member_key, member_target = _member_tenant()
    return [
        ("foreign organization", key, foreign),
        ("inactive", key, inactive),
        ("malformed id", key, malformed),
        ("foreign organization the user belongs to", key, str(joined_foreign.id)),
        ("soft-deleted", key, str(deleted.id)),
        ("nonexistent", key, str(uuid4())),
        ("member without workspace membership", member_key, str(member_target.id)),
    ]


async def _initialize(http_client, key, workspace_id):
    return await http_client.post(
        "/mcp",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "X-Api-Key": key.api_key,
            "X-Secret-Key": key.secret_key,
            "X-Workspace-Id": workspace_id,
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1.0"},
            },
        },
    )


async def test_mcp_wrapper_answers_403_for_an_unusable_workspace_header():
    refusals = await sync_to_async(_refusals)()
    mcp_app.get_mcp_streamable_app()

    bodies = set()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mcp_app.mcp_streamable_with_auth),
        base_url="http://localhost",
    ) as http_client:
        for case, key, target in refusals:
            response = await _initialize(http_client, key, target)
            assert response.status_code == 403, case
            assert response.json()["error"] == "access_denied", case
            bodies.add(response.content)

    # A workspace that exists but is not the caller's reads the same as one
    # that does not exist.
    assert len(bodies) == 1, bodies
