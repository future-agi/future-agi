"""POST /tracer/shared-links/<id>/rotate/ replaces a link's token."""

# ruff: noqa: F811

import hashlib
import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tracer.models.shared_link import AccessType, ResourceType, SharedLink
from tracer.tests.test_shared_link_resolve import _client_for
from tracer.tests.test_shared_link_workspace_scope import (  # noqa: F401
    LINKS_URL,
    _jwt_client,
    _make_link,
    _make_user,
    org_setup,
)


def _rotate_url(link) -> str:
    return f"{LINKS_URL}{link.id}/rotate/"


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _make_trace_link(
    organization,
    workspace,
    created_by,
    *,
    access_type=AccessType.RESTRICTED,
    resource_type=ResourceType.TRACE.value,
) -> SharedLink:
    return SharedLink.no_workspace_objects.create(
        resource_type=resource_type,
        resource_id=str(uuid.uuid4()),
        trace_project_id=uuid.uuid4(),
        access_type=access_type,
        created_by=created_by,
        organization=organization,
        workspace=workspace,
    )


def _make_viewer(organization, workspace):
    """A workspace viewer: may read but not write in ``workspace``."""
    user = _make_user(
        organization,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        prefix="sl-viewer",
    )
    membership = OrganizationMembership.no_workspace_objects.get(
        user=user, organization=organization
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        role=OrganizationRoles.WORKSPACE_VIEWER,
        level=Level.WORKSPACE_VIEWER,
        organization_membership=membership,
        is_active=True,
    )
    return user


@pytest.mark.django_db
def test_rotate_trace_link_issues_new_token_once(org_setup):
    s = org_setup
    link = _make_trace_link(s.org, s.default_ws, s.owner)
    old_token = link.token
    client = _jwt_client(s.owner, s.org, s.default_ws)

    resp = client.post(_rotate_url(link), {}, format="json")

    assert resp.status_code == status.HTTP_200_OK, resp.content
    result = resp.json()["result"]
    new_token = result["token"]
    assert new_token and new_token != old_token
    assert result["share_url"].endswith(f"/shared/{new_token}")
    assert result["token_revision"] == 2
    link.refresh_from_db()
    assert link.token is None
    assert link.token_hash == _digest(new_token)
    assert link.token_revision == 2
    assert not SharedLink.no_workspace_objects.filter(
        token_hash=_digest(old_token)
    ).exists()

    detail = client.get(f"{LINKS_URL}{link.id}/")
    assert detail.status_code == status.HTTP_200_OK, detail.content
    assert detail.json()["result"]["token"] is None
    assert detail.json()["result"]["share_url"] is None
    assert detail.json()["result"]["token_revision"] == 2

    listed = client.get(LINKS_URL)
    assert listed.status_code == status.HTTP_200_OK, listed.content
    rows = [row for row in listed.json()["result"] if row["id"] == str(link.id)]
    assert len(rows) == 1
    assert rows[0]["token_revision"] == 2


@pytest.mark.django_db
def test_rotate_session_link_issues_new_token(org_setup):
    s = org_setup
    link = _make_trace_link(
        s.org, s.default_ws, s.owner, resource_type=ResourceType.SESSION.value
    )
    old_token = link.token
    client = _jwt_client(s.owner, s.org, s.default_ws)

    resp = client.post(_rotate_url(link), {}, format="json")

    assert resp.status_code == status.HTTP_200_OK, resp.content
    new_token = resp.json()["result"]["token"]
    assert new_token and new_token != old_token
    link.refresh_from_db()
    assert link.token is None
    assert link.token_hash == _digest(new_token)
    assert link.token_revision == 2


@pytest.mark.django_db
@pytest.mark.parametrize(
    "resource_type",
    [ResourceType.PROJECT.value, ResourceType.DATASET.value],
)
def test_rotate_refuses_plain_token_links(org_setup, resource_type):
    s = org_setup
    link = _make_link(s.org, s.default_ws, s.owner, resource_type, uuid.uuid4())
    old_token = link.token
    client = _jwt_client(s.owner, s.org, s.default_ws)

    resp = client.post(_rotate_url(link), {}, format="json")

    assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
    link.refresh_from_db()
    assert link.token == old_token
    assert link.token_revision == 1


