"""Regression tests for host-update scope attribution deferral until membership
is verified by CanReadHostUpdateStatus.
"""

from types import SimpleNamespace

import pytest
from rest_framework.test import APIRequestFactory

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.services.token_service import issue_tokens
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.host_updates.permissions import (
    CanReadHostUpdateStatus,
    HostUpdateAuthentication,
)

pytestmark = pytest.mark.django_db


def _make_org_and_user(
    suffix: str,
    *,
    with_membership: bool,
    role: str = OrganizationRoles.ADMIN,
    level: int = Level.ADMIN,
):
    org = Organization.objects.create(name=f"host-update-org-{suffix}")
    user = User.objects.create(
        email=f"host-update-{suffix}@example.com",
        name=f"Host Update {suffix}",
        organization=org,
        organization_role=role,
        is_active=True,
    )
    if with_membership:
        OrganizationMembership.objects.create(
            user=user,
            organization=org,
            role=role,
            level=level,
            is_active=True,
        )
    return org, user


def _authenticate_host_update(user: User, org: Organization | None = None):
    tokens = issue_tokens(user)
    factory = APIRequestFactory()
    headers = {"HTTP_AUTHORIZATION": f"Bearer {tokens['access']}"}
    if org is not None:
        headers["HTTP_X_ORGANIZATION_ID"] = str(org.id)
    raw_req = factory.get("/api/v1/host-update-status/", **headers)
    drf_req = SimpleNamespace(
        META=raw_req.META,
        headers=raw_req.headers,
        GET=raw_req.GET,
        _request=raw_req,
    )
    auth = HostUpdateAuthentication()
    authed_user, authed_token = auth.authenticate(drf_req)
    drf_req.user = authed_user
    drf_req.auth = authed_token
    return raw_req, drf_req


def test_host_update_does_not_publish_attribution_scope_when_membership_missing():
    _org, user = _make_org_and_user("no-mem", with_membership=False)
    raw_req, drf_req = _authenticate_host_update(user)

    assert not hasattr(raw_req, "_authenticated_request_scope")
    assert CanReadHostUpdateStatus().has_permission(drf_req, None) is False
    assert not hasattr(raw_req, "_authenticated_request_scope")


def test_host_update_does_not_publish_attribution_scope_for_non_admin_member():
    org, user = _make_org_and_user(
        "member-only",
        with_membership=True,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
    )
    raw_req, drf_req = _authenticate_host_update(user, org=org)

    assert not hasattr(raw_req, "_authenticated_request_scope")
    assert CanReadHostUpdateStatus().has_permission(drf_req, None) is False
    assert not hasattr(raw_req, "_authenticated_request_scope")


def test_host_update_publishes_attribution_scope_after_admin_membership_verified():
    org, user = _make_org_and_user("admin-ok", with_membership=True)
    raw_req, drf_req = _authenticate_host_update(user, org=org)

    assert not hasattr(raw_req, "_authenticated_request_scope")
    assert CanReadHostUpdateStatus().has_permission(drf_req, None) is True
    assert getattr(raw_req, "_authenticated_request_scope", None) == (org, None)
