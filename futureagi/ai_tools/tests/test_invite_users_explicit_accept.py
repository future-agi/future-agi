"""An active account that is not a member joins only by accepting its invite."""

import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import WorkspaceMembership
from ai_tools.tests.conftest import run_tool
from ai_tools.tests.test_user_tools import (
    _actor_at,
    _another_workspace,
    _has_active_access,
    _homed_elsewhere,
    _legacy_account,
    _member_in_the_organization,
    _never_activated_invitee,
    _pending_invite_for,
    _removed_member,
)
from tfc.constants.levels import Level
from tfc.utils.error_codes import get_error_message

ACCEPT_URL = "/accounts/organization/invite/accept/"
ACCEPT_PAGE = "/auth/jwt/invitation/accept-existing/"


def _rows_here(account, tool_context):
    return OrganizationMembership._base_manager.filter(
        user=account, organization=tool_context.organization
    )


def _past_member(tool_context, home, org_role="Member"):
    """A member removed at ``org_role`` whose account is still on. One homed
    ``here`` is in no other organization; one homed ``elsewhere`` owns another
    and joined this one through an invite it accepted."""
    if home == "here":
        return _removed_member(tool_context, org_role)
    level = Level.STRING_TO_LEVEL[org_role]
    account = _homed_elsewhere(tool_context, active=False)
    _rows_here(account, tool_context).update(role=org_role, level=level)
    joined = _pending_invite_for(
        tool_context, account, level=level, seats=[], invited_by=tool_context.user
    )
    joined.status = InviteStatus.ACCEPTED
    joined.accepted_by = account
    joined.save(update_fields=["status", "accepted_by"])
    return account


def _member_invite_for(tool_context, account, *, email=None):
    """A pending Member invite the organization's Owner sent."""
    return _pending_invite_for(
        tool_context,
        SimpleNamespace(email=email) if account is None else account,
        level=Level.MEMBER,
        seats=[(tool_context.workspace, Level.WORKSPACE_MEMBER)],
        invited_by=tool_context.user,
    )


def _pending_offer(tool_context, email):
    return OrganizationInvite.objects.get(
        organization=tool_context.organization,
        target_email__iexact=email,
        status=InviteStatus.PENDING,
    )


def _offer_state(invite):
    invite.refresh_from_db()
    return (
        invite.status,
        invite.level,
        invite.workspace_access,
        invite.target_email,
        invite.accepted_by_id,
        invite.invited_by_id,
        invite.created_at,
    )


def _invite_and_deliver(params, actor):
    """Run the tool with its emails sent; returns the result and the mailer."""
    with (
        patch("accounts.utils.email_helper") as mailer,
        TestCase.captureOnCommitCallbacks(execute=True),
    ):
        result = run_tool("invite_users", params, actor)
    return result, mailer


def _assert_pending(result):
    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    assert [row["status"] for row in result.data["results"]] == ["pending"]


def _emailed_token(mailer, account):
    """The accept token in the one email sent, which went to ``account``."""
    mailer.assert_called_once()
    _, template, context, recipients = mailer.call_args.args
    assert template == "existing_user_invite.html"
    assert recipients == [account.email]
    assert ACCEPT_PAGE in context["invite_link"]
    return context["invite_link"].rsplit(ACCEPT_PAGE, 1)[1]


