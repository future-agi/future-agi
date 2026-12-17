"""``User.activated_at`` records the first activation and is never cleared.

Invite and activation links use ``ever_activated`` to tell a deactivated
account from an invitee or signup awaiting its first activation: the stamp
or its history. An accepted invite counts for the account recorded as having
accepted it; one without that record counts by address, and only for an
account created before the stamp existed.
``deactivation_source`` records which organization turned an account off.
"""

from datetime import timedelta

import pytest
from django.contrib.admin.sites import AdminSite
from django.test import RequestFactory
from django.utils import timezone

from accounts.admin import CustomUserAdmin
from accounts.models import User
from accounts.models.auth_token import AuthToken, AuthTokenOrigin, AuthTokenType
from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.models.user import ACTIVATED_AT_INTRODUCED, DEACTIVATION_SOURCE_STAFF
from tfc.constants.levels import Level

PASSWORD = "testpassword123"


def _create(email, **fields):
    return User.objects.create_user(
        email=email, password=PASSWORD, name="Stamp Member", **fields
    )


def _matches_filter(account):
    return User.objects.filter(User.ever_activated_q(), pk=account.pk).exists()


@pytest.mark.django_db
class TestActivatedAt:
    def test_an_account_created_active_is_stamped(self):
        account = _create("stamp-active@futureagi.com")

        account.refresh_from_db()
        assert account.activated_at is not None
        assert account.is_deactivated is False

    def test_an_invitee_is_not_stamped_until_activated(self):
        account = _create("stamp-invitee@futureagi.com", is_active=False)

        account.refresh_from_db()
        assert account.activated_at is None
        assert account.is_deactivated is False

    def test_a_partial_save_of_is_active_writes_the_stamp(self):
        account = _create("stamp-partial@futureagi.com", is_active=False)

        account.is_active = True
        account.save(update_fields=["is_active"])

        account.refresh_from_db()
        assert account.activated_at is not None

    def test_a_single_use_iterable_of_update_fields_still_writes_both(self):
        account = _create("stamp-iterable@futureagi.com", is_active=False)

        account.is_active = True
        account.save(update_fields=(name for name in ["is_active"]))

        account.refresh_from_db()
        assert account.is_active is True
        assert account.activated_at is not None

    def test_a_partial_save_without_is_active_does_not_stamp(self):
        account = _create("stamp-other-field@futureagi.com", is_active=False)

        # Active in memory only: the save below does not write ``is_active``.
        account.is_active = True
        account.name = "Renamed Member"
        account.save(update_fields=["name"])

        assert account.activated_at is None
        account.refresh_from_db()
        assert account.name == "Renamed Member"
        assert account.is_active is False
        assert account.activated_at is None

    def test_deactivation_keeps_the_stamp(self):
        through_save = _create("stamp-off-save@futureagi.com")
        through_row = _create("stamp-off-row@futureagi.com")
        stamps = {
            through_save.pk: through_save.activated_at,
            through_row.pk: through_row.activated_at,
        }

        through_save.is_active = False
        through_save.save(update_fields=["is_active"])
        User.objects.filter(pk=through_row.pk).update(is_active=False)

        for account in (through_save, through_row):
            account.refresh_from_db()
            assert account.activated_at == stamps[account.pk]
            assert account.is_deactivated is True

    def test_activating_again_keeps_the_first_stamp(self):
        account = _create("stamp-again@futureagi.com")
        first = account.activated_at
        account.is_active = False
        account.save(update_fields=["is_active"])

        account.is_active = True
        account.save()

        account.refresh_from_db()
        assert account.activated_at == first


@pytest.fixture
def stamp_org(db):
    return Organization.objects.create(name="Stamp Org")


@pytest.fixture
def inviter(stamp_org):
    return _create("stamp-inviter@futureagi.com", organization=stamp_org)


def _created_before_the_stamp(account):
    """Move the account's creation to before ``activated_at`` existed."""
    User.objects.filter(pk=account.pk).update(
        created_at=ACTIVATED_AT_INTRODUCED - timedelta(days=30)
    )
    account.refresh_from_db()
    return account


