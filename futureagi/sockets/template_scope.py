"""Workspace authorization for relay targets that identify prompt templates."""

from uuid import UUID

from channels.db import database_sync_to_async
from django.db.models import Case, Exists, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Coalesce


@database_sync_to_async
def template_workspace_access(user_id, organization_id, target: UUID) -> bool | None:
    """One scoped existence check; no outer row means an unknown UUID."""
    from accounts.models.workspace import Workspace, WorkspaceMembership
    from model_hub.models.run_prompt import PromptTemplate
    from tfc.constants.levels import Level

    workspaces = Workspace.no_workspace_objects.filter(
        organization_id=organization_id, is_active=True
    )
    # Unassigned templates belong to the org's default workspace only.
    default_id = workspaces.filter(is_default=True).values("pk")[:1]
    explicit_grant = WorkspaceMembership.no_workspace_objects.filter(
        workspace_id=OuterRef("pk"), user_id=user_id, is_active=True
    )
    # Organization-scope mapping: a workspace role string on an org row is not
    # an organization admin role.
    legacy_admin_roles = [
        role
        for role, level in Level.ORG_STRING_TO_LEVEL.items()
        if level >= Level.ADMIN
    ]
    # Mirror can_access_workspace: an active org membership is mandatory,
    # even for a user with an explicit workspace grant. The integer level,
    # when present, takes precedence over the legacy role on that same row.
    allowed_workspace = workspaces.filter(
        Q(organization__user_memberships__level__gte=Level.ADMIN)
        | Q(
            organization__user_memberships__level__isnull=True,
            organization__user_memberships__role__in=legacy_admin_roles,
        )
        | Exists(explicit_grant),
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
