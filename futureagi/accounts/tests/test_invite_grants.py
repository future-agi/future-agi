"""Rules of ``check_pending_invite_grant``: which levels an actor may offer on
a new or existing organization invite, for each operation."""

from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.services.invite_grants import (
    INVITE_CANCEL,
    INVITE_CREATE,
    INVITE_OVERWRITE,
    INVITE_RESEND,
    InviteGrantRefused,
    check_pending_invite_grant,
    invite_workspace_levels,
)
from tfc.constants.levels import INVITE_VALIDITY_DAYS, Level

V, M, A, OW = Level.VIEWER, Level.MEMBER, Level.ADMIN, Level.OWNER
WV, WM, WA = Level.WORKSPACE_VIEWER, Level.WORKSPACE_MEMBER, Level.WORKSPACE_ADMIN
CR, RS, OV, CA = INVITE_CREATE, INVITE_RESEND, INVITE_OVERWRITE, INVITE_CANCEL
ON_EXISTING = (RS, OV, CA)


def _member(organization, email, level):
    account = User.objects.create_user(
        email=email,
        password="pass123",
        name=email.split("@")[0],
        organization=organization,
        organization_role=Level.to_org_string(level),
    )
    OrganizationMembership.objects.create(
        user=account,
        organization=organization,
        role=Level.to_org_string(level),
        level=level,
        is_active=True,
    )
    return account


def _ws_row(account, workspace, level):
    org_row = OrganizationMembership.objects.get(
        user=account, organization=workspace.organization
    )
    WorkspaceMembership._base_manager.create(
        workspace=workspace,
        user=account,
        role=Level.to_ws_role(level),
        level=level,
        organization_membership=org_row,
        is_active=True,
    )


@pytest.fixture
def world(organization, user, workspace):
    """Workspaces ``a`` (the default) and ``b``, and the actors:

    - ``owner``: org Owner;
    - ``admin``: org Admin;
    - ``sub``: org Member, Workspace Admin of ``a`` only;
    - ``sub2``: org Member, Workspace Admin of ``a`` and ``b``;
    - ``member``: org Member, Workspace Member of ``a``;
    - ``other``: a member of another organization only.
    """
    second = Workspace.objects.create(
        name="Grants Second", organization=organization, is_active=True, created_by=user
    )
    actors = {
        "owner": user,
        "admin": _member(organization, "grants-admin@futureagi.com", A),
        "sub": _member(organization, "grants-sub@futureagi.com", M),
        "sub2": _member(organization, "grants-sub2@futureagi.com", M),
        "member": _member(organization, "grants-member@futureagi.com", M),
    }
    _ws_row(actors["sub"], workspace, WA)
    _ws_row(actors["sub2"], workspace, WA)
    _ws_row(actors["sub2"], second, WA)
    _ws_row(actors["member"], workspace, WM)
    other_org = Organization.objects.create(name="Grants Other")
    actors["other"] = _member(other_org, "grants-other@futureagi.com", OW)
    return SimpleNamespace(
        organization=organization,
        owner=user,
        workspaces={"a": workspace, "b": second},
        actors=actors,
    )


def _levels(world, spec):
    return {str(world.workspaces[name].id): level for name, level in spec}


def _invite(world, level, spec, *, expired=False, organization=None):
    invite = OrganizationInvite.objects.create(
        organization=organization or world.organization,
        target_email="grants-invitee@example.com",
        level=level,
        workspace_access=[
            {"workspace_id": str(world.workspaces[name].id), "level": ws_level}
            for name, ws_level in spec
        ],
        invited_by=world.owner,
        status=InviteStatus.PENDING,
    )
    if expired:
        OrganizationInvite.objects.filter(id=invite.id).update(
            created_at=timezone.now() - timedelta(days=INVITE_VALIDITY_DAYS + 1)
        )
        invite.refresh_from_db()
        assert invite.is_expired
    return invite


def _check(world, actor, operation, org_level, requested, invite):
    check_pending_invite_grant(
        world.actors[actor],
        world.organization,
        operation=operation,
        org_level=org_level,
        workspace_levels=_levels(world, requested),
        existing_invite=invite,
    )


def _expect(allowed, run):
    if allowed:
        run()
    else:
        with pytest.raises(InviteGrantRefused):
            run()