def _unstamped(email, inviter, organization):
    """An inactive invited account without a stamp, created before the stamp
    existed: as an account last active then looks, or an invitee who never
    accepted."""
    account = _create(
        email, is_active=False, invited_by=inviter, organization=organization
    )
    _created_before_the_stamp(account)
    assert account.activated_at is None
    return account


@pytest.mark.django_db
class TestEverActivatedWithoutAStamp:
    """An account with no stamp counts as once active when its history shows
    it; since the stamp, an accepted invite for its address no longer counts.
    The property and the filter agree."""

    @pytest.mark.parametrize(
        "history", ["refresh_token", "saml_token", "last_login", "accepted_invite"]
    )
    def test_history_marks_an_unstamped_account_as_once_active(
        self, history, inviter, stamp_org
    ):
        account = _unstamped("stamp-history@futureagi.com", inviter, stamp_org)
        assert account.ever_activated is False
        if history == "refresh_token":
            # Revoked long ago still counts: it shows the account signed in.
            AuthToken.objects.create(
                user=account,
                auth_type=AuthTokenType.REFRESH.value,
                is_active=False,
                last_used_at=timezone.now(),
            )
        elif history == "saml_token":
            # SAML SSO issues an access token without a refresh token.
            AuthToken.objects.create(
                user=account,
                auth_type=AuthTokenType.ACCESS.value,
                auth_origin=AuthTokenOrigin.SAML.value,
                is_active=False,
                last_used_at=timezone.now(),
            )
        elif history == "last_login":
            User.objects.filter(pk=account.pk).update(last_login=timezone.now())
        else:
            # Any organization, any letter case of the address.
            OrganizationInvite.objects.create(
                organization=Organization.objects.create(name="Stamp Other Org"),
                target_email=account.email.upper(),
                level=Level.MEMBER,
                invited_by=inviter,
                status=InviteStatus.ACCEPTED,
            )

        account.refresh_from_db()
        assert account.activated_at is None
        assert account.ever_activated is True
        assert account.is_deactivated is True
        assert _matches_filter(account)

    def test_signup_with_an_organization_and_no_inviter_was_once_active(
        self, stamp_org
    ):
        account = _create(
            "stamp-signup@futureagi.com", is_active=False, organization=stamp_org
        )
        _created_before_the_stamp(account)

        assert account.activated_at is None
        assert account.ever_activated is True
        assert account.is_deactivated is True
        assert _matches_filter(account)

    def test_signup_still_waiting_for_its_activation_was_never_active(self):
        # Activation creates the organization, so a waiting signup has none.
        account = _create("stamp-waiting-signup@futureagi.com", is_active=False)
        _created_before_the_stamp(account)

        assert account.ever_activated is False
        assert account.is_deactivated is False
        assert not _matches_filter(account)

    def test_other_history_does_not_count(self, inviter, stamp_org):
        account = _unstamped("stamp-invitee-only@futureagi.com", inviter, stamp_org)
        # An invite still pending or cancelled, and an access token, show no
        # finished activation.
        for status in (InviteStatus.PENDING, InviteStatus.CANCELLED):
            OrganizationInvite.objects.create(
                organization=Organization.objects.create(name=f"Stamp {status}"),
                target_email=account.email,
                level=Level.MEMBER,
                invited_by=inviter,
                status=status,
            )
        AuthToken.objects.create(
            user=account,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=True,
            last_used_at=timezone.now(),
        )

        assert account.ever_activated is False
        assert account.is_deactivated is False
        assert not _matches_filter(account)

    def test_the_filter_reads_another_accounts_history_as_its_own_only(
        self, inviter, stamp_org
    ):
        with_history = _unstamped("stamp-with@futureagi.com", inviter, stamp_org)
        without = _unstamped("stamp-without@futureagi.com", inviter, stamp_org)
        AuthToken.objects.create(
            user=with_history,
            auth_type=AuthTokenType.REFRESH.value,
            is_active=True,
            last_used_at=timezone.now(),
        )

        assert _matches_filter(with_history)
        assert not _matches_filter(without)
        assert without.ever_activated is False

    @pytest.mark.parametrize(
        "history, counts",
        [
            ("refresh_token", True),
            ("saml_token", True),
            ("last_login", True),
            ("own_organization", True),
            ("accepted_invite", False),
        ],
    )
    def test_only_an_accepted_invite_stops_counting_since_the_stamp(
        self, history, counts, inviter, stamp_org
    ):
        # A refresh token, a SAML sign-in token, a recorded last_login, and
        # the account's own organization belong to this row. An accepted invite
        # is matched by address and may be left from a deleted account with
        # that address, so it counts only before the stamp.
        account = _create(
            "stamp-since@futureagi.com",
            is_active=False,
            invited_by=None if history == "own_organization" else inviter,
            organization=stamp_org,
        )
        # The first instant that counts as since the stamp.
        User.objects.filter(pk=account.pk).update(created_at=ACTIVATED_AT_INTRODUCED)
        if history == "refresh_token":
            AuthToken.objects.create(
                user=account,
                auth_type=AuthTokenType.REFRESH.value,
                is_active=False,
                last_used_at=timezone.now(),
            )
        elif history == "saml_token":
            AuthToken.objects.create(
                user=account,
                auth_type=AuthTokenType.ACCESS.value,
                auth_origin=AuthTokenOrigin.SAML.value,
                is_active=False,
                last_used_at=timezone.now(),
            )
        elif history == "last_login":
            User.objects.filter(pk=account.pk).update(last_login=timezone.now())
        elif history == "accepted_invite":
            OrganizationInvite.objects.create(
                organization=stamp_org,
                target_email=account.email,
                level=Level.MEMBER,
                invited_by=inviter,
                status=InviteStatus.ACCEPTED,
            )

        account.refresh_from_db()
        assert account.activated_at is None
        assert account.ever_activated is counts
        assert account.is_deactivated is counts
        assert _matches_filter(account) is counts


