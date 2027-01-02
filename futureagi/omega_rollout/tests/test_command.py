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
    """Under ENV_TYPE=production + NO_STARTUP_DB_MUTATIONS=true,
    create_user --superuser/--staff and omega_rollout are startup-safe (no SQL
    or manage.py shell needed), while manage.py shell stays refused."""
    from accounts.admin import has_sos_access
    from accounts.models import User
    from accounts.models.audit_log import AuditAction, AuditLog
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

    # End-to-end no-SQL bootstrap: create superuser approver + non-staff rollout operator,
    # grant operate_rollout via omega_rollout (without staff/SOS escalation), and admit org.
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
        stdout=StringIO(),
    )
    approver = User.objects.get(email="approver-prod@example.com")
    operator = User.objects.get(email="operator-prod@example.com")
    assert approver.is_superuser and approver.is_staff
    assert not operator.is_staff and not operator.is_superuser
    assert not has_sos_access(operator)
    assert AuditLog.objects.filter(
        action=AuditAction.USER_PRIVILEGED_CREATED,
        target_id=approver.pk,
    ).exists()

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
    operator.refresh_from_db()
    assert not operator.is_staff
    assert not has_sos_access(operator)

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


def test_documented_selfhost_admission_sequence_resolves_owner_org_at_s0(monkeypatch):
    """Run the exact documented bootstrap + resolve-org + allow sequence under production guards.

    With Console at stage S0 and three same-domain accounts (identical org display names),
    resolve-org --email picks the owner's organization by membership and admits the owner's
    org without admitting the operator's own org or opening manage.py shell.
    """
    from accounts.models import User
    from accounts.models.workspace import Workspace
    from model_hub.apps import (
        explicit_management_mutation_authorized,
        guarded_management_command,
    )
    from omega_rollout.models import ProductRollout

    monkeypatch.setenv("ENV_TYPE", "production")
    monkeypatch.setenv("NO_STARTUP_DB_MUTATIONS", "true")

    assert guarded_management_command(["manage.py", "shell"]) == "shell"
    assert explicit_management_mutation_authorized(["manage.py", "shell"]) is False
    assert (
        guarded_management_command(
            ["manage.py", "omega_rollout", "resolve-org", "--email", "owner@acme.test"]
        )
        is None
    )

    ProductRollout.objects.update_or_create(
        product=p.CONSOLE,
        defaults={"stage": "S0", "percentage": 0, "paused": False},
    )

    call_command(
        "create_user",
        "--email",
        "owner@acme.test",
        "--name",
        "Org Owner",
        "--password",
        "OwnerPass123!@#",
        stdout=StringIO(),
    )
    call_command(
        "create_user",
        "--email",
        "approver@acme.test",
        "--name",
        "Approver",
        "--password",
        "ApproverPass123!@#",
        "--superuser",
        stdout=StringIO(),
    )
    call_command(
        "create_user",
        "--email",
        "operator@acme.test",
        "--name",
        "Operator",
        "--password",
        "OperatorPass123!@#",
        stdout=StringIO(),
    )

    owner = User.objects.get(email="owner@acme.test")
    operator = User.objects.get(email="operator@acme.test")
    assert owner.organization_id != operator.organization_id

    grant_out = StringIO()
    call_command(
        "omega_rollout",
        "grant-operator",
        "--email",
        operator.email,
        "--by",
        "approver@acme.test",
        "--reason",
        "initial rollout operator",
        stdout=grant_out,
    )
    assert "operator now = yes" in grant_out.getvalue()

    resolved = run("resolve-org", "--email", owner.email)
    assert resolved["email"] == owner.email
    assert resolved["organization_id"] == str(owner.organization_id)
    assert resolved["organization_id"] != str(operator.organization_id)

    run(
        "allow",
        p.CONSOLE,
        "--org",
        resolved["organization_id"],
        "--cohort",
        p.COHORT_STAFF,
        "--actor",
        operator.email,
        "--reason",
        "self-host admission",
    )

    owner_ws = Workspace.no_workspace_objects.filter(
        organization=owner.organization
    ).first()
    operator_ws = Workspace.no_workspace_objects.filter(
        organization=operator.organization
    ).first()
    assert (
        service.claim_set(
            owner.organization_id, getattr(owner_ws, "pk", None)
        ).products[p.CONSOLE]
        == "active"
    )
    assert (
        service.claim_set(
            operator.organization_id, getattr(operator_ws, "pk", None)
        ).products.get(p.CONSOLE)
        != "active"
    )


def test_resolve_org_skips_an_inactive_older_membership(tenants):
    """A membership the person was removed from is never printed as their organization_id."""
    from datetime import timedelta

    from accounts.models.organization_membership import OrganizationMembership

    person = tenants.a.user
    current = OrganizationMembership.no_workspace_objects.get(
        user=person, organization=tenants.a.organization
    )
    old = OrganizationMembership.no_workspace_objects.create(
        user=person,
        organization=tenants.b.organization,
        is_active=True,
    )
    OrganizationMembership.no_workspace_objects.filter(pk=old.pk).update(
        is_active=False, created_at=current.created_at - timedelta(days=30)
    )

    resolved = run("resolve-org", "--email", person.email)

    assert resolved["organization_id"] == str(tenants.a.organization.pk)
    assert str(tenants.b.organization.pk) not in {
        org["id"] for org in resolved["organizations"]
    }
