"""Joining an organization from the link in its invite email.

An invite to an address that already has an account is accepted only by
following the link in the invite email while signed in to that account. The
link carries a token bound to the invite and to the account's id and email,
so following it shows the person controls the address the invite went to.
Reading the link changes nothing; joining is a separate POST. Every link the
server will not honour gets the same answer.
"""

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.core.cache import cache
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.invite_tokens import (
    invite_join_token_generator,
    invite_token_generator,
)
from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.views.invite_join import (
    INVITE_JOIN_LINK_REFUSED,
    InviteJoinPreviewThrottle,
    InviteJoinUserThrottle,
)
from tfc.constants.levels import INVITE_VALIDITY_DAYS, Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import sign_in

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clear_throttles():
    cache.clear()
    yield
    cache.clear()


def _invite_into_another_org(account):
    """A pending invite for ``account``'s own address into a new organization."""
    other = Organization.objects.create(name="Inviting Org")
    other_ws = Workspace.objects.create(
        name="Inviting Default",
        organization=other,
        is_default=True,
        is_active=True,
        created_by=account,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=account,
        organization=other,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
    )
    invite = OrganizationInvite.objects.create(
        organization=other,
        target_email=account.email,
        status=InviteStatus.PENDING,
        level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": str(other_ws.id), "level": Level.WORKSPACE_MEMBER}
        ],
    )
    return other, other_ws, membership, invite


@pytest.fixture
def invited(user):
    """A pending invite for ``user``'s own address into another organization."""
    return _invite_into_another_org(user)