def _accepted_invite(target_email, inviter, organization, accepted_by):
    return OrganizationInvite.objects.create(
        organization=organization,
        target_email=target_email,
        level=Level.MEMBER,
        invited_by=inviter,
        status=InviteStatus.ACCEPTED,
        accepted_by=accepted_by,
    )


@pytest.mark.django_db
class TestEverActivatedByWhoAcceptedTheInvite:
    """An accepted invite that records who accepted it counts for that account
    only, whatever the address or the account's age. The property and the
    filter agree."""

    def test_an_invite_another_account_accepted_does_not_count(
        self, inviter, stamp_org
    ):
        # The first account accepted an invite at this address and has since
        # moved to another one. A new account with the address was never
        # active; it was created before the stamp, where an invite recorded
        # only by address would still count.
        first = _create("stamp-reused@futureagi.com")
        _accepted_invite(first.email.upper(), inviter, stamp_org, accepted_by=first)
        User.objects.filter(pk=first.pk).update(email="stamp-moved@futureagi.com")
        reused = _unstamped("stamp-reused@futureagi.com", inviter, stamp_org)

        assert reused.ever_activated is False
        assert reused.is_deactivated is False
        assert not _matches_filter(reused)

    @pytest.mark.parametrize("since_the_stamp", [False, True])
    def test_an_invite_the_account_accepted_counts(
        self, since_the_stamp, inviter, stamp_org
    ):
        # No stamp and no sign-in. The invite went to an address the account
        # has since left, so only ``accepted_by`` ties it to the account.
        account = _create(
            "stamp-accepter@futureagi.com",
            is_active=False,
            invited_by=inviter,
            organization=stamp_org,
        )
        if since_the_stamp:
            User.objects.filter(pk=account.pk).update(
                created_at=ACTIVATED_AT_INTRODUCED
            )
        else:
            _created_before_the_stamp(account)
        account.refresh_from_db()
        assert account.ever_activated is False
        _accepted_invite(
            "stamp-accepter-old@futureagi.com",
            inviter,
            stamp_org,
            accepted_by=account,
        )

        account.refresh_from_db()
        assert account.activated_at is None
        assert account.ever_activated is True
        assert account.is_deactivated is True
        assert _matches_filter(account)

    def test_an_invite_without_the_record_still_counts_before_the_stamp(
        self, inviter, stamp_org
    ):
        # Accepted before ``accepted_by`` existed: the address is all there is.
        account = _unstamped("stamp-unrecorded@futureagi.com", inviter, stamp_org)
        other = _create("stamp-unrecorded-other@futureagi.com")
        _accepted_invite(account.email, inviter, stamp_org, accepted_by=other)
        assert account.ever_activated is False
        assert not _matches_filter(account)

        _accepted_invite(account.email, inviter, stamp_org, accepted_by=None)

        assert account.ever_activated is True
        assert account.is_deactivated is True
        assert _matches_filter(account)


