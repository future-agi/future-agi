"""The workspace a member or role tool acts on: by id, by name, or the chat's own.

A typed request often names a workspace instead of giving its id. A name is
matched only among the active workspaces of the caller's organization, against
the workspace's name or display name, ignoring case, as a whole value. More
than one match is refused as ambiguous. The results and errors of these tools
name a workspace by id only, never by name (see ``BaseTool.first_party_output``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from ai_tools.base import ToolContext, ToolResult

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from accounts.models.workspace import Workspace

# How many matching ids an ambiguous-name error lists.
_AMBIGUOUS_IDS_SHOWN = 5


def organization_workspaces(context: ToolContext) -> QuerySet[Workspace]:
    """The active workspaces of the caller's organization."""
    from accounts.models.workspace import Workspace

    workspaces: QuerySet[Workspace] = Workspace.objects.filter(
        organization=context.organization, is_active=True, deleted=False
    )
    return workspaces


def workspace_by_name(context: ToolContext, name: str) -> Workspace | ToolResult:
    """The one active workspace of the caller's organization called ``name``."""
    from django.db.models import Q

    wanted = name.strip()
    same_name = Q(name__iexact=wanted) | Q(display_name__iexact=wanted)
    found = organization_workspaces(context).filter(same_name).order_by("id")
    matches = list(found[: _AMBIGUOUS_IDS_SHOWN + 1])
    if not matches:
        return ToolResult.error(
            "No active workspace in this organization has that name. Check "
            "the name with list_workspaces, or give the workspace id.",
            error_code="NOT_FOUND",
        )
    if len(matches) > 1:
        ids = ", ".join(f"`{ws.id}`" for ws in matches[:_AMBIGUOUS_IDS_SHOWN])
        return ToolResult.error(
            "More than one workspace in this organization has that name "
            f"({ids}). Nothing was changed. Ask the person which workspace "
            "they mean and give its id.",
            error_code="VALIDATION_ERROR",
        )
    return matches[0]


def _is_called(workspace: Workspace, name: str) -> bool:
    """Whether ``name`` is the workspace's name or display name, ignoring case."""
    wanted = name.strip().casefold()
    return wanted in (
        (workspace.name or "").casefold(),
        (workspace.display_name or "").casefold(),
    )


def find_workspace(
    context: ToolContext,
    workspace_id: UUID | None = None,
    workspace_name: str | None = None,
) -> Workspace | ToolResult:
    """The workspace one call acts on, or the tool error to return instead.

    By id, by name, or, with neither, the chat's current workspace. It always
    belongs to the caller's organization and is active. With both an id and a
    name, the id decides, and the name must be that workspace's.
    """
    workspaces = organization_workspaces(context)
    named = workspace_name.strip() if workspace_name else ""
    if workspace_id is not None:
        by_id: Workspace | None = workspaces.filter(id=workspace_id).first()
        if by_id is None:
            return ToolResult.not_found("Workspace", str(workspace_id))
        if named and not _is_called(by_id, named):
            return ToolResult.validation_error(
                f"The workspace name does not match workspace `{by_id.id}`. "
                "Give only the id or only the name."
            )
        return by_id
    if named:
        return workspace_by_name(context, named)
    current = context.workspace
    if current is None:
        return ToolResult.validation_error(
            "This chat has no current workspace. Give the workspace id or name."
        )
    found: Workspace | None = workspaces.filter(id=current.id).first()
    if found is None:
        return ToolResult.not_found("Workspace", str(current.id))
    return found
