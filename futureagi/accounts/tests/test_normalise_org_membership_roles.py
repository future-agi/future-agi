"""Tests for normalise_org_membership_roles management command and helpers."""

import uuid
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from accounts.management.commands.normalise_org_membership_roles import (
    expected_org_role_for_level,
    normalise_org_membership_roles,
)
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles


def _make_membership(org, *, level, role, is_active=True, deleted=False):
    suffix = uuid.uuid4().hex[:8]
    user = User.objects.create(
        email=f"norm-{suffix}@example.com",
        name="Norm Test",
        organization=org,
        is_active=True,
    )
    membership = OrganizationMembership.all_objects.create(
        user=user,
        organization=org,
        level=level,
        role=role,
        is_active=is_active,
        deleted=deleted,
    )
    # Bypass any model save normalization so we faithfully reproduce legacy mismatched rows.
    OrganizationMembership._base_manager.filter(pk=membership.pk).update(
        level=level,
        role=role,
        is_active=is_active,
        deleted=deleted,
    )
    membership.refresh_from_db()
    return membership


def test_expected_org_role_for_level_mapping():
    assert expected_org_role_for_level(Level.OWNER) == OrganizationRoles.OWNER
    assert expected_org_role_for_level(Level.ADMIN) == OrganizationRoles.ADMIN
    assert expected_org_role_for_level(Level.MEMBER) == OrganizationRoles.MEMBER
    assert (
        expected_org_role_for_level(Level.VIEWER) == OrganizationRoles.MEMBER_VIEW_ONLY
    )
    assert expected_org_role_for_level(None) is None
    assert expected_org_role_for_level(99) is None


@pytest.mark.django_db
def test_dry_run_and_check_detect_mismatches_without_writing():
    org = Organization.objects.create(name=f"norm-org-{uuid.uuid4().hex[:8]}")
    m_admin_as_member = _make_membership(
        org, level=Level.ADMIN, role=OrganizationRoles.MEMBER
    )
    m_admin_as_viewer = _make_membership(
        org, level=Level.ADMIN, role=OrganizationRoles.MEMBER_VIEW_ONLY
    )
    m_member_as_admin = _make_membership(
        org, level=Level.MEMBER, role=OrganizationRoles.ADMIN
    )
    m_viewer_as_admin = _make_membership(
        org, level=Level.VIEWER, role=OrganizationRoles.ADMIN
    )
    m_owner_ok = _make_membership(org, level=Level.OWNER, role=OrganizationRoles.OWNER)
    m_unknown = _make_membership(org, level=99, role=OrganizationRoles.MEMBER)

    qs = OrganizationMembership.all_objects.filter(organization=org)
    summary = normalise_org_membership_roles(apply=False, queryset=qs)
    assert summary["scanned"] == 6
    assert summary["mismatched"] == 4
    assert summary["updated"] == 0
    assert summary["unknown_level"] == 1

    # Verify DB was not modified during dry-run.
    m_admin_as_member.refresh_from_db()
    assert m_admin_as_member.role == OrganizationRoles.MEMBER
    m_owner_ok.refresh_from_db()
    assert m_owner_ok.role == OrganizationRoles.OWNER
    m_unknown.refresh_from_db()
    assert m_unknown.role == OrganizationRoles.MEMBER

    # --check via CLI fails when mismatches exist.
    out = StringIO()
    with pytest.raises(CommandError, match="mismatched|role != level"):
        call_command("normalise_org_membership_roles", "--check", stdout=out)
    assert "[DRY-RUN]" in out.getvalue()

    # Verify all four mismatched rows are still untouched.
    for row, expected_before in [
        (m_admin_as_viewer, OrganizationRoles.MEMBER_VIEW_ONLY),
        (m_member_as_admin, OrganizationRoles.ADMIN),
        (m_viewer_as_admin, OrganizationRoles.ADMIN),
    ]:
        row.refresh_from_db()
        assert row.role == expected_before


@pytest.mark.django_db
def test_apply_normalises_mismatched_rows_and_is_idempotent():
    org = Organization.objects.create(name=f"norm-apply-{uuid.uuid4().hex[:8]}")
    m1 = _make_membership(org, level=Level.ADMIN, role=OrganizationRoles.MEMBER)
    m2 = _make_membership(
        org, level=Level.ADMIN, role=OrganizationRoles.MEMBER_VIEW_ONLY
    )
    m3 = _make_membership(org, level=Level.MEMBER, role=OrganizationRoles.ADMIN)
    m4 = _make_membership(
        org, level=Level.VIEWER, role=OrganizationRoles.ADMIN, is_active=False
    )
    m5 = _make_membership(
        org, level=Level.OWNER, role=OrganizationRoles.ADMIN, deleted=True
    )
    m_unknown = _make_membership(org, level=99, role=OrganizationRoles.MEMBER)

    qs = OrganizationMembership.all_objects.filter(organization=org)
    summary = normalise_org_membership_roles(apply=True, batch_size=2, queryset=qs)
    assert summary["scanned"] == 6
    assert summary["mismatched"] == 5
    assert summary["updated"] == 5
    assert summary["unknown_level"] == 1

    for row, expected in [
        (m1, OrganizationRoles.ADMIN),
        (m2, OrganizationRoles.ADMIN),
        (m3, OrganizationRoles.MEMBER),
        (m4, OrganizationRoles.MEMBER_VIEW_ONLY),
        (m5, OrganizationRoles.OWNER),
        (m_unknown, OrganizationRoles.MEMBER),
    ]:
        row.refresh_from_db()
        assert row.role == expected

    # Second run is completely idempotent and --check passes with 0 mismatches.
    second = normalise_org_membership_roles(apply=False, queryset=qs)
    assert second["mismatched"] == 0
    assert second["updated"] == 0

    out = StringIO()
    call_command("normalise_org_membership_roles", "--apply", "--check", stdout=out)
    assert "[APPLY]" in out.getvalue()
