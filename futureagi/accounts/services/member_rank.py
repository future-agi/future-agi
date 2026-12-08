"""Who outranks whom in an organization, read from rows the caller locked.

Imports only models and ``Level``, so any member-changing path can use it
without pulling in a service module.
"""

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from tfc.constants.levels import Level


def outranks_level(actor_level: int, target_level: int) -> bool:
    """An Owner outranks anyone, another Owner included; below Owner the
    actor's level must be strictly higher than the target's."""
    return actor_level >= Level.OWNER or actor_level > target_level


def locked_target_level(
    target_user: User, target_membership: OrganizationMembership | None
) -> int:
    """The target's organization level, read from ``target_membership``, the
    target's row in the organization as read under its lock. With no row
    there (an account that predates the membership table), the account's
    legacy ``organization_role`` is the level, read with the organization
    scope mapping, Viewer when it is not a known role."""
    if target_membership is not None:
        row_level: int = target_membership.level_or_legacy
        return row_level
    return Level.ORG_STRING_TO_LEVEL.get(target_user.organization_role, Level.VIEWER)


def outranks_target(
    actor_level: int,
    target_user: User,
    target_membership: OrganizationMembership | None,
) -> bool:
    """Whether an actor at ``actor_level`` outranks the target, whose level
    is read by ``locked_target_level``."""
    return outranks_level(
        actor_level, locked_target_level(target_user, target_membership)
    )


def actor_level_from_locked_row(row: OrganizationMembership | None) -> int:
    """The actor's organization level, read from the actor's membership row
    as read under its lock: 0 with no row, or a row that is turned off or
    removed. There is no fallback to the account's legacy role."""
    if row is None or not row.is_active or row.deleted:
        return 0
    actor_level: int = row.level_or_legacy
    return actor_level
