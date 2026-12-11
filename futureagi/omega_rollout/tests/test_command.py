"""The operator CLI: every change names an active staff operator and a reason, and is audited."""

from __future__ import annotations

import json
from io import StringIO

import pytest
from django.core.management import CommandError, call_command

from omega_rollout import products as p
from omega_rollout import service
from omega_rollout.models import RolloutAuditEvent

pytestmark = pytest.mark.django_db


def run(*args):
    out = StringIO()
    call_command("omega_rollout", *args, stdout=out)
    return json.loads(out.getvalue())


def test_a_change_needs_a_staff_actor(tenants):
    for actor in (None, tenants.a.email, "nobody@example.invalid"):
        args = ["stage", p.CONSOLE, "S1", "--reason", "r"] + (
            ["--actor", actor] if actor else []
        )
        with pytest.raises(CommandError):
            run(*args)
    assert RolloutAuditEvent.objects.count() == 0


def test_allow_all_and_kill_restore_through_the_cli(tenants):
    op = tenants.operator.email
    org = str(tenants.a.organization.pk)
    run(
        "allow",
        "all",
        "--org",
        org,
        "--cohort",
        "staff",
        "--actor",
        op,
        "--reason",
        "staff org",
    )
    claims = service.claim_set(org, tenants.a.workspace.pk)
    assert claims.products == dict.fromkeys(p.HOSTED_PRODUCTS, "active")
    status = run("kill", p.SANDBOXES, "--actor", op, "--reason", "drill")
    assert status["products"][p.SANDBOXES]["paused"] is True
    assert (
        service.claim_set(org, tenants.a.workspace.pk).products[p.SANDBOXES] == "paused"
    )
    run("restore", p.SANDBOXES, "--actor", op, "--reason", "done")
    assert RolloutAuditEvent.objects.filter(actor=tenants.operator.user).count() == 7
    with pytest.raises(CommandError, match="not_paused"):
        run("restore", p.SANDBOXES, "--actor", op, "--reason", "again")


def test_production_startup_guard_allows_create_user_and_omega_rollout_without_shell(
    monkeypatch,
):
    """OME-1776: under ENV_TYPE=production + NO_STARTUP_DB_MUTATIONS=true,
    create_user --superuser/--staff and omega_rollout are startup-safe (no SQL
    or manage.py shell needed), while manage.py shell stays refused."""
    from accounts.models import User
    from model_hub.apps import (
        explicit_management_mutation_authorized,
        guarded_management_command,
    )

    monkeypatch.setenv("ENV_TYPE", "production")
    monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", "true")

    assert (
        guarded_management_command(["manage.py", "create_user", "--superuser"]) is None
    )
    assert guarded_management_command(["manage.py", "omega_rollout", "status"]) is None
    assert guarded_management_command(["manage.py", "shell"]) == "shell"
    assert explicit_management_mutation_authorized(["manage.py", "shell"]) is False

    # End-to-end no-SQL bootstrap: create superuser approver + staff operator,
    # grant operate_rollout via omega_rollout, and admit the operator's org.
    call_command(
        "create_user",
        "--email",
        "approver-prod@example.com",
        "--name",
        "Prod Approver",
        "--password",
        "StrongPass123!@#",
        "--superuser",
        stdout=StringIO(),
    )
    call_command(
        "create_user",
        "--email",
        "operator-prod@example.com",
        "--name",
        "Prod Operator",
        "--password",
        "StrongPass123!@#",
        "--staff",
        stdout=StringIO(),
    )
    approver = User.objects.get(email="approver-prod@example.com")
    operator = User.objects.get(email="operator-prod@example.com")
    assert approver.is_superuser and approver.is_staff
    assert operator.is_staff and not operator.is_superuser

    grant_out = StringIO()
    call_command(
        "omega_rollout",
        "grant-operator",
        "--email",
        operator.email,
        "--by",
        approver.email,
        "--reason",
        "self-host bootstrap",
        stdout=grant_out,
    )
    assert "operator now = yes" in grant_out.getvalue()

    org_id = str(operator.organization_id)
    status = run(
        "allow",
        "all",
        "--org",
        org_id,
        "--cohort",
        "staff",
        "--actor",
        operator.email,
        "--reason",
        "admit org without sql",
    )
    assert status["products"][p.CONSOLE]["allow"] >= 1
