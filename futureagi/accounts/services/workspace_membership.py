"""Workspace-membership write service.

Single create path for ``WorkspaceMembership`` so the ``organization_membership``
FK is *always* resolved and set. Scattered ``WorkspaceMembership.objects.create``
sites each hand-set (and several forgot) the FK, which is how the column drifted
to NULL and the workspace Members page lost its Org Role chip. Route every
create through ``create_workspace_membership`` and the invariant holds in one
place (a service, not ``save()`` which fires implicitly and can't be tested, nor
a manager which call sites bypass) — see
coding-standards/03-architecture-and-layers.
"""

from uuid import UUID

import structlog
from django.utils import timezone

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles, RoleMapping

logger = structlog.get_logger(__name__)

# Every value the platform reads as a membership role (``Level.STRING_TO_LEVEL``):
# the workspace roles, their older display labels, and the organization roles a
# caller may name. The last two are stored as the matching workspace role.
WORKSPACE_ROLE_VALUES = frozenset(Level.STRING_TO_LEVEL)

# Organization roles a caller may name when adding a workspace member. They are
# stored as the matching workspace role (``RoleMapping``), never as given.
ORGANIZATION_ROLE_VALUES = frozenset(
    role.value
    for role in (
        OrganizationRoles.OWNER,
        OrganizationRoles.ADMIN,
        OrganizationRoles.MEMBER,
        OrganizationRoles.MEMBER_VIEW_ONLY,
    )
)


class UnknownWorkspaceRole(ValueError):
    """A workspace membership write named a role the platform does not read."""

    def __init__(self) -> None:
        super().__init__(
            "Unknown workspace role. Use one of: "
            + ", ".join(role.value for role in OrganizationRoles)
        )


def require_workspace_role(role: object) -> str:
    """Return ``role`` when it is one a membership may hold.

    ``WorkspaceMembership.role`` is a ``CharField`` whose choices are not
    checked on save, so every path that writes it calls this first. Raises
    ``UnknownWorkspaceRole`` (a ``ValueError``) for anything else.
    """
    if not isinstance(role, str) or role not in WORKSPACE_ROLE_VALUES:
        raise UnknownWorkspaceRole()
    return role


def workspace_role_and_level(role: object) -> tuple[str, int]:
    """Return the role and level a workspace membership stores for ``role``.

    An organization role is stored as its workspace role (Owner and Admin as
    ``workspace_admin``, Member as ``workspace_member``, Viewer as
    ``workspace_viewer``), so a membership never holds an organization level.
    An older display label (``Workspace Admin``) is stored as the workspace
    role it names (``workspace_admin``), the value role checks compare with.
    The level is always explicit, so ``level_or_legacy`` never falls back to
    reading the role text. Raises ``UnknownWorkspaceRole`` like
    ``require_workspace_role``.
    """
    stored = str(require_workspace_role(role))
    if stored in ORGANIZATION_ROLE_VALUES:
        mapped = RoleMapping.get_workspace_role(OrganizationRoles(stored))
        stored = str(mapped.value)
    stored = Level.normalize_ws_role(stored)
    return stored, Level.STRING_TO_LEVEL[stored]


def resolve_org_membership(user, organization):
    """Return the active ``OrganizationMembership`` for ``(user, organization)``.

    Deterministic: filters to ``is_active=True`` (never attaches a soft-deleted /
    cancelled membership) and orders newest-first so a stable row is chosen when
    more than one survives. ``None`` when the user has no active org membership —
    the only case where the workspace FK legitimately stays NULL.
    """
    if user is None or organization is None:
        return None
    return (
        OrganizationMembership.no_workspace_objects.filter(
            user=user, organization=organization, is_active=True
        )
        .order_by("-created_at", "-id")
        .first()
    )