def _another_account(email):
    organization = Organization.objects.create(name=f"Home of {email}")
    account = User.objects.create_user(
        email=email,
        password="testpassword123",
        name="Another Account",
        organization=organization,
        organization_role=OrganizationRoles.OWNER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=account,
        organization=organization,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    Workspace.objects.create(
        name=f"Default of {email}",
        organization=organization,
        is_default=True,
        is_active=True,
        created_by=account,
    )
    return account


def _url(invite, token):
    return f"/accounts/organization/invite/join/{invite.id}/{token}/"


def _token(invite, account):
    return invite_join_token_generator.make_join_token(invite, account)


def _assert_refused(response):
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert INVITE_JOIN_LINK_REFUSED in response.content.decode()


def _assert_still_pending(invite, membership):
    invite.refresh_from_db()
    membership.refresh_from_db()
    assert invite.status == InviteStatus.PENDING
    assert invite.accepted_by_id is None
    assert membership.is_active is False


def test_reading_the_link_shows_the_offer_and_changes_nothing(user, invited):
    other, _, membership, invite = invited

    response = sign_in(user).get(_url(invite, _token(invite, user)))

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["organization_name"] == other.name
    assert result["org_level"] == Level.MEMBER
    assert result["org_role"] == Level.to_org_string(Level.MEMBER)
    _assert_still_pending(invite, membership)


def test_joining_from_the_link_accepts_the_invite(user, invited):
    other, other_ws, membership, invite = invited

    response = sign_in(user).post(_url(invite, _token(invite, user)))

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["organization_id"] == str(other.id)
    invite.refresh_from_db()
    membership.refresh_from_db()
    assert invite.status == InviteStatus.ACCEPTED
    assert invite.accepted_by_id == user.id
    assert membership.is_active is True
    assert WorkspaceMembership.no_workspace_objects.get(
        user=user, workspace=other_ws
    ).is_active


def test_someone_in_no_organization_joins_from_the_link(user, organization, invited):
    other, _, membership, invite = invited
    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(is_active=False)

    response = sign_in(user).post(_url(invite, _token(invite, user)))

    assert response.status_code == status.HTTP_200_OK, response.content
    membership.refresh_from_db()
    assert membership.is_active is True


def test_a_token_made_for_another_account_is_refused(user, invited):
    _, _, membership, invite = invited
    someone = _another_account("someone-else@futureagi.com")

    response = sign_in(user).post(_url(invite, _token(invite, someone)))

    _assert_refused(response)
    _assert_still_pending(invite, membership)


def test_a_signed_out_request_neither_reads_nor_joins(user, invited):
    _, _, membership, invite = invited
    client = APIClient()
    url = _url(invite, _token(invite, user))

    for response in (client.get(url), client.post(url)):
        assert response.status_code in (
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ), response.content
        assert "organization_name" not in response.content.decode()
    _assert_still_pending(invite, membership)


def test_a_token_for_another_invite_is_refused(user, invited):
    _, _, membership, invite = invited
    _, _, other_membership, other_invite = _invite_into_another_org(user)
    client = sign_in(user)

    _assert_refused(client.get(_url(other_invite, _token(invite, user))))
    _assert_refused(client.post(_url(other_invite, _token(invite, user))))
    _assert_refused(client.post(_url(invite, _token(other_invite, user))))

    _assert_still_pending(invite, membership)
    _assert_still_pending(other_invite, other_membership)


def test_a_cancelled_invites_token_is_refused_on_its_replacement(user, invited):
    other, _, membership, invite = invited
    token = _token(invite, user)
    OrganizationInvite.objects.filter(pk=invite.pk).update(
        status=InviteStatus.CANCELLED
    )
    # The organization invites the same address again: a new invite, with
    # the same organization, account and email as the cancelled one.
    replacement = OrganizationInvite.objects.create(
        organization=other,
        target_email=user.email,
        status=InviteStatus.PENDING,
        level=Level.MEMBER,
        workspace_access=invite.workspace_access,
    )

    _assert_refused(sign_in(user).post(_url(replacement, token)))

    _assert_still_pending(replacement, membership)


def test_other_account_link_tokens_are_refused(user, invited):
    _, _, membership, invite = invited
    client = sign_in(user)
    offer_links = invite_token_generator.for_offer(invite)
    mailbox_links = invite_token_generator.for_offer(invite, mailbox_only=True)
    others = [
        invite_token_generator.make_token(user),
        f"offer-{offer_links.make_token(user)}",
        f"mail-{mailbox_links.make_token(user)}",
        default_token_generator.make_token(user),
    ]

    for token in others:
        _assert_refused(client.post(_url(invite, token)))
    _assert_still_pending(invite, membership)


def test_another_signed_in_account_cannot_use_the_link(user, invited):
    _, _, membership, invite = invited
    someone = _another_account("someone-else@futureagi.com")
    link = _url(invite, _token(invite, user))

    read = sign_in(someone).get(link)
    joined = sign_in(someone).post(link)

    _assert_refused(read)
    _assert_refused(joined)
    _assert_still_pending(invite, membership)
    assert not OrganizationMembership.no_workspace_objects.filter(
        user=someone, organization=invite.organization, is_active=True
    ).exists()


def test_an_expired_invite_is_refused(user, invited):
    _, _, membership, invite = invited
    OrganizationInvite.objects.filter(pk=invite.pk).update(
        created_at=timezone.now() - timedelta(days=INVITE_VALIDITY_DAYS + 1)
    )

    response = sign_in(user).post(_url(invite, _token(invite, user)))

    _assert_refused(response)
    _assert_still_pending(invite, membership)


def test_a_cancelled_invite_is_refused(user, invited):
    _, _, membership, invite = invited
    token = _token(invite, user)
    OrganizationInvite.objects.filter(pk=invite.pk).update(
        status=InviteStatus.CANCELLED
    )

    response = sign_in(user).post(_url(invite, token))

    _assert_refused(response)
    invite.refresh_from_db()
    membership.refresh_from_db()
    assert invite.status == InviteStatus.CANCELLED
    assert membership.is_active is False


@pytest.mark.parametrize("accepted_elsewhere", [False, True])
def test_an_offer_that_is_not_pending_is_refused(user, invited, accepted_elsewhere):
    """A link for an offer that is not pending, one marked Expired or one
    another account accepted, is refused on reading and on joining."""
    _, _, membership, invite = invited
    token = _token(invite, user)
    if accepted_elsewhere:
        someone = _another_account("someone-else@futureagi.com")
        expected_status, expected_accepted_by = InviteStatus.ACCEPTED, someone.pk
    else:
        expected_status, expected_accepted_by = InviteStatus.EXPIRED, None
    OrganizationInvite.objects.filter(pk=invite.pk).update(
        status=expected_status, accepted_by_id=expected_accepted_by
    )
    client = sign_in(user)

    _assert_refused(client.get(_url(invite, token)))
    _assert_refused(client.post(_url(invite, token)))

    invite.refresh_from_db()
    membership.refresh_from_db()
    assert invite.status == expected_status
    assert invite.accepted_by_id == expected_accepted_by
    assert membership.is_active is False


def test_the_link_joins_once(user, invited):
    _, _, _, invite = invited
    link = _url(invite, _token(invite, user))
    client = sign_in(user)

    first = client.post(link)
    second = client.post(link)

    assert first.status_code == status.HTTP_200_OK, first.content
    _assert_refused(second)
    invite.refresh_from_db()
    assert invite.status == InviteStatus.ACCEPTED
    assert invite.accepted_by_id == user.id


def test_changing_the_email_makes_the_link_invalid(user, invited):
    _, _, membership, invite = invited
    token = _token(invite, user)
    new_email = f"moved-{user.email}"
    User.objects.filter(pk=user.pk).update(email=new_email)
    # The invite follows the address, so only the token differs below.
    OrganizationInvite.objects.filter(pk=invite.pk).update(target_email=new_email)
    user.refresh_from_db()
    invite.refresh_from_db()

    stale = sign_in(user).post(_url(invite, token))
    fresh = sign_in(user).get(_url(invite, _token(invite, user)))

    _assert_refused(stale)
    assert fresh.status_code == status.HTTP_200_OK, fresh.content
    _assert_still_pending(invite, membership)


def test_signing_in_again_keeps_the_link_valid(user, invited):
    """The token is not bound to the last sign-in or the password hash."""
    _, _, _, invite = invited
    token = _token(invite, user)
    User.objects.filter(pk=user.pk).update(last_login=timezone.now())
    user.set_password("another-password-123")
    user.save(update_fields=["password"])

    response = sign_in(user).post(_url(invite, token))

    assert response.status_code == status.HTTP_200_OK, response.content


def test_every_refusal_reads_alike(user, invited):
    _, _, _, invite = invited
    someone = _another_account("someone-else@futureagi.com")

    bad_token = sign_in(user).post(_url(invite, "1-abc"))
    wrong_account = sign_in(someone).post(_url(invite, _token(invite, user)))
    OrganizationInvite.objects.filter(pk=invite.pk).update(
        status=InviteStatus.CANCELLED
    )
    cancelled = sign_in(user).post(_url(invite, _token(invite, user)))

    for response in (bad_token, wrong_account, cancelled):
        _assert_refused(response)
    assert bad_token.json() == wrong_account.json() == cancelled.json()


def test_an_api_key_cannot_join(user, workspace, invited):
    _, _, membership, invite = invited
    key = OrgApiKey.no_workspace_objects.create(
        name="synthetic-user-key",
        organization=user.organization,
        workspace=workspace,
        type="user",
        user=user,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)

    response = client.post(_url(invite, _token(invite, user)))

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json().get("code") == "api_key_not_allowed"
    _assert_still_pending(invite, membership)


def test_a_support_session_cannot_join(user, invited):
    from accounts.services.sos_service import start_sos_session

    _, _, membership, invite = invited
    access = start_sos_session(user, source="test")["access"]
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")

    response = client.post(_url(invite, _token(invite, user)))

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json().get("code") == "support_session"
    _assert_still_pending(invite, membership)


def test_joins_are_limited_per_account(user, invited):
    _, _, membership, invite = invited
    client = sign_in(user)
    bad = _url(invite, "1-abc")

    answers = [client.post(bad).status_code for _ in range(11)]

    assert answers[:10] == [status.HTTP_400_BAD_REQUEST] * 10
    assert answers[10] == status.HTTP_429_TOO_MANY_REQUESTS
    # Reading the link has a limit of its own, and the right link still reads.
    read = client.get(_url(invite, _token(invite, user)))
    assert read.status_code == status.HTTP_200_OK, read.content
    _assert_still_pending(invite, membership)


def test_joins_are_limited_per_invite_and_account(user, invited):
    _, _, membership, invite = invited
    bad = _url(invite, "1-abc")
    client = sign_in(user)

    with patch.object(InviteJoinUserThrottle, "rate", "100/min"):
        answers = [client.post(bad).status_code for _ in range(21)]

    assert answers[:20] == [status.HTTP_400_BAD_REQUEST] * 20
    assert answers[20] == status.HTTP_429_TOO_MANY_REQUESTS
    _assert_still_pending(invite, membership)


def test_other_accounts_attempts_leave_the_invitee_able_to_join(user, invited):
    _, _, membership, invite = invited
    bad = _url(invite, "1-abc")
    guessers = [_another_account(f"guesser-{n}@futureagi.com") for n in range(3)]

    for account in guessers:
        guesser = sign_in(account)
        for _ in range(10):
            _assert_refused(guesser.post(bad))
    joined = sign_in(user).post(_url(invite, _token(invite, user)))

    assert joined.status_code == status.HTTP_200_OK, joined.content
    membership.refresh_from_db()
    assert membership.is_active is True


def test_reading_the_link_is_limited_per_account_apart_from_joins(user, invited):
    _, _, membership, invite = invited
    client = sign_in(user)
    bad = _url(invite, "1-abc")

    with patch.object(InviteJoinPreviewThrottle, "rate", "3/min"):
        answers = [client.get(bad).status_code for _ in range(4)]
        joined = client.post(_url(invite, _token(invite, user)))

    assert answers[:3] == [status.HTTP_400_BAD_REQUEST] * 3
    assert answers[3] == status.HTTP_429_TOO_MANY_REQUESTS
    # Reads count only toward the read limit: the right link still joins.
    assert joined.status_code == status.HTTP_200_OK, joined.content
    membership.refresh_from_db()
    assert membership.is_active is True


def test_a_join_with_a_body_gets_the_same_answer_as_any_refusal(user, invited):
    _, _, membership, invite = invited
    client = sign_in(user)

    with_body = client.post(
        _url(invite, _token(invite, user)),
        {"organization_id": str(invite.organization_id)},
        format="json",
    )
    bad_token = client.post(_url(invite, "1-abc"))

    _assert_refused(with_body)
    assert with_body.json() == bad_token.json()
    _assert_still_pending(invite, membership)


def test_a_member_with_no_workspace_seat_reads_and_joins_from_the_link(
    user, organization
):
    """A Member of their home organization with no workspace seat there is
    marked no_workspace_access on each request, and still reads the link and
    joins from it."""
    seatless = User.objects.create_user(
        email=f"seatless-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Seatless Member",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.no_workspace_objects.create(
        user=seatless,
        organization=organization,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    assert Workspace.no_workspace_objects.filter(organization=organization).exists()
    assert not WorkspaceMembership._base_manager.filter(user=seatless).exists()
    _, other_ws, membership, invite = _invite_into_another_org(seatless)
    client = sign_in(seatless, organization=organization)
    link = _url(invite, _token(invite, seatless))

    read = client.get(link)
    joined = client.post(link)

    assert read.status_code == status.HTTP_200_OK, read.content
    assert joined.status_code == status.HTTP_200_OK, joined.content
    membership.refresh_from_db()
    assert membership.is_active is True
    assert WorkspaceMembership.no_workspace_objects.get(
        user=seatless, workspace=other_ws
    ).is_active


@pytest.mark.parametrize(
    ("method", "args"),
    [("make_token", ()), ("check_token", ("1-abc",))],
)
def test_join_tokens_are_made_and_checked_only_for_an_offer(user, method, args):
    with pytest.raises(NotImplementedError):
        getattr(invite_join_token_generator, method)(user, *args)


def test_the_invite_email_links_an_offer_stored_in_another_case(user, invited):
    from accounts.utils import send_invite_email

    other, _, membership, invite = invited
    OrganizationInvite.objects.filter(pk=invite.pk).update(
        target_email=user.email.upper()
    )
    invite.refresh_from_db()
    assert invite.target_email != user.email
    inviter = _another_account("inviter@futureagi.com")

    with patch("accounts.utils.email_helper") as email_helper:
        message = send_invite_email(
            user.email, other, inviter, prepare_only=True, offer=invite
        )
        message.deliver()

    # The link is sent for the offers the link's view accepts, matched by
    # address as OrganizationInvite.pending_for matches them.
    context = email_helper.call_args.args[2]
    prefix = f"{settings.APP_BASE_URL}/invite/join/{invite.id}/"
    assert context["join_link"].startswith(prefix)
    response = sign_in(user).post(_url(invite, context["join_link"][len(prefix) :]))
    assert response.status_code == status.HTTP_200_OK, response.content
    membership.refresh_from_db()
    assert membership.is_active is True


def test_the_invite_email_to_an_existing_account_carries_the_join_link(user, invited):
    from accounts.utils import send_invite_email

    other, _, membership, invite = invited
    inviter = _another_account("inviter@futureagi.com")

    with patch("accounts.utils.email_helper") as email_helper:
        message = send_invite_email(
            user.email, other, inviter, prepare_only=True, offer=invite
        )
        message.deliver()

    # The join link goes only into the email, never to whoever invited.
    assert message.link is None
    _, template, context, recipients = email_helper.call_args.args
    assert template == "existing_user_invite.html"
    assert recipients == [user.email]
    prefix = f"{settings.APP_BASE_URL}/invite/join/{invite.id}/"
    assert context["join_link"].startswith(prefix)

    token = context["join_link"][len(prefix) :]
    response = sign_in(user).post(_url(invite, token))
    assert response.status_code == status.HTTP_200_OK, response.content
    membership.refresh_from_db()
    assert membership.is_active is True
