"""Falcon runs gateway tools only as far as the person's own role goes.

The gateway runs Falcon's calls as its admin. An Owner or Admin may do that in
the gateway console too. Everyone else uses only servers the organization
opened to its keys: read-only tools, and changes only as an organization Member
who can write to the workspace.
"""

import uuid
from unittest.mock import MagicMock

import pytest
from asgiref.sync import async_to_sync
from django.db import OperationalError

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from agentcc.models.org_config import AgentccOrgConfig
from ai_tools.base import ToolContext
from ee.falcon_ai.mcp_tools import load_gateway_mcp_tools
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import restored_workspace_context

pytestmark = pytest.mark.django_db(transaction=True)

READS = {"github/list_issues"}
GITHUB = READS | {"github/create_issue"}
ALL = GITHUB | {"wiki/search", "wiki/edit_page"}

_ORG_ROLE = {
    Level.ADMIN: OrganizationRoles.ADMIN,
    Level.MEMBER: OrganizationRoles.MEMBER,
    Level.VIEWER: OrganizationRoles.MEMBER_VIEW_ONLY,
}
_WORKSPACE_ROLE = {
    Level.WORKSPACE_MEMBER: OrganizationRoles.WORKSPACE_MEMBER,
    Level.WORKSPACE_VIEWER: OrganizationRoles.WORKSPACE_VIEWER,
}


