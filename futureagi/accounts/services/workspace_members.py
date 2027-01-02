import structlog
from django.db.models import Q
from django.utils import timezone

from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import (
    OrganizationMembership,
    org_admin_q,
)
from accounts.models.workspace import WorkspaceMembership, admitted_seat_level
from accounts.utils import build_invite_links
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

logger = structlog.get_logger(__name__)


_ALLOWED_SORT_FIELDS = {
    "name",
    "email",
    "ws_level",
    "status",
    "type",
    "date_joined",
    "created_at",
}


def listed_seat_level(seat, org_level) -> int:
    """The level the member lists show for a seat, which their edit forms send
    back. Below organization Admin, a seat that ranks as Workspace Admin only by
    an old organization role text ("Owner", "Admin") shows what it gives."""
    level: int = seat.level_or_legacy
    if org_level < Level.ADMIN and level >= Level.WORKSPACE_ADMIN:
        return admitted_seat_level(seat)
    return level


def _member_row(
    *,
    row_id,
    name,
    email,
    ws_level,
    status,
    created_at,
    member_type,
    org_level=None,
    auto_access=False,
    invite_link=None,
):
    """Single source of the member-row shape (was hand-built in 3 places).

    Derives the ws/org role strings from the integer levels so the columns
    can't drift between the explicit-member, auto-access-admin and pending-
    invite sources. Shape is contracted by
    ``accounts.serializers.rbac.WorkspaceMemberRowSerializer``.
    """
    row = {
        "id": str(row_id),
        "name": name or "",
        "email": email,
        "ws_level": ws_level,
        "ws_role": Level.to_ws_string(ws_level) if ws_level is not None else None,
        "org_level": org_level,
        "org_role": Level.to_org_string(org_level) if org_level is not None else None,
        "status": status,
        "created_at": created_at or "",
        "type": member_type,
        "auto_access": auto_access,
    }
    # Omitted rather than nulled, matching the organization member list.
    if invite_link:
        row["invite_link"] = invite_link
    return row


def list_workspace_members(
    *,
    workspace,
    organization,
    search="",
    filter_status=None,
    filter_role=None,
    sort="-created_at",
    page=1,
    limit=20,
    viewer_org_level=0,
):
    if workspace is None or organization is None:
        raise ValueError("workspace and organization are required")
    if workspace.organization_id != organization.id:
        raise ValueError("workspace does not belong to organization")

    rows, explicit_user_ids = _explicit_members(workspace, organization)
    rows.extend(_auto_access_admins(organization, explicit_user_ids))
    rows = _merge_pending_invites(rows, organization, workspace, viewer_org_level)
    rows = _apply_filters(rows, search, filter_status, filter_role)
    rows = _apply_sort(rows, sort)

    total = len(rows)
    start = (page - 1) * limit
    return {
        "results": rows[start : start + limit],
        "total": total,
        "page": page,
        "limit": limit,
    }


def org_member_user_ids(organization):
    """Ids of the users who are members of ``organization`` (an instance or id).

    Matches ``User.get_membership_level(organization) is not None``: an active,
    non-deleted membership of the organization, or, for an account with no
    membership row of any state (deleted rows included) for that organization,
    the legacy ``User.organization`` link. A removed member, whose row is
    inactive or deleted, is not a member whatever ``User.organization`` still
    says. ``None`` has no members.
    """
    from accounts.models.user import User

    org_id = getattr(organization, "pk", organization)
    if org_id is None:
        return User.objects.none().values("id")
    active = OrganizationMembership.no_workspace_objects.filter(
        organization_id=org_id, is_active=True
    ).values("user_id")
    with_any_row = OrganizationMembership._base_manager.filter(
        organization_id=org_id
    ).values("user_id")
    return User.objects.filter(
        Q(id__in=active) | (Q(organization_id=org_id) & ~Q(id__in=with_any_row))
    ).values("id")


def is_member_elsewhere(user, organization) -> bool:
    """Whether ``user`` is a member of an organization other than ``organization``.

    A member as in ``org_member_user_ids``. Somebody who leaves ``organization``
    keeps their account only then. Ask after the membership in ``organization`` is
    written: every such write locks the person's scope revision, so it waits for a
    request that creates or joins another organization at this moment, and the answer
    counts that one.
    """
    from accounts.models.user import User

    rows = OrganizationMembership._base_manager.filter(user_id=user.pk)
    return (
        OrganizationMembership.no_workspace_objects.filter(
            user_id=user.pk, is_active=True
        )
        .exclude(organization_id=organization.pk)
        .exists()
        or User.objects.filter(pk=user.pk, organization_id__isnull=False)
        .exclude(organization_id=organization.pk)
        .exclude(organization_id__in=rows.values("organization_id"))
        .exists()
    )


