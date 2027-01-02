"""The organization audit log names the people and workspaces its entries store by id."""

from __future__ import annotations

from unittest.mock import patch
from uuid import uuid4

import pytest

from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from accounts.models.organization import Organization
from accounts.models.organization_invite import OrganizationInvite
from accounts.models.user import User
from accounts.models.workspace import Workspace
from accounts.services.token_service import issue_tokens
from accounts.tests._api_key_tenant import add_user, make_organization
from tfc.constants.levels import Level
from tfc.tests.sign_in import SignedInClient
from tfc.utils.audit import mute_audit_signals

pytestmark = pytest.mark.django_db

READER_URL = "/accounts/organization/audit-logs/"
INVITE_URL = "/accounts/organization/invite/"


@pytest.fixture(autouse=True)
def _plan_has_audit_logs():
    with patch("accounts.views.audit_log_views.check_audit_log_entitlement"):
        yield


def _client(user: User) -> SignedInClient:
    client = SignedInClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_tokens(user)['access']}")
    return client


def _workspace(
    organization: Organization, user: User, name: str, **fields
) -> Workspace:
    with mute_audit_signals():
        return Workspace.no_workspace_objects.create(
            name=name, organization=organization, created_by=user, **fields
        )


@pytest.fixture
def admin() -> User:
    organization = make_organization()
    user = add_user(organization, level=Level.OWNER)
    _workspace(organization, user, "Main", is_default=True)
    return user


def _entries(admin: User, action: str) -> list[dict]:
    response = _client(admin).get(READER_URL, {"action": action})
    assert response.status_code == 200, response.content
    return response.json()["result"]["results"]


def _stored(admin: User, action: str, target_id, changes: dict) -> AuditLog:
    """An entry as an older release stored it."""
    return AuditLog.objects.create(
        organization=admin.organization,
        actor=admin,
        action=action,
        scope=AuditScope.ORGANIZATION,
        target_id=target_id,
        changes=changes,
    )


def _invite(admin: User, email: str, workspace: Workspace) -> OrganizationInvite:
    with patch("accounts.utils.email_helper"):
        response = _client(admin).post(
            INVITE_URL,
            {
                "emails": [email],
                "org_level": Level.MEMBER,
                "workspace_access": [
                    {
                        "workspace_id": str(workspace.id),
                        "level": Level.WORKSPACE_MEMBER,
                    }
                ],
            },
            format="json",
        )
    assert response.status_code == 200, response.content
    return OrganizationInvite.objects.get(target_email=email)


def test_an_invite_entry_names_the_workspaces_it_gives(admin):
    support = _workspace(
        admin.organization, admin, "support-eu", display_name="Support EU"
    )
    _invite(admin, "invitee@example.com", support)

    (entry,) = _entries(admin, "member.invited")

    # The shape the web page reads (organizationAuditLogs.test.js).
    assert entry["changes"] == {
        "email": "invitee@example.com",
        "level": Level.MEMBER,
        "workspace_access": [{"workspace_id": str(support.id), "level": 3}],
    }
    assert entry["workspace_names"] == {str(support.id): "Support EU"}


def test_a_resent_and_a_cancelled_invite_name_the_person(
    admin, django_capture_on_commit_callbacks
):
    main = Workspace.no_workspace_objects.get(organization=admin.organization)
    invite = _invite(admin, "resent@example.com", main)
    client = _client(admin)
    with patch("accounts.views.rbac_views.send_invite_email"):
        resent = client.post(
            f"{INVITE_URL}resend/", {"invite_id": str(invite.id)}, format="json"
        )
    assert resent.status_code == 200, resent.content

    (entry,) = _entries(admin, "invite.resent")

    assert entry["changes"] == {"email": "resent@example.com"}
    assert entry["target_email"] == "resent@example.com"

    with django_capture_on_commit_callbacks(execute=True):
        cancelled = client.delete(
            f"{INVITE_URL}cancel/", {"invite_id": str(invite.id)}, format="json"
        )
    assert cancelled.status_code == 200, cancelled.content
    for action in ("invite.resent", "invite.cancelled"):
        (entry,) = _entries(admin, action)
        assert entry["changes"] == {"email": "resent@example.com"}
        assert entry["target_email"] == "resent@example.com"


def test_older_entries_name_the_person_they_store_by_id_only(admin):
    organization = admin.organization
    member = add_user(organization, level=Level.MEMBER)
    invite = OrganizationInvite.objects.create(
        organization=organization,
        target_email="older@example.com",
        level=Level.MEMBER,
        invited_by=admin,
    )
    _stored(admin, AuditAction.INVITE_RESENT, invite.id, {})
    _stored(admin, AuditAction.INVITE_RESENT, uuid4(), {})  # Its invite is gone.
    _stored(
        admin,
        AuditAction.MEMBER_ROLE_UPDATED,
        member.id,
        {"org_level": {"old": 3, "new": 8}},
    )

    assert {row["target_email"] for row in _entries(admin, "invite.resent")} == {
        "older@example.com",
        None,
    }
    (role_change,) = _entries(admin, "member.role_updated")
    assert role_change["target_email"] == member.email


def test_every_stored_workspace_shape_is_named_and_a_bad_value_is_not_an_error(admin):
    organization = admin.organization
    one = _workspace(organization, admin, "One")
    two = _workspace(organization, admin, "Two", is_active=False)
    elsewhere = make_organization()
    other = _workspace(elsewhere, add_user(elsewhere, level=Level.OWNER), "Other")
    ids = [str(one.id), str(two.id), str(other.id)]
    for action, changes in [
        (AuditAction.WS_MEMBER_REMOVED, {"workspace_ids": ids}),
        (AuditAction.WS_MEMBER_ADDED, {"workspace_id": ids[0], "role": "Member"}),
        (AuditAction.INVITE_ACCEPTED, {"workspace_access": [{"level": 1}, "x", None]}),
        (AuditAction.INVITE_CANCELLED, {"workspace_id": "not-an-id"}),
    ]:
        _stored(admin, action, uuid4(), changes)

    names = {
        action: _entries(admin, action)[0]["workspace_names"]
        for action in (
            "workspace_member.removed",
            "workspace_member.added",
            "invite.accepted",
            "invite.cancelled",
        )
    }

    # Another organization's workspace is never named.
    assert names == {
        "workspace_member.removed": {ids[0]: "One", ids[1]: "Two"},
        "workspace_member.added": {ids[0]: "One"},
        "invite.accepted": {},
        "invite.cancelled": {},
    }
