"""Whether an invite with no stored ``sent_by_org_admin`` counts as sent by
an organization Admin or Owner.

One rule, read in two places: migration 0041 stores True by it on the
invites it reads, and the invite accept decides by it, once, an invite that
still has no stored value (``OrganizationInvite.counts_as_sent_by_org_admin``),
e.g. one written by an older process still serving during the rollout, and
stores the answer.

A membership row's level is read as ``OrganizationMembership.level_or_legacy``
reads it (``org_admin_q`` is the same rule as a query filter). That rule is
copied here, with its constants, rather than imported: this module imports
no app model, so the migration can use it with its historical models (the
caller passes the membership rows to read), and an edit to the model's rule
does not change what 0041 means. A test checks that the two agree on every
(level, role) shape.
"""

from collections.abc import Iterable
from typing import Any

from django.db.models import QuerySet

# Level.ADMIN (tfc.constants.levels).
ADMIN = 8
# InviteStatus.PENDING (accounts.models.organization_invite).
PENDING = "Pending"
# OrganizationRoles.WORKSPACE_ADMIN (tfc.constants.roles).
WORKSPACE_ADMIN_ROLE = "workspace_admin"
# Level.ORG_STRING_TO_LEVEL (tfc.constants.levels): a role string held at
# organization scope. A workspace role reads Member at most; an unknown role
# reads 0.
ORG_LEVELS: dict[str, int] = {
    "Owner": 15,
    "Admin": ADMIN,
    "Member": 3,
    "Viewer": 1,
    "workspace_admin": 3,
    "workspace_member": 3,
    "workspace_viewer": 1,
    "Workspace Admin": 3,
    "Workspace Member": 3,
    "Workspace Viewer": 1,
}


def membership_level(level: int | None, role: str | None) -> int:
    """A membership row's organization level, as
    ``OrganizationMembership.level_or_legacy`` reads it.

    - A row with no level: its role string's (``ORG_LEVELS``; any other
      string is 0).
    - The stored pair (8, "workspace_admin") that an older data migration
      wrote: Member.
    - Any other row: its integer level as stored.
    """
    if level is None:
        return ORG_LEVELS.get(role or "", 0)
    if level == ADMIN and role == WORKSPACE_ADMIN_ROLE:
        return ORG_LEVELS[WORKSPACE_ADMIN_ROLE]
    return level


def sent_by_org_admin_ids(
    memberships: QuerySet, invites: Iterable[tuple[Any, Any, Any, Any]]
) -> set[Any]:
    """The ids of the invites in ``invites`` that count as sent by an
    organization Admin or Owner.

    ``invites`` holds ``(id, status, sender_id, organization_id)`` tuples.
    ``memberships`` is every organization membership row, unfiltered, on
    the database to read (``OrganizationMembership._base_manager``, of the
    historical model in the migration).

    An invite counts when it is Pending, has a sender, and the sender has an
    active, not deleted membership row in the invite's organization at Admin
    or higher now, by ``membership_level``: Owner or Admin by level or, for
    a row with no level, by role string. A workspace role string never
    counts, nor does the stored pair (8, "workspace_admin"). Nothing else
    counts: not the legacy role on the account, nor a row in another
    organization. Expiry is not read here: 0041 selects only invites that
    have not expired, and the accept refuses an expired invite before it
    asks.

    One plain SELECT of the senders' membership rows, none when no invite
    is Pending with a sender.
    """
    candidates: list[tuple[Any, Any, Any]] = [
        (invite_id, sender_id, organization_id)
        for invite_id, status, sender_id, organization_id in invites
        if status == PENDING and sender_id is not None
    ]
    if not candidates:
        return set()
    pairs: set[tuple[Any, Any]] = {(sender, org) for _id, sender, org in candidates}
    rows: QuerySet = memberships.filter(
        user_id__in={sender for sender, _org in pairs},
        organization_id__in={org for _sender, org in pairs},
        is_active=True,
        deleted=False,
    ).values_list("user_id", "organization_id", "level", "role")
    admins: set[tuple[Any, Any]] = {
        (user_id, org_id)
        for user_id, org_id, level, role in rows
        if (user_id, org_id) in pairs and membership_level(level, role) >= ADMIN
    }
    return {
        invite_id for invite_id, sender, org in candidates if (sender, org) in admins
    }
