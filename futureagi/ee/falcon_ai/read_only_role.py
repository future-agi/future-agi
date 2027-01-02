"""A chat of somebody whose role in the workspace is read-only, such as a Viewer.

They ask questions and get answers; Falcon changes and starts nothing for them. A tool
of the catalog runs through its API view, which checks the role itself, and so does a
connector's. Tools written by hand mostly do not, so every tool is also checked here:
what does not only read is not offered, and refused where it would run. The one
exception are the tools for labelling, see ``_QUEUE_DECIDES``.
"""

from __future__ import annotations

from typing import Any

from ai_tools.base import ToolContext, ToolResult
from ee.agent_runtime.tool_effects import effect_of

ROLE_NOTE = (
    "# The user's role\n"
    "This user's role in this workspace is read-only. You have only tools that read. "
    "If they ask you to create, change, delete or run something, or to change "
    "anybody's access, say that their role does not allow it and that a workspace "
    "admin can give them the Member role. Do not say that you did it or will do it.\n"
    "One exception: this role may label the items of an annotation queue in which the "
    "user is an annotator. If they ask for that, use submit_annotation and "
    "complete_annotation_item as for anybody else. The platform checks their place in "
    "the queue; if it refuses, tell them what it says."
)
ROLE_REFUSAL = (
    "Not done: the user's role in this workspace is read-only. Nothing was changed or "
    "started. Tell them, and that a workspace admin can give them the Member role."
)
# They change nothing, but start a model call of their own that nobody books.
_SPEND = frozenset({"explore_trace_legacy"})
# The product leaves these to the role in the queue, which their API views check
# (``ANNOTATION_QUEUE_ROLE_SCOPED_WRITE_PATHS`` of accounts/authentication.py): a Viewer
# can be an annotator. Falcon gives them what the same request over the API gives them.
_QUEUE_DECIDES = frozenset({"submit_annotation", "complete_annotation_item"})
# They say it in their own words.
_CHECK_THE_ROLE = frozenset({"save_memory", "delete_memory"})


def has_read_only_role(context: ToolContext) -> bool:
    """Whether the person of this chat may change nothing here, as of now.

    Only for a chat: a judge or a background analysis acts for no person. In doubt,
    they may not.
    """
    if getattr(context, "interactive_falcon_socket", False) is not True:
        return False
    from accounts.models.user import User

    user = getattr(context, "user", None)
    workspace = context.workspace
    if user is None:
        return True
    live = User.objects.filter(pk=user.pk, is_active=True).first()
    if live is None:
        return True
    if workspace is None:
        from tfc.constants.roles import RolePermissions

        role = live.get_organization_role(context.organization)
        return role not in RolePermissions.WRITE_ACCESS_ROLES
    return not live.can_write_to_workspace(workspace)


def reading_tools(tools: list[Any]) -> list[Any]:
    """Those a read-only role may use."""
    return [tool for tool in tools if _is_open(tool)]


def _is_open(tool: Any) -> bool:
    name = getattr(tool, "name", "")
    if name in _QUEUE_DECIDES:
        # Only the tool of the catalog has that view behind it. A connector can give its
        # own tool any name.
        return getattr(tool, "generated", None) is not None
    return effect_of(tool) == "read" and name not in _SPEND


def role_refusal(tool: Any, context: ToolContext) -> ToolResult | None:
    """The refusal of a call that does more than read, or None."""
    if (
        _is_open(tool)
        or getattr(tool, "name", "") in _CHECK_THE_ROLE
        or not has_read_only_role(context)
    ):
        return None
    return ToolResult.permission_denied(ROLE_REFUSAL)