def _person(workspace, org_level=Level.MEMBER, level=Level.WORKSPACE_MEMBER):
    organization = workspace.organization
    person = User.objects.create_user(
        email=f"gateway-{uuid.uuid4().hex}@example.invalid",
        password="Synthetic-gateway-password",
        name="Synthetic Person",
        organization=organization,
        organization_role=_ORG_ROLE[org_level],
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=person,
        organization=organization,
        defaults={
            "role": _ORG_ROLE[org_level],
            "level": org_level,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.update_or_create(
        user=person,
        workspace=workspace,
        defaults={
            "role": _WORKSPACE_ROLE[level],
            "level": level,
            "is_active": True,
            "organization_membership": membership,
        },
    )
    return User.objects.get(pk=person.pk)


def _tool(server, name, **annotations):
    return {
        "name": f"{server}__{name}",
        "server_id": server,
        "upstream_name": name,
        "input_schema": {"type": "object", "properties": {}},
        **({"annotations": annotations} if annotations else {}),
    }


@pytest.fixture
def gateway(monkeypatch):
    client = MagicMock()

    def tools(*, org_id, vs=None):
        if vs:
            listed = [
                _tool("github", "list_issues", readOnlyHint=True),
                # Without annotations a tool counts as one that changes things.
                _tool("github", "create_issue"),
            ]
        else:
            listed = [
                _tool("wiki", "search", readOnlyHint=True),
                _tool("wiki", "edit_page", readOnlyHint=False),
            ]
        return {"tools": listed}

    client.mcp_tools.side_effect = tools
    client.mcp_call_tool.return_value = {"content": [{"type": "text", "text": "done"}]}
    monkeypatch.setattr(
        "agentcc.services.gateway_client.get_gateway_client", lambda: client
    )
    return client


def _configure(workspace, *, access=None, **mcp):
    """A connector with its own virtual server, and a server added by hand."""
    github = {"id": "vs_github", "members": ["github"]}
    if access is not None:
        github["access"] = access
    AgentccOrgConfig.no_workspace_objects.filter(
        organization=workspace.organization
    ).delete()
    AgentccOrgConfig.no_workspace_objects.create(
        organization=workspace.organization,
        version=1,
        is_active=True,
        mcp={
            "enabled": True,
            "servers": {
                "github": {"enabled": True, "catalog_ref": "github/official@1.0.0"},
                "wiki": {"enabled": True, "url": "https://wiki.example/mcp"},
            },
            **mcp,
            "virtual_servers": {"github": github, **mcp.get("virtual_servers", {})},
        },
    )


def _load(person, workspace, **options):
    with restored_workspace_context(
        workspace=workspace, organization=person.organization, user=person
    ):
        return {
            f"{tool._server_id}/{tool._remote_tool_name}": tool
            for tool in load_gateway_mcp_tools(
                person.organization, workspace, user=person, **options
            )
        }


def _run(tool, person, workspace, *, use_async):
    context = ToolContext(
        user=person, organization=person.organization, workspace=workspace
    )
    with restored_workspace_context(
        workspace=workspace, organization=person.organization, user=person
    ):
        if use_async:
            return async_to_sync(tool.async_execute)(tool.input_model(), context)
        return tool.execute(tool.input_model(), context)


@pytest.mark.parametrize(
    "org_level, level, expected",
    [
        (Level.ADMIN, Level.WORKSPACE_MEMBER, ALL),
        # The wiki is not opened to the organization's keys.
        (Level.MEMBER, Level.WORKSPACE_MEMBER, GITHUB),
        (Level.MEMBER, Level.WORKSPACE_VIEWER, READS),
        # The role in the organization counts too, as for its gateway keys.
        (Level.VIEWER, Level.WORKSPACE_MEMBER, READS),
    ],
    ids=["admin", "member", "workspace-viewer", "organization-viewer"],
)
def test_a_role_gets_the_tools_it_may_run(
    workspace, gateway, org_level, level, expected
):
    _configure(workspace)
    assert set(_load(_person(workspace, org_level, level), workspace)) == expected


def test_a_member_changes_things_on_a_server_opened_to_keys(workspace, gateway):
    person = _person(workspace)
    viewer = _person(workspace, level=Level.WORKSPACE_VIEWER)
    _configure(workspace, access=None, virtual_servers={})
    assert set(_load(person, workspace)) == GITHUB

    config = AgentccOrgConfig.no_workspace_objects.get(
        organization=workspace.organization
    )
    config.mcp["access"] = {"default": "allow"}
    config.save()
    assert set(_load(person, workspace)) == ALL
    assert set(_load(viewer, workspace)) == READS | {"wiki/search"}

    # The organization's default virtual server serves /mcp to every key.
    _configure(
        workspace,
        virtual_servers={
            "default": {
                "id": "vs_default",
                "members": ["wiki", "github"],
                "access": {"default_for_org": True},
            }
        },
    )
    assert set(_load(person, workspace)) == ALL


def test_a_connector_kept_for_some_people_stays_with_them(workspace, gateway):
    person = _person(workspace)
    here = f"group:{workspace.id}"
    elsewhere = f"group:{uuid.uuid4()}"
    for access, open_to_them in (
        ({"users": [here]}, True),
        ({"users": [str(person.pk)]}, True),
        # What adding a connector with a denied tool saves: it names nobody.
        ({"rules": [{"match": {}, "deny": ["github/delete_repo"]}]}, True),
        # Kept by an admin for one agent's key.
        ({"keys": ["key-of-an-agent"]}, False),
        ({"users": [elsewhere]}, False),
    ):
        _configure(workspace, access=access)
        assert GITHUB.issubset(_load(person, workspace)) is open_to_them
    assert set(_load(person, workspace)) == set()

    # The gateway cannot apply a rule for this person to a call of its admin.
    for field in ("user_ids", "userIds"):
        _configure(
            workspace,
            access={"rules": [{"match": {field: [here]}, "deny": ["github/*"]}]},
        )
        assert set(_load(person, workspace)) == set(), field
    _configure(
        workspace,
        access={"rules": [{"match": {"user_ids": [elsewhere]}, "deny": ["github/*"]}]},
    )
    assert GITHUB.issubset(_load(person, workspace))


@pytest.mark.parametrize("org_level", [Level.ADMIN, Level.MEMBER])
def test_a_shared_run_uses_what_is_open_to_its_workspace(workspace, gateway, org_level):
    """A run the workspace shares gives the same connectors whoever added it."""
    person = _person(workspace, org_level)
    here = f"group:{workspace.id}"
    elsewhere = f"group:{uuid.uuid4()}"

    def rule_for(whom):
        return {"rules": [{"match": {"user_ids": [whom]}, "deny": ["github/*"]}]}

    for access, open_to_the_run in (
        (None, True),
        ({"users": [here]}, True),
        ({"rules": [{"match": {}, "deny": ["github/delete_repo"]}]}, True),
        ({"users": [str(person.pk)]}, False),
        ({"users": [elsewhere]}, False),
        ({"keys": ["key-of-an-agent"]}, False),
        # A rule for some people keeps the connector to interactive use.
        (rule_for(here), False),
        (rule_for(str(uuid.uuid4())), False),
        ({"rules": [{"match": {"userIds": [here]}, "deny": ["github/*"]}]}, False),
    ):
        _configure(workspace, access=access)
        assert set(_load(person, workspace, shared_run=True)) == (
            GITHUB if open_to_the_run else set()
        ), access

    # The organization can open the servers it added by hand to every key.
    _configure(workspace)
    config = AgentccOrgConfig.no_workspace_objects.get(
        organization=workspace.organization
    )
    config.mcp["access"] = {"default": "allow"}
    config.save()
    assert set(_load(person, workspace, shared_run=True)) == ALL


@pytest.mark.parametrize("shared_run", [False, True], ids=["chat", "evaluation"])
@pytest.mark.parametrize(
    "section, default, users",
    [
        ("virtual_servers", "default_for_org", "user_ids"),
        ("virtual_servers", "defaultForOrg", "user_ids"),
        ("virtualServers", "default_for_org", "user_ids"),
        ("virtualServers", "defaultForOrg", "userIds"),
    ],
)
def test_servers_added_by_hand_follow_the_default_virtual_server(
    workspace, gateway, section, default, users, shared_run
):
    """In every spelling of the settings the gateway accepts."""
    person = _person(workspace)
    here = f"group:{workspace.id}"
    rule = {"match": {users: [here]}, "deny": ["wiki/*"]}
    for access, expected in (
        ({"rules": [rule]}, set()),
        # The default serves every key, whoever else it names.
        ({"users": [f"group:{uuid.uuid4()}"]}, ALL - GITHUB),
    ):
        _configure(workspace, access=None)
        config = AgentccOrgConfig.no_workspace_objects.get(
            organization=workspace.organization
        )
        del config.mcp["virtual_servers"]
        config.mcp["access"] = {"default": "allow"}
        config.mcp[section] = {
            "all": {
                "id": "vs_all",
                "members": ["wiki"],
                "access": {default: True, **access},
            }
        }
        config.save()
        assert set(_load(person, workspace, shared_run=shared_run)) == expected


def test_a_shared_run_without_a_person_uses_no_gateway_tools(workspace, gateway):
    _configure(workspace)
    with restored_workspace_context(
        workspace=workspace, organization=workspace.organization, user=None
    ):
        assert (
            load_gateway_mcp_tools(workspace.organization, workspace, shared_run=True)
            == []
        )


def test_a_failed_role_check_leaves_out_only_the_gateway_tools(
    workspace, gateway, monkeypatch
):
    """An error here would also take away Falcon's own connectors."""
    _configure(workspace)
    person = _person(workspace)

    def unreachable(*_args):
        raise OperationalError("synthetic database fault")

    monkeypatch.setattr(
        "agentcc.services.connector_virtual_bundles.active_user_group_ids",
        unreachable,
    )
    assert _load(person, workspace) == {}
    gateway.mcp_tools.assert_called()


@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
def test_the_role_is_read_again_before_each_call(workspace, gateway, use_async):
    _configure(workspace)
    person = _person(workspace)
    tools = _load(person, workspace)
    create, read = tools["github/create_issue"], tools["github/list_issues"]
    assert _run(create, person, workspace, use_async=use_async).content == "done"

    WorkspaceMembership.no_workspace_objects.filter(
        user=person, workspace=workspace
    ).update(role=OrganizationRoles.WORKSPACE_VIEWER, level=Level.WORKSPACE_VIEWER)
    gateway.mcp_call_tool.reset_mock()

    refused = _run(create, person, workspace, use_async=use_async)
    assert refused.is_error
    assert "no longer available" in refused.content
    gateway.mcp_call_tool.assert_not_called()

    assert _run(read, person, workspace, use_async=use_async).content == "done"
