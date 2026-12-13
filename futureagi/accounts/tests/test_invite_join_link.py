"""Joining an organization from the link in its invite email.

An invite to an address that already has an account is accepted only by
following the link in the invite email while signed in to that account. The
link carries a token bound to the invite and to the account's id and email,
so following it shows the person controls the address the invite went to.
Reading the link changes nothing; joining is a separate POST. Every link the
server will not honour gets the same answer.
"""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.invite_tokens import invite_join_token_generator
from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.views.invite_join import INVITE_JOIN_LINK_REFUSED
from tfc.constants.levels import INVITE_VALIDITY_DAYS, Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import sign_in

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _clear_throttles():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def invited(user):
    """A pending invite for ``user``'s own address into another organization."""
    other = Organization.objects.create(name="Inviting Org")
    other_ws = Workspace.objects.create(
        name="Inviting Default",
        organization=other,
        is_default=True,
        is_active=True,
        created_by=user,
    )
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=other,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=False,
    )
    invite = OrganizationInvite.objects.create(
        organization=other,
        target_email=user.email,
        status=InviteStatus.PENDING,
        level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": str(other_ws.id), "level": Level.WORKSPACE_MEMBER}
        ],
    )
    return other, other_ws, membership, invite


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
    # Reading the link is not limited, and the right link still reads.
    read = client.get(_url(invite, _token(invite, user)))
    assert read.status_code == status.HTTP_200_OK, read.content
    _assert_still_pending(invite, membership)


def test_joins_are_limited_per_invite(user, invited):
    _, _, membership, invite = invited
    bad = _url(invite, "1-abc")
    first, second, third = (
        _another_account(f"guesser-{n}@futureagi.com") for n in range(3)
    )

    for account in (first, second):
        client = sign_in(account)
        for _ in range(10):
            _assert_refused(client.post(bad))
    limited = sign_in(third).post(bad)

    assert limited.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    _assert_still_pending(invite, membership)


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