@pytest.mark.django_db
@pytest.mark.parametrize("case", ["revoked", "expired"])
def test_rotate_refuses_revoked_and_expired_links(org_setup, case):
    s = org_setup
    link = _make_trace_link(s.org, s.default_ws, s.owner)
    if case == "revoked":
        link.is_active = False
    else:
        link.expires_at = timezone.now() - timedelta(minutes=5)
    link.save()
    old_hash = link.token_hash
    client = _jwt_client(s.owner, s.org, s.default_ws)

    resp = client.post(_rotate_url(link), {}, format="json")

    assert resp.status_code == status.HTTP_400_BAD_REQUEST, resp.content
    link.refresh_from_db()
    assert link.token_hash == old_hash
    assert link.token_revision == 1


@pytest.mark.django_db
def test_rotate_refuses_member_who_is_not_creator_or_admin(org_setup):
    s = org_setup
    link = _make_trace_link(s.org, s.default_ws, s.owner)
    old_hash = link.token_hash
    member = _make_user(s.org, workspaces=[s.default_ws], prefix="sl-member")
    client = _jwt_client(member, s.org, s.default_ws)

    resp = client.post(_rotate_url(link), {}, format="json")

    assert resp.status_code == status.HTTP_403_FORBIDDEN, resp.content
    link.refresh_from_db()
    assert link.token_hash == old_hash
    assert link.token_revision == 1


@pytest.mark.django_db
def test_rotate_link_in_another_workspace_is_not_found(org_setup):
    s = org_setup
    member_a = _make_user(s.org, workspaces=[s.ws_a], prefix="sl-member-a")
    link = _make_link(
        s.org,
        s.ws_b,
        s.owner,
        ResourceType.PROJECT.value,
        uuid.uuid4(),
        access_type=AccessType.RESTRICTED,
    )
    old_token = link.token
    client = _jwt_client(member_a, s.org, s.ws_a)

    resp = client.post(_rotate_url(link), {}, format="json")

    assert resp.status_code == status.HTTP_404_NOT_FOUND, resp.content
    link.refresh_from_db()
    assert link.token == old_token


@pytest.mark.django_db
def test_rotate_public_link_needs_write_access(org_setup):
    s = org_setup
    writer = _make_user(s.org, workspaces=[s.ws_a], prefix="sl-writer")
    viewer = _make_viewer(s.org, s.ws_a)
    assert not viewer.can_write_to_workspace(s.ws_a)
    writer_link = _make_trace_link(s.org, s.ws_a, writer, access_type=AccessType.PUBLIC)
    viewer_public = _make_trace_link(
        s.org, s.ws_a, viewer, access_type=AccessType.PUBLIC
    )
    viewer_restricted = _make_trace_link(
        s.org, s.ws_a, viewer, access_type=AccessType.RESTRICTED
    )
    public_hash = viewer_public.token_hash
    restricted_hash = viewer_restricted.token_hash

    allowed = _jwt_client(writer, s.org, s.ws_a).post(
        _rotate_url(writer_link), {}, format="json"
    )
    # This client reaches the view for a viewer's POST, so each status below
    # comes from the rotate rule, not the workspace write gate.
    viewer_client = _client_for(s.ws_a, viewer)
    try:
        refused = viewer_client.post(_rotate_url(viewer_public), {}, format="json")
        # Positive control: the creator of a restricted link may rotate it
        # without write access.
        control = viewer_client.post(_rotate_url(viewer_restricted), {}, format="json")
    finally:
        viewer_client.stop_workspace_injection()

    assert allowed.status_code == status.HTTP_200_OK, allowed.content
    assert allowed.json()["result"]["token"]
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.content
    viewer_public.refresh_from_db()
    assert viewer_public.token_hash == public_hash
    assert viewer_public.token_revision == 1
    assert control.status_code == status.HTTP_200_OK, control.content
    new_token = control.json()["result"]["token"]
    viewer_restricted.refresh_from_db()
    assert viewer_restricted.token_hash != restricted_hash
    assert viewer_restricted.token_hash == _digest(new_token)
    assert viewer_restricted.token_revision == 2