def deactivate_org_membership(user, organization) -> None:
    """Make the membership of ``user`` in ``organization`` inactive.

    An older account can be a member through its organization link alone. It gets the
    record it never had, inactive and with its role: any record ends what the link
    gives (``org_member_user_ids``), and Reactivate finds it. Call with the account's
    row locked.
    """
    rows = OrganizationMembership._base_manager.filter(
        user=user, organization=organization
    )
    if rows.filter(deleted=False).update(is_active=False, updated_at=timezone.now()):
        return
    if user.organization_id == organization.pk and not rows.exists():
        role = user.organization_role or OrganizationRoles.MEMBER_VIEW_ONLY
        OrganizationMembership.no_workspace_objects.create(
            user=user,
            organization=organization,
            role=role,
            level=Level.ORG_STRING_TO_LEVEL.get(role, Level.VIEWER),
            is_active=False,
        )


def seats_still_in_organization(ws_memberships, organization):
    """The workspace seats in ``ws_memberships`` whose user still belongs to
    ``organization``, by the rule of the workspace member list.

    ``ws_memberships`` should select ``user`` and ``organization_membership``.
    """
    seats = _seats_with_org_membership(ws_memberships, organization)
    return [ws_mem for ws_mem, _org_mem, _null_link in seats]


def _seats_with_org_membership(ws_memberships, organization):
    """``(ws_mem, org_mem, null_link)`` for each seat kept, in input order.

    Keep a workspace row only while its user still belongs to the
    organization: an active, non-deleted membership, or the legacy case of an
    account with no membership row of any state (as get_membership_level),
    whose ``org_mem`` is None.
    """
    org_membership_by_user = {
        om.user_id: om
        for om in OrganizationMembership.objects.filter(
            organization=organization, is_active=True, deleted=False
        )
    }

    resolved = []
    legacy_candidates = {}
    for ws_mem in ws_memberships:
        user = ws_mem.user
        linked = ws_mem.organization_membership
        org_mem = None
        if (
            linked is not None
            and linked.is_active
            and not linked.deleted
            and linked.organization_id == organization.id
        ):
            org_mem = linked
        else:
            org_mem = org_membership_by_user.get(user.id)
        if org_mem is None and user.organization_id == organization.id:
            legacy_candidates[user.id] = user
        resolved.append((ws_mem, org_mem, linked is None))

    users_with_any_row = set()
    if legacy_candidates:
        users_with_any_row = set(
            OrganizationMembership._base_manager.filter(
                organization=organization, user_id__in=list(legacy_candidates)
            ).values_list("user_id", flat=True)
        )

    kept = []
    for ws_mem, org_mem, null_link in resolved:
        user_id = ws_mem.user.id
        if org_mem is None and (
            user_id not in legacy_candidates or user_id in users_with_any_row
        ):
            continue
        kept.append((ws_mem, org_mem, null_link))
    return kept


def _explicit_members(workspace, organization):
    # The workspace is already authorized by the caller; the ambient request
    # workspace must not narrow it further. This manager also leaves out
    # soft-deleted rows.
    ws_memberships = WorkspaceMembership.no_workspace_objects.filter(
        workspace=workspace,
        is_active=True,
        deleted=False,
        user__is_active=True,
    ).select_related("user", "organization_membership")
    seats = _seats_with_org_membership(ws_memberships, organization)

    rows = []
    explicit_user_ids = set()
    fallback_user_ids = []
    for ws_mem, org_mem, null_link in seats:
        user = ws_mem.user
        if org_mem is not None:
            org_level = org_mem.level_or_legacy
            if null_link:
                fallback_user_ids.append(str(user.id))
        else:
            # A legacy account with no membership row for the organization.
            org_level = Level.ORG_STRING_TO_LEVEL.get(
                user.organization_role or "", Level.VIEWER
            )
        explicit_user_ids.add(user.id)
        rows.append(
            _member_row(
                row_id=user.id,
                name=user.name,
                email=user.email,
                ws_level=listed_seat_level(ws_mem, org_level),
                org_level=org_level,
                status="Active",
                created_at=(
                    ws_mem.created_at.isoformat()
                    if getattr(ws_mem, "created_at", None)
                    else ""
                ),
                member_type="member",
            )
        )

    if fallback_user_ids:
        # Surfaces the data drift the 0022 backfill is meant to heal; this log
        # should stop firing once prod NULL count holds at 0. TODO(TH-5928): remove.
        logger.warning(
            "workspace_member_list_null_org_fk",
            workspace_id=str(workspace.id),
            user_ids=fallback_user_ids,
        )
    return rows, explicit_user_ids