# Org Admin and Owner: each operation against an invite below, at or above
# the actor's level, at the invite's own level. (Nothing is above an Owner.)
# operation, actor, invite level, allowed
_RANK_CASES = [
    # create and overwrite: strict outranking, and the level must be offerable
    *[(op, "admin", OW, False) for op in (CR, OV)],
    *[(op, "admin", A, False) for op in (CR, OV)],
    *[(op, "admin", M, True) for op in (CR, OV)],
    *[(op, "owner", OW, True) for op in (CR, OV)],
    *[(op, "owner", A, True) for op in (CR, OV)],
    # resend at the invite's level: at or above it
    (RS, "admin", OW, False),
    (RS, "admin", A, True),
    (RS, "admin", M, True),
    (RS, "owner", OW, True),
    (RS, "owner", A, True),
    # cancel: strict outranking, never an invite above the actor
    (CA, "admin", OW, False),
    (CA, "admin", A, False),
    (CA, "admin", M, True),
    (CA, "owner", OW, True),
    (CA, "owner", A, True),
]


@pytest.mark.parametrize(
    "operation, actor, invite_level, allowed",
    _RANK_CASES,
    ids=[
        f"{op}-{actor}-{Level.to_org_string(level).lower()}-invite"
        for op, actor, level, _ in _RANK_CASES
    ],
)
def test_org_admin_rank_rules(world, operation, actor, invite_level, allowed):
    invite = _invite(world, invite_level, [("b", WA)])

    _expect(
        allowed,
        lambda: _check(world, actor, operation, invite_level, [("b", WA)], invite),
    )


# id, operation, actor, requested org level, existing invite level, allowed
_ORG_ADMIN_CASES = [
    ("owner-creates-owner", CR, "owner", OW, None, True),
    ("admin-creates-admin", CR, "admin", A, None, True),
    ("admin-creates-owner", CR, "admin", OW, None, False),
    ("admin-resend-raises-member-to-admin", RS, "admin", A, M, True),
    ("admin-resend-lowers-admin-to-member", RS, "admin", M, A, False),
    ("admin-resend-raises-member-to-owner", RS, "admin", OW, M, False),
    ("owner-resend-raises-admin-to-owner", RS, "owner", OW, A, True),
    ("admin-overwrite-lowers-member", OV, "admin", V, M, True),
    ("admin-overwrite-lowers-owner", OV, "admin", M, OW, False),
]


@pytest.mark.parametrize(
    "operation, actor, org_level, invite_level, allowed",
    [case[1:] for case in _ORG_ADMIN_CASES],
    ids=[case[0] for case in _ORG_ADMIN_CASES],
)
def test_org_admin_level_changes(
    world, operation, actor, org_level, invite_level, allowed
):
    invite = None if invite_level is None else _invite(world, invite_level, [])

    _expect(allowed, lambda: _check(world, actor, operation, org_level, [], invite))


# Below org Admin, a new invite.
# id, actor, requested org level, requested workspaces, allowed
_SUB_CREATE_CASES = [
    ("sub-offers-viewer", "sub", V, [("a", WM)], True),
    ("sub-offers-viewer-no-workspace", "sub", V, [], True),
    ("sub-offers-member", "sub", M, [("a", WM)], False),
    ("sub-names-unmanaged-workspace", "sub", V, [("a", WM), ("b", WV)], False),
    ("sub-offers-workspace-admin", "sub", V, [("a", WA)], False),
    ("sub2-offers-both-workspaces", "sub2", V, [("a", WM), ("b", WV)], True),
    ("member-not-workspace-admin", "member", V, [("a", WV)], False),
    ("other-organization-actor", "other", V, [], False),
]


@pytest.mark.parametrize(
    "actor, org_level, requested, allowed",
    [case[1:] for case in _SUB_CREATE_CASES],
    ids=[case[0] for case in _SUB_CREATE_CASES],
)
def test_below_admin_create_rules(world, actor, org_level, requested, allowed):
    _expect(allowed, lambda: _check(world, actor, CR, org_level, requested, None))


