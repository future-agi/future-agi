"""A removed member's MCP key keeps working inside the key's workspace only."""

from contextlib import asynccontextmanager

import httpx
import pytest
from asgiref.sync import sync_to_async
from django.utils import timezone
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.key_acting import get_key_acting
from accounts.services.workspace_membership import create_workspace_membership
from accounts.tests._api_key_tenant import add_user, join, make_key, make_organization
from mcp_server import mcp_app
from mcp_server.api_executor import ensure_urlconf_loaded
from mcp_server.generated_registry import registry
from model_hub.models.develop_dataset import Dataset
from tfc.constants.levels import Level
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db(transaction=True)

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1.0"},
    },
}


@pytest.fixture(autouse=True)
def _reset_request_context():
    yield
    mcp_app._clear_context()
    clear_workspace_context()


def _remove(user, organization):
    """Remove ``user`` from ``organization`` as removal does: rows kept, all off."""
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(is_active=False)
    WorkspaceMembership.no_workspace_objects.filter(
        user=user, workspace__organization=organization
    ).update(is_active=False)


def _removed_member():
    """A removed Member and their MCP key, bound to a second workspace.

    Returns the member, the key, the organization's default workspace and the
    key's workspace. The member belonged to both workspaces until removal turned
    the organization and workspace memberships off; the rows are kept.
    """
    organization = make_organization()
    owner = add_user(organization, level=Level.OWNER)
    member = add_user(organization, level=Level.MEMBER)
    key = make_key(organization, owner, key_type="mcp", user=member)
    default = key.workspace
    second = Workspace.no_workspace_objects.create(
        name="Second workspace",
        organization=organization,
        created_by=owner,
        is_active=True,
        is_default=False,
    )
    for workspace in (default, second):
        create_workspace_membership(
            workspace=workspace,
            user=member,
            role=Level.to_ws_role(Level.WORKSPACE_MEMBER),
            level=Level.WORKSPACE_MEMBER,
            is_active=True,
        )
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=second)
    key.refresh_from_db()
    _remove(member, organization)
    return member, key, default, second


def _memberships(user):
    """Every membership row of ``user`` as stored, deleted rows included."""
    fields = ("pk", "is_active", "deleted", "level", "role")
    organization_rows = OrganizationMembership._base_manager.filter(user=user)
    workspace_rows = WorkspaceMembership._base_manager.filter(user=user)
    return (
        list(organization_rows.order_by("pk").values_list(*fields)),
        list(workspace_rows.order_by("pk").values_list(*fields)),
    )


def _unbind(key):
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=None)
    key.refresh_from_db()


def _owned_elsewhere(user):
    """The default workspace of another organization ``user`` owns."""
    organization = make_organization()
    join(user, organization, level=Level.OWNER)
    return Workspace.no_workspace_objects.create(
        name="Owned elsewhere",
        organization=organization,
        created_by=user,
        is_active=True,
        is_default=True,
    )


def _authenticate(key, workspace_id=None):
    return mcp_app._authenticate_and_set_context(
        key.api_key, key.secret_key, workspace_id
    )


@asynccontextmanager
async def _mcp_session(key, monkeypatch):
    """An MCP client session over the Streamable HTTP transport, with ``key``."""
    monkeypatch.setattr(mcp_app, "_streamable_app", None)
    monkeypatch.setattr(mcp_app, "_session_manager", None)
    mcp_app.get_mcp_streamable_app()
    async with (
        mcp_app._session_manager.run(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=mcp_app.mcp_streamable_with_auth),
            base_url="http://localhost",
            headers={"X-Api-Key": key.api_key, "X-Secret-Key": key.secret_key},
        ) as http_client,
        streamable_http_client(
            "http://localhost/mcp", http_client=http_client
        ) as streams,
    ):
        async with ClientSession(streams[0], streams[1]) as session:
            await session.initialize()
            yield session


