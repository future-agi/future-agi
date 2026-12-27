"""The user tools name a workspace as the product shows it.

Settings > General renames only ``display_name``; the stored ``name`` stays.
Older rows can have a blank ``display_name`` and show their ``name``.
"""

import json

import pytest

from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.tests.test_rbac_regressions import _make_workspace_user
from ai_tools.tests.conftest import run_tool
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

STORED = "stored-name"


@pytest.fixture(params=["Shown name", ""], ids=["renamed", "blank_display_name"])
def shown(request, tool_context):
    workspace = tool_context.workspace
    # .update(): Workspace.save() fills a blank display_name.
    Workspace.objects.filter(pk=workspace.pk).update(
        name=STORED, display_name=request.param
    )
    workspace.refresh_from_db()
    return request.param or STORED


@pytest.fixture
def member(tool_context):
    return _make_workspace_user(
        tool_context.organization,
        tool_context.workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="tool-target",
    )


def _names(result, shown):
    """Whether the whole answer names the workspace as shown, and only so."""
    answer = result.content + json.dumps(result.data)
    return shown in answer and (shown == STORED or STORED not in answer)


@pytest.mark.parametrize(
    "tool, params_for",
    [
        ("list_workspace_members", lambda workspace, member: {}),
        ("get_user", lambda workspace, member: {"user_id": str(member.id)}),
        ("get_user_permissions", lambda workspace, member: {"user_id": str(member.id)}),
        ("list_api_keys", lambda workspace, member: {}),
        (
            "add_workspace_member",
            lambda workspace, member: {
                "user_id": str(member.id),
                "workspace_id": str(workspace.id),
                "role": "workspace_viewer",
            },
        ),
        (
            "update_user_role",
            lambda workspace, member: {
                "user_id": str(member.id),
                "level": "workspace",
                "workspace_id": str(workspace.id),
                "new_role": "workspace_viewer",
            },
        ),
    ],
)
def test_a_user_tool_names_the_workspace_as_shown(
    tool_context, shown, member, tool, params_for
):
    OrgApiKey.no_workspace_objects.create(
        name="team key",
        organization=tool_context.organization,
        workspace=tool_context.workspace,
        type="user",
        user=tool_context.user,
    )

    result = run_tool(tool, params_for(tool_context.workspace, member), tool_context)

    assert not result.is_error, result.content
    assert _names(result, shown), result.content


def test_a_role_change_without_a_seat_names_the_workspace_as_shown(
    tool_context, shown, member
):
    workspace = tool_context.workspace
    WorkspaceMembership.no_workspace_objects.filter(
        workspace=workspace, user=member
    ).delete()

    result = run_tool(
        "update_user_role",
        {
            "user_id": str(member.id),
            "level": "workspace",
            "workspace_id": str(workspace.id),
            "new_role": "workspace_viewer",
        },
        tool_context,
    )

    assert result.error_code == "NOT_FOUND", result.content
    assert f"workspace '{shown}'" in result.content


def test_a_rename_changes_the_shown_name_only(tool_context, shown):
    workspace = tool_context.workspace

    result = run_tool(
        "update_workspace",
        {"workspace_id": str(workspace.id), "name": " New name "},
        tool_context,
    )

    assert not result.is_error, result.content
    assert "**Name:** New name\n" in result.content
    assert result.data == {
        "workspace_id": str(workspace.id),
        "name": "New name",
        "description": workspace.description,
        "changes": [{"field": "Name", "detail": f"{shown} -> New name"}],
    }
    workspace.refresh_from_db()
    assert (workspace.name, workspace.display_name) == (STORED, "New name")


def test_a_description_change_answers_with_the_shown_name(tool_context, shown):
    result = run_tool(
        "update_workspace",
        {"workspace_id": str(tool_context.workspace.id), "description": "changed"},
        tool_context,
    )

    assert not result.is_error, result.content
    assert _names(result, shown), result.content


def test_a_rename_says_how_long_a_name_can_be(tool_context):
    workspace = tool_context.workspace
    before = (workspace.name, workspace.display_name)

    too_long = run_tool(
        "update_workspace",
        {"workspace_id": str(workspace.id), "name": "x" * 256},
        tool_context,
    )

    assert too_long.error_code == "VALIDATION_ERROR", too_long.content
    assert "at most 255 characters" in too_long.content
    workspace.refresh_from_db()
    assert (workspace.name, workspace.display_name) == before

    longest = run_tool(
        "update_workspace",
        {"workspace_id": str(workspace.id), "name": "x" * 255},
        tool_context,
    )
    assert not longest.is_error, longest.content