def _auto_access_admins(organization, explicit_user_ids):
    org_admins = (
        OrganizationMembership.objects.filter(
            organization=organization, is_active=True, user__is_active=True
        )
        .filter(org_admin_q())
        .select_related("user")
    )
    rows = []
    for org_mem in org_admins:
        if org_mem.user_id in explicit_user_ids:
            continue
        user = org_mem.user
        rows.append(
            _member_row(
                row_id=user.id,
                name=user.name,
                email=user.email,
                ws_level=Level.WORKSPACE_ADMIN,
                org_level=org_mem.level_or_legacy,
                status="Active",
                created_at=(org_mem.joined_at.isoformat() if org_mem.joined_at else ""),
                member_type="member",
                auto_access=True,
            )
        )
    return rows


def _merge_pending_invites(member_rows, organization, workspace, viewer_org_level=0):
    invites = _pending_invites(organization, workspace, viewer_org_level)
    invited_emails = {inv["email"] for inv in invites}
    deduped = [r for r in member_rows if r["email"] not in invited_emails]
    deduped.extend(invites)
    return deduped


def _pending_invites(organization, workspace, viewer_org_level=0):
    qs = OrganizationInvite.objects.filter(
        organization=organization, status=InviteStatus.PENDING
    )
    invites = list(qs)
    invite_links = build_invite_links(invites)
    results = []
    for inv in invites:
        ws_match = None
        if inv.workspace_access:
            for entry in inv.workspace_access:
                if str(entry.get("workspace_id")) == str(workspace.id):
                    ws_match = entry
                    break
        # Admin+ invites auto-access every workspace, so include them even
        # without a workspace_access entry for this workspace.
        if ws_match is None and inv.level < Level.ADMIN:
            continue
        ws_level = (
            ws_match.get("level", Level.WORKSPACE_ADMIN)
            if ws_match
            else Level.WORKSPACE_ADMIN
        )
        # The link claims the invite, so whoever reads one can take that seat.
        # Compare against the invite's own level rather than a fixed rank: a
        # workspace admin must not receive the link for a MEMBER invite they
        # could never create, and an org admin must not receive one for an
        # Owner invite.
        invite_link = None
        if viewer_org_level >= inv.level:
            invite_link = invite_links.get(inv.pk)

        results.append(
            _member_row(
                row_id=inv.id,
                name=inv.target_email.split("@")[0],
                email=inv.target_email,
                ws_level=ws_level,
                org_level=inv.level,
                status=inv.effective_status,
                created_at=inv.created_at.isoformat() if inv.created_at else "",
                member_type="invite",
                invite_link=invite_link,
            )
        )
    return results


def _apply_filters(rows, search, filter_status, filter_role):
    if search:
        s = search.lower()
        rows = [
            r
            for r in rows
            if s in r.get("name", "").lower() or s in r.get("email", "").lower()
        ]
    if filter_status:
        rows = [r for r in rows if r["status"] in filter_status]
    if filter_role:
        ws_levels = set()
        for val in filter_role:
            val = str(val)
            if val.startswith("ws_"):
                ws_levels.add(int(val[3:]))
            else:
                try:
                    ws_levels.add(int(val))
                except ValueError:
                    pass
        if ws_levels:
            rows = [r for r in rows if r.get("ws_level") in ws_levels]
    return rows


def _apply_sort(rows, sort):
    reverse = sort.startswith("-")
    key = sort.lstrip("-")
    if key not in _ALLOWED_SORT_FIELDS:
        key = "name"
    rows.sort(
        key=lambda r: (r.get(key) is None, r.get(key) or ""),
        reverse=reverse,
    )
    return rows
