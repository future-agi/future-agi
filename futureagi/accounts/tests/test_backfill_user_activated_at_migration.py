"""Migration 0035 stamps ``activated_at`` on accounts that have been active.

Without the stamp, an account turned off before ``activated_at`` existed looks
like an invitee awaiting a first activation. Drive the migration's own function
against rows in each state it has to tell apart, each relying on one rule only.
"""

import importlib
from datetime import timedelta

import pytest
from django.apps import apps
from django.utils import timezone

from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.user import User
from tfc.constants.levels import Level

pytestmark = pytest.mark.django_db

_migration = importlib.import_module(
    "accounts.migrations.0035_backfill_user_activated_at"
)

PASSWORD = "testpassword123"


def _run():
    _migration.stamp_previously_active_accounts(apps, None)


def _account(email, **fields):
    account = User.objects.create_user(
        email=email, password=PASSWORD, name="Backfill Member", **fields
    )
    # As before 0034: no account carries a stamp yet.
    User.objects.filter(pk=account.pk).update(activated_at=None)
    return account


def _inactive(email, inviter):
    return _account(email, is_active=False, invited_by=inviter)


def _stamp(account):
    return User.objects.values_list("activated_at", flat=True).get(pk=account.pk)


def _invite(organization, inviter, email, status):
    return OrganizationInvite.objects.create(
        organization=organization,
        target_email=email,
        level=Level.MEMBER,
        invited_by=inviter,
        status=status,
    )


@pytest.fixture
def org():
    return Organization.objects.create(name="Backfill Org")


@pytest.fixture
def inviter():
    return _account("backfill-inviter@futureagi.com")


def test_accounts_that_have_been_active_are_stamped(org, inviter):
    active = _account("backfill-active@futureagi.com", invited_by=inviter)
    signed_in = _inactive("backfill-signed-in@futureagi.com", inviter)
    AuthToken.objects.create(user=signed_in, auth_type=AuthTokenType.REFRESH)
    accepted = _inactive("backfill-accepted@futureagi.com", inviter)
    _invite(org, inviter, "Backfill-Accepted@FutureAGI.com", InviteStatus.ACCEPTED)
    no_inviter = _account("backfill-no-inviter@futureagi.com", is_active=False)

    _run()

    for account in (active, signed_in, accepted, no_inviter):
        account.refresh_from_db()
        assert account.activated_at is not None, account.email
        assert account.activated_at == account.created_at, account.email
    for account in (signed_in, accepted, no_inviter):
        assert account.is_deactivated is True, account.email


def test_invitees_who_never_activated_stay_unstamped(org, inviter):
    waiting = _inactive("backfill-waiting@futureagi.com", inviter)
    _invite(org, inviter, waiting.email, InviteStatus.PENDING)
    cancelled = _inactive("backfill-cancelled@futureagi.com", inviter)
    _invite(org, inviter, cancelled.email, InviteStatus.CANCELLED)
    access_only = _inactive("backfill-access-only@futureagi.com", inviter)
    AuthToken.objects.create(user=access_only, auth_type=AuthTokenType.ACCESS)

    _run()

    for account in (waiting, cancelled, access_only):
        assert _stamp(account) is None, account.email


def test_a_second_run_changes_nothing(org, inviter):
    # Matches the no-inviter rule, so only the stamp itself keeps it unchanged.
    earlier = timezone.now() - timedelta(days=400)
    stamped = _account("backfill-stamped@futureagi.com", is_active=False)
    User.objects.filter(pk=stamped.pk).update(activated_at=earlier)
    signed_in = _inactive("backfill-rerun-signed-in@futureagi.com", inviter)
    AuthToken.objects.create(user=signed_in, auth_type=AuthTokenType.REFRESH)
    waiting = _inactive("backfill-rerun-waiting@futureagi.com", inviter)
    _invite(org, inviter, waiting.email, InviteStatus.PENDING)
    accounts = (stamped, signed_in, waiting)

    _run()
    after_first = {account.pk: _stamp(account) for account in accounts}
    _run()

    assert {account.pk: _stamp(account) for account in accounts} == after_first
    assert after_first[stamped.pk] == earlier
    assert after_first[signed_in.pk] is not None
    assert after_first[waiting.pk] is None


def test_every_match_is_stamped_across_batches(monkeypatch, inviter):
    monkeypatch.setattr(_migration, "BATCH", 2)
    accounts = [
        _account(f"backfill-batch-{n}@futureagi.com", is_active=False)
        for n in range(5)
    ]

    _run()

    assert all(_stamp(account) is not None for account in accounts)
    assert _stamp(inviter) is not None
