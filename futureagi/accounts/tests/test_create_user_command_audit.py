"""Regression tests for create_user CLI OS-invoker audit metadata (OME-2122)."""

from __future__ import annotations

from io import StringIO

import pytest
from django.core.management import call_command

from accounts.models.audit_log import AuditAction, AuditLog


@pytest.mark.django_db
def test_create_user_staff_and_superuser_record_os_invoker_audit(monkeypatch):
    monkeypatch.setenv("USER", "ops-runner")
    monkeypatch.setenv("SUDO_USER", "alice-admin")

    out = StringIO()
    call_command(
        "create_user",
        "--email",
        "privileged-cli@acme.example",
        "--name",
        "Privileged Operator",
        "--password",
        "Str0ng!Pass#2026",
        "--superuser",
        stdout=out,
    )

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