async def _initialize(key, headers=None):
    """POST one initialize request with ``key`` straight through the wrapper."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=mcp_app.mcp_streamable_with_auth),
        base_url="http://localhost",
    ) as http_client:
        return await http_client.post(
            "/mcp",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "X-Api-Key": key.api_key,
                "X-Secret-Key": key.secret_key,
                **(headers or {}),
            },
            json=INITIALIZE,
        )


def test_a_removed_members_mcp_key_runs_tools_in_the_key_workspace():
    member, key, _, second = _removed_member()
    before = _memberships(member)
    clear_workspace_context()
    ensure_urlconf_loaded()
    execute = mcp_app.executor.execute_sync
    arguments = {"new_dataset_name": "Written over MCP"}

    context = _authenticate(key)
    assert context is not None
    created = execute(registry.get("create_dataset"), arguments, context)
    listed = execute(registry.get("list_datasets"), {}, context)

    assert context.workspace.id == second.id
    dataset = Dataset.no_workspace_objects.get(id=created["dataset_id"])
    assert dataset.workspace_id == second.id
    assert "Written over MCP" in {row["name"] for row in listed["datasets"]}
    assert _memberships(member) == before


async def test_a_removed_members_mcp_key_works_over_the_transport(monkeypatch):
    member, key, default, second = await sync_to_async(_removed_member)()
    before = await sync_to_async(_memberships)(member)
    arguments = {"new_dataset_name": "Written over the transport"}

    async with _mcp_session(key, monkeypatch) as session:
        created = await session.call_tool("create_dataset", arguments)
        listed = await session.call_tool("list_datasets", {})
        initialized = await _initialize(key)
        left_over = get_key_acting()
        refused = await _initialize(key, {"X-Workspace-Id": str(default.id)})

    assert created.isError is False, created
    assert listed.isError is False, listed
    dataset_id = created.structuredContent["dataset_id"]
    dataset = await sync_to_async(Dataset.no_workspace_objects.get)(id=dataset_id)
    assert dataset.workspace_id == second.id
    names = {row["name"] for row in listed.structuredContent["datasets"]}
    assert "Written over the transport" in names
    assert initialized.status_code == 200, initialized.text
    # The wrapper ran in this task, so its value would still show here had the
    # request scope not ended it.
    assert left_over is None
    assert refused.status_code == 403, refused.text
    assert refused.json()["error"] == "access_denied"
    assert await sync_to_async(_memberships)(member) == before


@pytest.mark.parametrize("target", ["same organization", "other organization"])
def test_a_removed_members_unbound_mcp_key_names_no_other_workspace(target):
    member, key, default, second = _removed_member()
    _unbind(key)
    named = second if target == "same organization" else _owned_elsewhere(member)

    context = _authenticate(key)
    assert context is not None
    assert context.workspace.id == default.id
    mcp_app._clear_context()

    with pytest.raises(mcp_app.WorkspaceDenied):
        _authenticate(key, str(named.id))
    assert get_key_acting() is None


def _deleted_membership_row(key, member):
    OrganizationMembership._base_manager.filter(user=member).update(
        deleted=True, deleted_at=timezone.now()
    )


def _deactivated_account(key, member):
    User.objects.filter(pk=member.pk).update(is_active=False)


def _disabled_key(key, member):
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(enabled=False)


def _deleted_key(key, member):
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(deleted=True)


MCP_REFUSALS = {
    "deleted membership row": _deleted_membership_row,
    "deactivated account": _deactivated_account,
    "disabled key": _disabled_key,
    "deleted key": _deleted_key,
}


@pytest.mark.parametrize("case", list(MCP_REFUSALS))
def test_a_removed_members_mcp_key_keeps_every_other_refusal(case):
    member, key, _, second = _removed_member()
    context = _authenticate(key)
    assert context is not None
    assert context.workspace.id == second.id
    mcp_app._clear_context()
    MCP_REFUSALS[case](key, member)
    before = _memberships(member)

    assert _authenticate(key) is None
    assert get_key_acting() is None
    assert _memberships(member) == before