def ensure_org_membership(user, organization, *, invited_by=None):
    """Return an active ``OrganizationMembership``, creating a minimal one if absent.

    Enforces the invariant "a workspace member belongs to the org" at the single
    create path, healing the drift that left workspace members with no
    ``OrganizationMembership`` row (TH-6156).

    Fail-closed on removal: if a row already exists but is *inactive* (the user
    was deliberately removed from the org), it is NOT resurrected — ``None`` is
    returned and the caller leaves the FK NULL. New rows are created at the
    minimal ``Viewer`` level, which grants org membership without global
    workspace access (that requires ``>= ADMIN``).
    """
    if user is None or organization is None:
        return None

    # The (user, organization) unique constraint (WHERE deleted=False) guarantees
    # at most one non-deleted row, so get_or_create resolves to exactly that row.
    # get_or_create also closes the race where two concurrent invite flows both
    # find no row: the loser's INSERT hits the unique constraint, Django catches
    # the IntegrityError and re-fetches the winner's row instead of raising.
    membership, _created = OrganizationMembership.no_workspace_objects.get_or_create(
        user=user,
        organization=organization,
        defaults={
            "role": OrganizationRoles.MEMBER_VIEW_ONLY,
            "level": Level.VIEWER,
            "invited_by": invited_by,
            "is_active": True,
        },
    )
    # Active → use it; inactive → the user was deliberately removed from the org,
    # so respect the removal (fail-closed) and leave the workspace FK NULL.
    return membership if membership.is_active else None


def create_workspace_membership(
    *,
    workspace,
    user,
    role,
    level=None,
    invited_by=None,
    granted_by=None,
    manager=None,
    **extra,
):
    """Create a ``WorkspaceMembership`` with ``organization_membership`` resolved.

    The single create path. Callers may pass ``organization_membership`` in
    ``extra`` to override resolution (rare); otherwise it is resolved from the
    workspace's organization. ``manager`` defaults to ``no_workspace_objects`` to
    match the existing create sites. An unknown ``role`` raises
    ``UnknownWorkspaceRole`` before anything is written.

    The row holds a workspace role: an organization role or an older display
    label is stored as the workspace role it maps to (``Owner`` as
    ``workspace_admin``), at that role's level. A workspace role given with no
    ``level`` is stored as given, with no level. Whenever a level is stored it
    is the stored role's level, so it is never above ``WORKSPACE_ADMIN``.
    """
    stored_role, stored_level = workspace_role_and_level(role)
    if level is not None or stored_role != role:
        level = stored_level
    manager = manager or WorkspaceMembership.no_workspace_objects
    # Resolve lazily: only query when the caller didn't already pass the FK.
    # ``setdefault`` would evaluate ``resolve_org_membership`` unconditionally
    # (and fire a wasted query per call — N times inside bulk-invite loops).
    if "organization_membership" not in extra:
        org_membership = resolve_org_membership(user, workspace.organization)
        if org_membership is None:
            # No active org membership — create the minimal one so a workspace
            # member always belongs to the org (TH-6156). Returns None only when
            # an inactive (deliberately removed) membership exists.
            org_membership = ensure_org_membership(
                user, workspace.organization, invited_by=invited_by
            )
        extra["organization_membership"] = org_membership
    if extra["organization_membership"] is None:
        # Visibility into the only path that can still produce a NULL FK (user
        # with a deactivated org membership we won't resurrect) — distinct from
        # the old silent drift.
        logger.warning(
            "workspace_membership_created_without_org_fk",
            workspace_id=str(getattr(workspace, "id", "")),
            user_id=str(getattr(user, "id", "")),
        )
    fields = {"workspace": workspace, "user": user, "role": stored_role, **extra}
    if level is not None:
        fields["level"] = level
    if invited_by is not None:
        fields["invited_by"] = invited_by
    if granted_by is not None:
        fields["granted_by"] = granted_by
    return manager.create(**fields)


def end_workspace_memberships(user_id: UUID | str, organization_id: UUID | str) -> int:
    """Turn off a user's workspace memberships in an organization they leave.

    Every path that removes a user from an organization calls this before it
    turns their organization membership off, and gets back how many active rows
    were turned off. Rows in every workspace of the organization are covered,
    whatever workspace the request is in.

    An active row is turned off and kept, not deleted, so Reactivate can turn it
    back on. A row that is already off while the organization membership is
    still active, as a Workspace Admin's removal from that one workspace leaves
    it, is deleted: once the user has left the organization that workspace stays
    closed to them, and a key of theirs bound to it is refused. When the
    organization membership is already off, the user left earlier and the rows
    already off are left as they are.
    """
    rows = WorkspaceMembership._base_manager.filter(
        user_id=user_id, workspace__organization_id=organization_id, deleted=False
    )
    leaving = OrganizationMembership._base_manager.filter(
        user_id=user_id, organization_id=organization_id, is_active=True, deleted=False
    ).exists()
    if leaving:
        rows.filter(is_active=False).update(deleted=True, deleted_at=timezone.now())
    turned_off: int = rows.filter(is_active=True).update(is_active=False)
    return turned_off
