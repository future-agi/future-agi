"""``manage.py create_user``: the first account of an install, which
./bin/install runs and the Helm install notes tell the operator to run."""

from contextlib import nullcontext
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from accounts.models import User


@pytest.mark.parametrize(
    ("password", "reason"),
    # Sign-up trims the password before it checks it.
    [("password", "too common"), ("1234567 ", "too short")],
)
def test_create_user_refuses_a_password_the_validators_reject(db, password, reason):
    with pytest.raises(CommandError, match=reason):
        call_command(
            "create_user",
            "--email",
            "owner@example.com",
            "--name",
            "Owner",
            "--password",
            password,
        )

    assert not User.objects.filter(email="owner@example.com").exists()


@pytest.mark.parametrize("email", ["owner", "owner@example"])
def test_create_user_refuses_a_malformed_email(db, email):
    with pytest.raises(CommandError, match="Enter a valid email address"):
        call_command(
            "create_user",
            "--email",
            email,
            "--name",
            "Owner",
            "--password",
            "Owner-Passw0rd!",
        )

    assert not User.objects.filter(email__iexact=email).exists()


def test_create_user_says_an_existing_email_already_exists(db):
    User.objects.create_user(
        email="owner@example.com", password="Owner-Passw0rd!", name="Owner"
    )

    # Whatever the password: a re-run of ./bin/install -y counts output with
    # "already exists" as an account it already made.
    with pytest.raises(CommandError, match="already exists"):
        call_command(
            "create_user",
            "--email",
            "Owner@Example.com",
            "--name",
            "Owner",
            "--password",
            "password",
        )

    owner = User.objects.get(email__iexact="owner@example.com")
    assert owner.check_password("Owner-Passw0rd!")


@pytest.mark.unit
def test_create_user_defaults_to_non_staff_non_superuser(db):
    user = User(email="regular@example.com", name="Regular Owner")
    out = StringIO()
    with (
        patch(
            "accounts.management.commands.create_user.transaction.atomic",
            return_value=nullcontext(),
        ),
        patch("accounts.utils.create_owner_account", return_value=user) as create_mock,
        patch.object(user, "save") as save_mock,
    ):
        call_command(
            "create_user",
            "--email",
            "regular@example.com",
            "--name",
            "Regular Owner",
            "--password",
            "Owner-Passw0rd!",
            stdout=out,
        )

    create_mock.assert_called_once_with(
        "regular@example.com",
        "Regular Owner",
        "Owner-Passw0rd!",
        telemetry_source="cli",
    )
    assert user.is_staff is False
    assert user.is_superuser is False
    save_mock.assert_not_called()
    assert "regular@example.com" in out.getvalue()


@pytest.mark.unit
def test_create_user_staff_flag_sets_staff_only(db):
    user = User(email="staff@example.com", name="Staff Operator")
    with (
        patch(
            "accounts.management.commands.create_user.transaction.atomic",
            return_value=nullcontext(),
        ),
        patch("accounts.utils.create_owner_account", return_value=user),
        patch.object(user, "save") as save_mock,
    ):
        call_command(
            "create_user",
            "--email",
            "staff@example.com",
            "--name",
            "Staff Operator",
            "--password",
            "Owner-Passw0rd!",
            "--staff",
            stdout=StringIO(),
        )

    assert user.is_staff is True
    assert user.is_superuser is False
    save_mock.assert_called_once_with(update_fields=["is_staff"])


@pytest.mark.unit
def test_create_user_staff_and_superuser_flags(db):
    user = User(email="super@example.com", name="Super Operator")
    out = StringIO()
    with (
        patch(
            "accounts.management.commands.create_user.transaction.atomic",
            return_value=nullcontext(),
        ),
        patch("accounts.utils.create_owner_account", return_value=user),
        patch.object(user, "save") as save_mock,
    ):
        call_command(
            "create_user",
            "--email",
            "super@example.com",
            "--name",
            "Super Operator",
            "--password",
            "Owner-Passw0rd!",
            "--staff",
            "--superuser",
            stdout=out,
        )

    assert user.is_staff is True
    assert user.is_superuser is True
    save_mock.assert_called_once_with(update_fields=["is_staff", "is_superuser"])
    assert "super@example.com" in out.getvalue()


@pytest.mark.unit
def test_create_user_superuser_flag_implies_staff(db):
    user = User(email="root@example.com", name="Root Operator")
    with (
        patch(
            "accounts.management.commands.create_user.transaction.atomic",
            return_value=nullcontext(),
        ),
        patch("accounts.utils.create_owner_account", return_value=user),
        patch.object(user, "save") as save_mock,
    ):
        call_command(
            "create_user",
            "--email",
            "root@example.com",
            "--name",
            "Root Operator",
            "--password",
            "Owner-Passw0rd!",
            "--superuser",
            stdout=StringIO(),
        )

    assert user.is_staff is True
    assert user.is_superuser is True
    save_mock.assert_called_once_with(update_fields=["is_staff", "is_superuser"])
