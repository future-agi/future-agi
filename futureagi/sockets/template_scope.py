"""Workspace authorization for relay targets that identify prompt templates."""

from uuid import UUID

from channels.db import database_sync_to_async
from django.db.models import Case, Exists, OuterRef, Subquery, Value, When
from django.db.models.functions import Coalesce


@database_sync_to_async
def template_workspace_access(user_id, organization_id, target: UUID) -> bool | None:
    """One scoped existence check; no outer row means an unknown UUID."""
    from accounts.models.organization_membership import org_admin_q
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from model_hub.models.run_prompt import PromptTemplate

    workspaces = Workspace.no_workspace_objects.filter(
        organization_id=organization_id, is_active=True
    )
    # Unassigned templates belong to the org's default workspace only.
    default_id = workspaces.filter(is_default=True).values("pk")[:1]
    explicit_grant = WorkspaceMembership.no_workspace_objects.filter(
        workspace_id=OuterRef("pk"), user_id=user_id, is_active=True
    )
    # Mirror can_access_workspace: an active org membership is mandatory,
    # even for a user with an explicit workspace grant. Organization Admin is
    # read as level_or_legacy reads it, on that same membership row.
    allowed_workspace = workspaces.filter(
        org_admin_q("organization__user_memberships__") | Exists(explicit_grant),
        organization__user_memberships__user_id=user_id,
        organization__user_memberships__user__is_active=True,
        organization__user_memberships__is_active=True,
        organization__user_memberships__deleted=False,
        pk=Coalesce(OuterRef("workspace_id"), Subquery(default_id)),
    )
    return (
        PromptTemplate._base_manager.filter(pk=target)
        .annotate(
            allowed=Case(
                When(
                    deleted=False,
                    organization_id=organization_id,
                    then=Exists(allowed_workspace),
                ),
                default=Value(False),
            )
        )
        .values_list("allowed", flat=True)
        .first()
    )