@pytest.mark.django_db
class TestDeactivationSource:
    def test_deactivate_account_records_the_source(self, stamp_org):
        account = _create("source-record@futureagi.com")

        assert account.deactivate_account(stamp_org.id) is True

        account.refresh_from_db()
        assert account.is_active is False
        assert account.deactivation_source == str(stamp_org.id)
        assert account.is_deactivated is True

    @pytest.mark.parametrize("existing", [None, DEACTIVATION_SOURCE_STAFF])
    def test_an_account_already_off_keeps_its_source(self, existing, stamp_org):
        account = _create("source-keep@futureagi.com")
        User.objects.filter(pk=account.pk).update(
            is_active=False, deactivation_source=existing
        )

        assert account.deactivate_account(stamp_org.id) is False

        account.refresh_from_db()
        assert account.is_active is False
        assert account.deactivation_source == existing

    def test_activating_again_clears_the_source(self, stamp_org):
        through_save = _create("source-clear-save@futureagi.com")
        through_partial = _create("source-clear-partial@futureagi.com")
        for account in (through_save, through_partial):
            account.deactivate_account(stamp_org.id)

        through_save.is_active = True
        through_save.save()
        through_partial.is_active = True
        through_partial.save(update_fields=["is_active"])

        for account in (through_save, through_partial):
            account.refresh_from_db()
            assert account.is_active is True
            assert account.deactivation_source is None

    def test_a_partial_save_without_is_active_keeps_the_source(self, stamp_org):
        account = _create("source-other-field@futureagi.com")
        account.deactivate_account(stamp_org.id)

        # Active in memory only: the save below does not write ``is_active``.
        account.is_active = True
        account.name = "Renamed Member"
        account.save(update_fields=["name"])

        account.refresh_from_db()
        assert account.name == "Renamed Member"
        assert account.is_active is False
        assert account.deactivation_source == str(stamp_org.id)


def _save_in_admin(account, **changes):
    """Save the account from the Django admin's user change page, with these
    fields changed on a copy loaded from the row, as the change form does."""
    loaded = User.objects.get(pk=account.pk)
    for name, value in changes.items():
        setattr(loaded, name, value)
    CustomUserAdmin(User, AdminSite()).save_model(
        RequestFactory().post(f"/admin/accounts/user/{account.pk}/change/"),
        loaded,
        None,
        True,
    )
    account.refresh_from_db()


@pytest.mark.django_db
class TestTurnedOffInTheAdmin:
    """Staff unticking "active" in the Django admin records staff as the ones
    who turned the account off."""

    def test_unticking_active_records_staff(self):
        account = _create("admin-off@futureagi.com")

        _save_in_admin(account, is_active=False)

        assert account.is_active is False
        assert account.deactivation_source == DEACTIVATION_SOURCE_STAFF
        assert account.is_deactivated is True

    def test_an_account_already_off_keeps_its_source(self, stamp_org):
        account = _create("admin-already-off@futureagi.com")
        account.deactivate_account(stamp_org.id)

        _save_in_admin(account, name="Renamed Member")

        assert account.name == "Renamed Member"
        assert account.is_active is False
        assert account.deactivation_source == str(stamp_org.id)

    def test_editing_an_invitee_records_nothing(self, inviter, stamp_org):
        account = _create(
            "admin-invitee@futureagi.com",
            is_active=False,
            invited_by=inviter,
            organization=stamp_org,
        )

        _save_in_admin(account, name="Renamed Invitee")

        assert account.name == "Renamed Invitee"
        assert account.is_active is False
        assert account.activated_at is None
        assert account.deactivation_source is None
        assert account.is_deactivated is False

    def test_ticking_active_again_clears_the_source(self):
        account = _create("admin-on-again@futureagi.com")
        _save_in_admin(account, is_active=False)

        _save_in_admin(account, is_active=True)

        assert account.is_active is True
        assert account.deactivation_source is None
