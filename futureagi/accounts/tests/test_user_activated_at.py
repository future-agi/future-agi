"""``User.activated_at`` records the first activation and is never cleared.

Invite and activation links use it to tell a deactivated account (inactive,
stamped) from an invitee or signup awaiting its first activation (inactive,
not stamped).
"""

import pytest

from accounts.models import User

PASSWORD = "testpassword123"


def _create(email, **fields):
    return User.objects.create_user(
        email=email, password=PASSWORD, name="Stamp Member", **fields
    )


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