# Below org Admin, an existing invite: the same rules for resend, overwrite
# and cancel.
# id, actor, requested org level, requested workspaces, existing invite as
# (org level, workspaces), allowed
_SUB_EXISTING_CASES = [
    ("sub-same-level", "sub", V, [("a", WM)], (V, [("a", WM)]), True),
    ("sub-raises-viewer-invite", "sub", M, [("a", WM)], (V, [("a", WM)]), False),
    ("sub-lowers-member-invite", "sub", V, [("a", WM)], (M, [("a", WM)]), False),
    ("sub-keeps-member-invite", "sub", M, [("a", WM)], (M, [("a", WM)]), False),
    ("sub-admin-invite", "sub", A, [("a", WA)], (A, [("a", WA)]), False),
    (
        "sub-invite-has-unmanaged-workspace",
        "sub",
        V,
        [("a", WM)],
        (V, [("a", WM), ("b", WM)]),
        False,
    ),
    ("sub-invite-has-workspace-admin", "sub", V, [], (V, [("a", WA)]), False),
    ("sub-invite-without-workspace", "sub", V, [], (V, []), False),
    (
        "sub2-invite-to-both-workspaces",
        "sub2",
        V,
        [("a", WM), ("b", WM)],
        (V, [("a", WM), ("b", WM)]),
        True,
    ),
    ("member-not-workspace-admin", "member", V, [("a", WV)], (V, [("a", WV)]), False),
    ("other-organization-actor", "other", V, [("a", WV)], (V, [("a", WV)]), False),
]


@pytest.mark.parametrize(
    "operation, actor, org_level, requested, existing, allowed",
    [(op, *case[1:]) for op in ON_EXISTING for case in _SUB_EXISTING_CASES],
    ids=[f"{op}-{case[0]}" for op in ON_EXISTING for case in _SUB_EXISTING_CASES],
)
def test_below_admin_existing_invite_rules(
    world, operation, actor, org_level, requested, existing, allowed
):
    invite = _invite(world, *existing)

    _expect(
        allowed, lambda: _check(world, actor, operation, org_level, requested, invite)
    )


@pytest.mark.parametrize("operation", (RS, CA))
def test_workspace_admin_cannot_resend_or_cancel_expired_invite(world, operation):
    invite = _invite(world, V, [("a", WM)], expired=True)

    with pytest.raises(InviteGrantRefused):
        _check(world, "sub", operation, V, [("a", WM)], invite)


def test_workspace_admin_may_offer_again_over_expired_invite_within_authority(world):
    invite = _invite(world, V, [("a", WM)], expired=True)

    _check(world, "sub", OV, V, [("a", WM)], invite)


@pytest.mark.parametrize(
    "actor, org_level, requested, existing",
    [
        ("sub", V, [("a", WM)], (V, [("a", WM), ("b", WM)])),
        ("sub", V, [("a", WM), ("b", WV)], (V, [("a", WM)])),
        ("sub", V, [("a", WA)], (V, [("a", WM)])),
        ("sub", M, [("a", WM)], (V, [("a", WM)])),
        ("member", V, [("a", WV)], (V, [("a", WV)])),
    ],
    ids=[
        "offer-has-unmanaged-workspace",
        "request-names-unmanaged-workspace",
        "request-offers-workspace-admin",
        "request-raises-level",
        "actor-not-workspace-admin",
    ],
)
def test_expired_invite_overwrite_outside_authority_is_refused(
    world, actor, org_level, requested, existing
):
    invite = _invite(world, *existing, expired=True)

    with pytest.raises(InviteGrantRefused):
        _check(world, actor, OV, org_level, requested, invite)


@pytest.mark.parametrize("operation", ON_EXISTING)
def test_org_admin_may_act_on_expired_invite(world, operation):
    invite = _invite(world, V, [("b", WM)], expired=True)

    _check(world, "admin", operation, V, [("b", WM)], invite)


@pytest.mark.parametrize("operation", [CR, *ON_EXISTING])
def test_invite_from_another_organization_is_refused(world, operation):
    other_org = world.actors["other"].organization
    invite = _invite(world, V, [], organization=other_org)

    with pytest.raises(InviteGrantRefused):
        _check(world, "owner", operation, V, [], invite)


def test_unknown_operation_is_a_value_error(world):
    with pytest.raises(ValueError):
        _check(world, "owner", "promote", V, [], None)


@pytest.mark.parametrize("operation", ON_EXISTING)
def test_operation_on_existing_invite_needs_one(world, operation):
    with pytest.raises(ValueError):
        _check(world, "owner", operation, V, [], None)


def test_refusal_message_is_fixed():
    assert str(InviteGrantRefused()) == InviteGrantRefused.message


def test_invite_workspace_levels_reads_the_invite(world):
    workspace = world.workspaces["a"]
    invite = _invite(world, V, [("a", WM)])
    invite.workspace_access.append({"workspace_id": str(world.workspaces["b"].id)})
    invite.workspace_access.append({"level": WA})

    assert invite_workspace_levels(invite) == {
        str(workspace.id): WM,
        str(world.workspaces["b"].id): WV,
    }