def _sign_in(account):
    login = APIClient().post(
        "/accounts/token/",
        {"email": account.email, "password": "testpassword123"},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.content
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {login.json()['access']}")
    return client


@pytest.mark.parametrize("home", ["here", "elsewhere"])
@pytest.mark.parametrize("state", ["removed", "waiting", "cancelled"])
def test_an_active_account_joins_only_through_the_emailed_link(
    tool_context, mocker, state, home
):
    organization = tool_context.organization
    actor = _actor_at(tool_context, "Owner")
    account = _past_member(tool_context, home)
    if state == "waiting":
        # Someone else's invite, which this run takes over.
        _member_invite_for(tool_context, account)
    elif state == "cancelled":
        # Cancelling an invite leaves its waiting row soft-deleted. For an
        # account homed here that is the only row it has anywhere.
        _rows_here(account, tool_context).update(
            deleted=True, deleted_at=timezone.now()
        )
    accept = mocker.spy(OrganizationInvite, "accept")

    result, mailer = _invite_and_deliver({"emails": [account.email]}, actor)

    _assert_pending(result)
    accept.assert_not_called()
    assert not _has_active_access(account, organization)
    invite = _pending_offer(tool_context, account.email)
    assert (invite.accepted_by_id, invite.invited_by_id) == (
        account.id,
        actor.user.id,
    )
    token = _emailed_token(mailer, account)

    # Signing in leaves the invite pending.
    client = _sign_in(account)
    invite.refresh_from_db()
    assert invite.status == InviteStatus.PENDING
    assert not _has_active_access(account, organization)

    accepted = client.post(ACCEPT_URL, {"token": token}, format="json")

    assert accepted.status_code == status.HTTP_200_OK, accepted.content
    invite.refresh_from_db()
    assert invite.status == InviteStatus.ACCEPTED
    membership = _rows_here(account, tool_context).get(deleted=False)
    assert (membership.level, membership.is_active, membership.invited_by_id) == (
        Level.MEMBER,
        True,
        actor.user.id,
    )
    seat = WorkspaceMembership._base_manager.get(
        user=account, workspace=tool_context.workspace
    )
    assert (seat.level, seat.is_active, seat.organization_membership_id) == (
        Level.WORKSPACE_MEMBER,
        True,
        membership.id,
    )


def test_a_current_member_gets_the_workspace_at_once_and_no_email(tool_context):
    actor = _actor_at(tool_context, "Admin")
    member = _member_in_the_organization(tool_context)
    other = _another_workspace(tool_context)

    result, mailer = _invite_and_deliver(
        {"emails": [member.email], "workspace_ids": [str(other.id)]}, actor
    )

    assert not result.is_error, result.content
    assert result.data["errors"] == [], result.content
    assert [row["status"] for row in result.data["results"]] == ["existing"]
    mailer.assert_not_called()
    assert WorkspaceMembership._base_manager.filter(
        user=member, workspace=other, is_active=True, deleted=False
    ).exists()


@pytest.mark.parametrize(
    "kind",
    ["removed", "removed-elsewhere", "member", "legacy", "not-activated", "unknown"],
)
def test_an_invite_bound_to_another_account_is_never_changed(tool_context, kind):
    actor = _actor_at(tool_context, "Owner")
    makers = {
        "removed": lambda: _past_member(tool_context, "here"),
        "removed-elsewhere": lambda: _past_member(tool_context, "elsewhere"),
        "member": lambda: _member_in_the_organization(tool_context),
        "legacy": lambda: _legacy_account(tool_context, "Member"),
        "not-activated": lambda: _never_activated_invitee(tool_context),
        "unknown": lambda: None,
    }
    account = makers[kind]()
    email = account.email if account else f"unknown-{uuid.uuid4().hex[:8]}@example.com"
    pending = _member_invite_for(tool_context, account, email=email)
    pending.accepted_by = _member_in_the_organization(tool_context)
    pending.save(update_fields=["accepted_by"])
    before = _offer_state(pending)
    rows = OrganizationMembership._base_manager.filter(
        user__email=email, organization=tool_context.organization
    ).values_list("pk", "level", "is_active", "invited_by_id")
    rows_before = list(rows)

    # Above what the invite offers, so a change to it would show.
    result, mailer = _invite_and_deliver({"emails": [email], "role": "Admin"}, actor)

    assert result.data["results"] == [], result.content
    assert result.data["errors"] == [
        {"email": email, "error": get_error_message("CANNOT_INVITE_ADDRESS")}
    ]
    mailer.assert_not_called()
    assert _offer_state(pending) == before
    assert list(rows.all()) == rows_before


def test_an_invite_bound_to_the_address_account_elsewhere_can_be_sent_again(
    tool_context,
):
    """A Members page invite names an account of another organization that has
    no membership row here. The tool still changes it, and it stays bound."""
    actor = _actor_at(tool_context, "Owner")
    account = _homed_elsewhere(tool_context, seat_here=False)
    pending = _member_invite_for(tool_context, account)
    pending.accepted_by = account
    pending.save(update_fields=["accepted_by"])

    result, _ = _invite_and_deliver({"emails": [account.email]}, actor)

    _assert_pending(result)
    pending.refresh_from_db()
    assert (pending.status, pending.accepted_by_id, pending.invited_by_id) == (
        InviteStatus.PENDING,
        account.id,
        actor.user.id,
    )


@pytest.mark.parametrize("home", ["here", "elsewhere"])
@pytest.mark.parametrize("removed_role", ["Owner", "Admin"])
@pytest.mark.parametrize("requested", ["Admin", "workspace_member"])
def test_an_admin_cannot_take_over_the_invite_of_a_removed_owner_or_admin(
    tool_context, requested, removed_role, home
):
    owner = _actor_at(tool_context, "Owner")
    admin = _actor_at(tool_context, "Admin")
    removed = _past_member(tool_context, home, removed_role)
    # The Owner may bring this account back, and does so as a Member: an offer
    # the Admin could change if only the invite's own level counted.
    result, _ = _invite_and_deliver({"emails": [removed.email]}, owner)
    _assert_pending(result)
    pending = _pending_offer(tool_context, removed.email)
    assert pending.level == Level.MEMBER
    before = _offer_state(pending)

    result, mailer = _invite_and_deliver(
        {"emails": [removed.email], "role": requested}, admin
    )

    assert result.data["results"] == [], result.content
    assert [error["email"] for error in result.data["errors"]] == [removed.email]
    assert "Reactivate on the Members page" in result.data["errors"][0]["error"]
    mailer.assert_not_called()
    assert _offer_state(pending) == before
    row = _rows_here(removed, tool_context).get()
    assert (row.level, row.is_active, row.invited_by_id) == (
        Level.STRING_TO_LEVEL[removed_role],
        False,
        owner.user.id,
    )
    assert not _has_active_access(removed, tool_context.organization)


def _invited_account(tool_context, kind):
    """The account an invite is for, and its address; ``unknown`` has none."""
    makers = {
        "waiting": lambda: _past_member(tool_context, "here"),
        "waiting-elsewhere": lambda: _past_member(tool_context, "elsewhere"),
        "not-activated": lambda: _never_activated_invitee(tool_context),
        "member": lambda: _member_in_the_organization(tool_context),
        "unknown": lambda: None,
    }
    account = makers[kind]()
    if account is None:
        return None, f"unknown-{uuid.uuid4().hex[:8]}@example.com"
    return account, account.email


@pytest.mark.parametrize("offer", ["their-own", "their-own-expired", "the-owners"])
@pytest.mark.parametrize(
    "kind", ["waiting", "waiting-elsewhere", "not-activated", "member", "unknown"]
)
def test_an_admin_cannot_raise_a_pending_member_invite_to_admin(
    tool_context, kind, offer
):
    admin = _actor_at(tool_context, "Admin")
    account, email = _invited_account(tool_context, kind)
    pending = _member_invite_for(tool_context, account, email=email)
    if offer != "the-owners":
        pending.invited_by = admin.user
        pending.save(update_fields=["invited_by"])
    if offer == "their-own-expired":
        OrganizationInvite.objects.filter(pk=pending.pk).update(
            created_at=timezone.now() - timedelta(days=10)
        )
    before = _offer_state(pending)
    assert pending.is_expired is (offer == "their-own-expired")
    rows = OrganizationMembership._base_manager.filter(
        user__email=email, organization=tool_context.organization
    ).values_list("pk", "level", "is_active", "invited_by_id")
    rows_before = list(rows)

    result, mailer = _invite_and_deliver({"emails": [email], "role": "Admin"}, admin)

    assert result.data["results"] == [], result.content
    assert [error["email"] for error in result.data["errors"]] == [email]
    assert "Only an Owner can raise" in result.data["errors"][0]["error"]
    mailer.assert_not_called()
    assert _offer_state(pending) == before
    assert pending.level == Level.MEMBER
    assert list(rows.all()) == rows_before


@pytest.mark.parametrize(
    ("actor_role", "offered", "role", "level"),
    [
        ("Admin", "Member", "Member", Level.MEMBER),
        ("Admin", "Admin", "Admin", Level.ADMIN),
        ("Admin", "Member", "Viewer", Level.MEMBER),
        # A workspace-only role names no organization level.
        ("Admin", "Viewer", "workspace_member", Level.VIEWER),
        ("Owner", "Member", "Admin", Level.ADMIN),
    ],
)
def test_an_inviter_can_send_their_own_pending_invite_again(
    tool_context, actor_role, offered, role, level
):
    actor = _actor_at(tool_context, actor_role)
    account = _past_member(tool_context, "here")
    pending = _pending_invite_for(
        tool_context,
        account,
        level=Level.STRING_TO_LEVEL[offered],
        seats=[(tool_context.workspace, Level.WORKSPACE_VIEWER)],
        invited_by=actor.user,
    )

    result, mailer = _invite_and_deliver(
        {"emails": [account.email], "role": role}, actor
    )

    _assert_pending(result)
    mailer.assert_called_once()
    pending.refresh_from_db()
    assert (pending.status, pending.level, pending.invited_by_id) == (
        InviteStatus.PENDING,
        level,
        actor.user.id,
    )
    assert not _has_active_access(account, tool_context.organization)


@pytest.mark.parametrize("requested", ["Owner", "Admin", "workspace_admin"])
def test_an_admin_cannot_raise_themselves_through_an_invite(tool_context, requested):
    admin = _actor_at(tool_context, "Admin")
    # An Owner's offer at the Admin's own address: a run must not accept it.
    pending = _pending_invite_for(
        tool_context,
        admin.user,
        level=Level.OWNER,
        seats=[(tool_context.workspace, Level.WORKSPACE_ADMIN)],
        invited_by=tool_context.user,
    )
    before = _offer_state(pending)

    result, mailer = _invite_and_deliver(
        {"emails": [admin.user.email], "role": requested}, admin
    )

    if requested == "Owner":
        assert result.error_code == "PERMISSION_DENIED", result.content
    else:
        assert result.data["results"] == [], result.content
        assert "Already invited" in result.data["errors"][0]["error"]
    mailer.assert_not_called()
    assert _offer_state(pending) == before
    row = _rows_here(admin.user, tool_context).get()
    assert (row.level, row.is_active) == (Level.ADMIN, True)


@pytest.mark.parametrize("last_offer", ["cancelled", "their-own"])
def test_an_admin_cannot_bring_back_an_admin_marked_as_removed(
    tool_context, last_offer
):
    """The Members page marks the row of a member it removes, and Reactivate
    reads that row after a cancelled invite soft-deleted it. Neither that nor
    an open invite of the Admin's own puts the account in the Admin's reach."""
    admin = _actor_at(tool_context, "Admin")
    removed = _past_member(tool_context, "here", "Admin")
    now = timezone.now()
    rows = _rows_here(removed, tool_context)
    rows.update(removed_at=now)
    if last_offer == "cancelled":
        rows.update(deleted=True, deleted_at=now)
    else:
        _pending_invite_for(
            tool_context,
            removed,
            level=Level.ADMIN,
            seats=[(tool_context.workspace, Level.WORKSPACE_ADMIN)],
            invited_by=admin.user,
        )

    result, mailer = _invite_and_deliver({"emails": [removed.email]}, admin)

    assert result.data["results"] == [], result.content
    assert [error["email"] for error in result.data["errors"]] == [removed.email]
    assert "Reactivate on the Members page" in result.data["errors"][0]["error"]
    mailer.assert_not_called()
    assert not _has_active_access(removed, tool_context.organization)


@pytest.mark.parametrize("case", ["alone", "lowercase-invite", "lowercase-twin"])
def test_a_mixed_case_account_is_invited_and_accepts(tool_context, case):
    actor = _actor_at(tool_context, "Owner")
    account = _past_member(tool_context, "here")
    stored = f"Mixed.Case-{uuid.uuid4().hex[:8]}@example.com"
    User._base_manager.filter(pk=account.pk).update(email=stored)
    account.refresh_from_db()
    typed = stored.lower()
    if case == "lowercase-invite":
        _member_invite_for(tool_context, None, email=typed)
    elif case == "lowercase-twin":
        # Another organization's account at the address in lower case, which
        # an invite written in lower case would name instead.
        User.objects.create_user(
            email=typed,
            password="testpassword123",
            name="Twin",
            organization=Organization.objects.create(name="Twin Org"),
        )

    result, mailer = _invite_and_deliver({"emails": [typed]}, actor)

    _assert_pending(result)
    assert [row["email"] for row in result.data["results"]] == [typed]
    invite = _pending_offer(tool_context, stored)
    assert invite.accepted_by_id == account.id
    assert invite.target_email == (typed if case == "lowercase-invite" else stored)
    token = _emailed_token(mailer, account)

    accepted = _sign_in(account).post(ACCEPT_URL, {"token": token}, format="json")

    assert accepted.status_code == status.HTTP_200_OK, accepted.content
    invite.refresh_from_db()
    assert (invite.status, invite.accepted_by_id) == (
        InviteStatus.ACCEPTED,
        account.id,
    )
    assert _rows_here(account, tool_context).get().is_active
