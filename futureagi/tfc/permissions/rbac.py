"""
Composable DRF permission classes for RBAC.

Usage in views:
    permission_classes = [IsAuthenticated, IsOrganizationMember]
    permission_classes = [IsAuthenticated, IsOrganizationAdmin]
    permission_classes = [IsAuthenticated, IsOrganizationAdminOrWorkspaceAdmin]
"""

import uuid
from collections.abc import Mapping

from rest_framework.permissions import BasePermission
from rest_framework.serializers import UUIDField

from tfc.constants.levels import Level
from tfc.permissions.utils import (
    VIEWER_READ_ONLY_CODE,
    get_effective_workspace_level,
    get_org_membership,
    is_read_only_user,
    viewer_denied_message,
)


class IsOrganizationMember(BasePermission):
    """User has any active membership in the organization."""

    message = "You must be a member of this organization."

    def has_permission(self, request, view):
        membership = get_org_membership(request.user)
        return membership is not None


class IsNotViewer(BasePermission):
    code = VIEWER_READ_ONLY_CODE

    def has_permission(self, request, view):
        if not is_read_only_user(request.user, getattr(request, "workspace", None)):
            return True
        self.message = viewer_denied_message(
            getattr(view, "viewer_denied_action", None)
        )
        return False


class IsOrganizationAdmin(BasePermission):
    """User is Admin or Owner in the organization (level >= ADMIN)."""

    message = "Organization admin access required."

    def has_permission(self, request, view):
        membership = get_org_membership(request.user)
        if membership is None:
            return False
        return membership.level_or_legacy >= Level.ADMIN


class IsOrganizationOwner(BasePermission):
    """User is Owner in the organization (level >= OWNER)."""

    message = "Organization owner access required."

    def has_permission(self, request, view):
        membership = get_org_membership(request.user)
        if membership is None:
            return False
        return membership.level_or_legacy >= Level.OWNER


class IsOrganizationAdminOrWorkspaceAdmin(BasePermission):
    """
    User is either:
    - Org Admin+ (level >= ADMIN), OR
    - Workspace Admin in the target workspace

    The target workspace is resolved from:
    1. request.data.get("workspace_id")
    2. request.headers.get("X-Workspace-Id")
    3. request.workspace

    A workspace-bound API key may name only its own workspace.
    """

    message = "Organization admin or workspace admin access required."

    def has_permission(self, request, view):
        if _is_workspace_bound_key(request):
            named = [request.headers.get("X-Workspace-Id")]
            for source in (
                getattr(request, "data", None),
                getattr(request, "query_params", None),
            ):
                if isinstance(source, Mapping):
                    named += [source.get("workspace_id"), source.get("workspaceId")]
            if any(bound_key_names_other_workspace(request, ws) for ws in named):
                self.message = BOUND_KEY_OTHER_WORKSPACE
                return False

        # Check org-level first
        membership = get_org_membership(request.user)
        if membership is not None and membership.level_or_legacy >= Level.ADMIN:
            return True

        # Fallback: check workspace-level
        workspace_id = (
            request.data.get("workspace_id")
            or request.headers.get("X-Workspace-Id")
            or _get_request_workspace_id(request)
        )
        if not workspace_id:
            return False

        effective = get_effective_workspace_level(request.user, workspace_id)
        return effective is not None and effective >= Level.WORKSPACE_ADMIN


class CanManageTargetUser(BasePermission):
    """
    Actor's org level must be strictly above the target user's org level.
    Exception: Owner can manage other Owners.

    Expects `target_user_id` in request.data or view.kwargs.
    """

    message = "You cannot manage a user at or above your own level."

    def has_permission(self, request, view):
        actor_membership = get_org_membership(request.user)
        if actor_membership is None:
            return False

        target_user_id = request.data.get("user_id") or view.kwargs.get("user_id")
        if not target_user_id:
            return False

        # Permissions run before the view's serializer. Reject malformed IDs
        # as DRF validation errors rather than letting the ORM raise a 500.
        target_user_id = UUIDField().run_validation(target_user_id)

        from accounts.models.organization_membership import OrganizationMembership

        # A tombstone can sit beside a live row; rank the live row, and fall
        # back to the newest tombstone only when no live row exists.
        target_membership = (
            OrganizationMembership.all_objects.filter(
                user_id=target_user_id,
                organization=actor_membership.organization,
            )
            .order_by("deleted", "-updated_at")
            .first()
        )
        if target_membership is None:
            from accounts.models.user import User

            legacy_user = (
                User.objects.filter(
                    id=target_user_id,
                    organization=actor_membership.organization,
                )
                .only("organization_role")
                .first()
            )
            if legacy_user is None:
                # Let the view handle non-existent users with a proper 400 error
                return True
            target_level = Level.ORG_STRING_TO_LEVEL.get(
                legacy_user.organization_role or "", Level.VIEWER
            )
        else:
            target_level = target_membership.level_or_legacy

        from accounts.models.user import User
        from accounts.services.organization_access import pending_invite_levels

        target_user = User.objects.filter(id=target_user_id).only("id", "email").first()
        invite_levels = pending_invite_levels(
            target_user, actor_membership.organization
        )
        if invite_levels:
            target_level = max(target_level, max(invite_levels))

        actor_level = actor_membership.level_or_legacy

        # Owner can manage other Owners
        if actor_level >= Level.OWNER:
            return True

        # Everyone else: strictly above
        return actor_level > target_level


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _get_request_workspace_id(request):
    ws = getattr(request, "workspace", None)
    return str(ws.id) if ws else None


BOUND_KEY_OTHER_WORKSPACE = "This API key can act only in its own workspace."


def is_workspace_bound_org_key(org_api_key) -> bool:
    """Whether ``org_api_key`` acts only in the workspace it carries.

    The organization's system key acts for the whole organization and is not
    treated as bound, whatever workspace id it holds.
    """
    return (
        org_api_key is not None
        and org_api_key.workspace_id is not None
        and org_api_key.type != "system"
    )


def _is_workspace_bound_key(request) -> bool:
    """Whether the request authenticated with a workspace-bound API key."""
    return is_workspace_bound_org_key(getattr(request, "org_api_key", None))


def bound_key_names_other_workspace(request, workspace_id) -> bool:
    """Whether a workspace-bound API key acts outside its own workspace.

    True when the request did not resolve to the key's own workspace, or when
    ``workspace_id`` names a different workspace. Such a key acts only in its
    own workspace.
    """
    if not _is_workspace_bound_key(request):
        return False
    own_workspace = request.org_api_key.workspace
    if (
        own_workspace is None
        or own_workspace.deleted
        or not getattr(own_workspace, "is_active", True)
    ):
        return True
    own = uuid.UUID(str(request.org_api_key.workspace_id))
    current = getattr(getattr(request, "workspace", None), "id", None)
    if current is None or uuid.UUID(str(current)) != own:
        return True
    if not workspace_id:
        return False
    try:
        return uuid.UUID(str(workspace_id)) != own
    except ValueError:
        return True
