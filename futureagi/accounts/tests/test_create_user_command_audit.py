"""``manage.py create_user --staff/--superuser`` writes an audit row that
names who ran it on the machine (OS user, sudo user, host)."""

from __future__ import annotations

from io import StringIO

import pytest
from django.core.management import call_command

from accounts.models.audit_log import AuditAction, AuditLog


def _create(email, *flags):
    call_command(
        "create_user",
        "--email",
        email,
        "--name",
        "Privileged Operator",
        "--password",
        "Owner-Passw0rd!",
        *flags,
        stdout=StringIO(),
    )


@pytest.mark.django_db
def test_superuser_grant_records_os_invoker(monkeypatch):
    # getpass.getuser() reads LOGNAME before USER.
    monkeypatch.setenv("LOGNAME", "ops-runner")
    monkeypatch.setenv("USER", "ops-runner")
    monkeypatch.setenv("SUDO_USER", "alice-admin")

    _create("privileged-cli@acme.example", "--superuser")

    row = AuditLog.objects.filter(action=AuditAction.USER_PRIVILEGED_CREATED).latest(
        "created_at"
    )
    assert row.changes["is_staff"] is True
    assert row.changes["is_superuser"] is True
    assert row.metadata["source"] == "create_user_cli"
    assert row.metadata["email"] == "privileged-cli@acme.example"
    assert row.metadata["os_user"] == "ops-runner"
    assert row.metadata["sudo_user"] == "alice-admin"
    assert row.metadata["host"]


@pytest.mark.django_db
def test_staff_grant_records_os_invoker_without_sudo(monkeypatch):
    monkeypatch.setenv("LOGNAME", "ops-runner")
    monkeypatch.delenv("SUDO_USER", raising=False)

    _create("staff-cli@acme.example", "--staff")

    row = AuditLog.objects.filter(action=AuditAction.USER_PRIVILEGED_CREATED).latest(
        "created_at"
    )
    assert row.changes == {"is_staff": True, "is_superuser": False}
    assert row.metadata["os_user"] == "ops-runner"
    assert row.metadata["sudo_user"] == ""
    assert row.metadata["host"]


@pytest.mark.django_db
def test_os_user_falls_back_when_getuser_fails(monkeypatch):
    def _no_passwd_entry():
        raise OSError("No username set in the environment")

    monkeypatch.setattr(
        "accounts.management.commands.create_user.getpass.getuser", _no_passwd_entry
    )

    _create("nopasswd-cli@acme.example", "--superuser")

    row = AuditLog.objects.filter(action=AuditAction.USER_PRIVILEGED_CREATED).latest(
        "created_at"
    )
    assert row.metadata["os_user"].startswith("uid:")


@pytest.mark.django_db
def test_plain_user_writes_no_privileged_audit_row():
    _create("plain-cli@acme.example")

    assert not AuditLog.objects.filter(
        action=AuditAction.USER_PRIVILEGED_CREATED
    ).exists()
