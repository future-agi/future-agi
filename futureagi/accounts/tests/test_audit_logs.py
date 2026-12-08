from datetime import timedelta
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.test import APIClient

from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from accounts.models.user import User
from accounts.models.workspace import Workspace
from accounts.services.token_service import issue_tokens
from accounts.services.workspace_membership import create_workspace_membership
from accounts.tests._api_key_tenant import add_user, join, make_organization
from tfc.capabilities import service
from tfc.capabilities import testing as capability_testing
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.licensing.types import DeploymentFlavor, DeploymentLocation

pytestmark = pytest.mark.django_db
preserve_capability_service = capability_testing.preserve_capability_service
URL = "/api/audit-logs/"


@pytest.fixture(autouse=True)
def _self_hosted(preserve_capability_service: None) -> None:
    service.configure(
        flavor=DeploymentFlavor.OSS,
        location=DeploymentLocation.SELF_HOSTED,
    )


def _session(user: User) -> APIClient:
    client = APIClient()
    token = issue_tokens(user)["access"]
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client


@pytest.mark.parametrize("level", [Level.ADMIN, Level.OWNER])
def test_self_hosted_admin_reads_event_summary(organization, level):
    admin = add_user(organization, level=level)
    event = AuditLog.objects.create(
        organization=organization,
        actor=admin,
        action=AuditAction.INVITE_RESENT,
        scope=AuditScope.ORGANIZATION,
        target_id=uuid4(),
        metadata={"token": "sample-invite-value"},
        changes={"email": "invitee@example.invalid"},
    )

    response = _session(admin).get(URL)

    assert response.status_code == 200
    (row,) = response.json()["results"]
    assert parse_datetime(row.pop("created_at")) == event.created_at
    assert row == {
        "id": str(event.pk),
        "actor_id": str(admin.pk),
        "target_id": str(event.target_id),
        "action": "invite.resent",
        "scope": "organization",
    }


def test_active_user_and_organization_membership_are_required(organization):
    assert APIClient().get(URL).status_code == 401
    admin = add_user(organization, level=Level.ADMIN, membership_active=False)
    assert _session(admin).get(URL).status_code == 403
    active_admin = add_user(organization, level=Level.ADMIN)
    client = _session(active_admin)
    User.objects.filter(pk=active_admin.pk).update(is_active=False)
    assert client.get(URL).status_code == 401


@pytest.mark.parametrize("workspace_admin", [False, True])
def test_organization_role_is_checked_in_the_selected_organization(workspace_admin):
    primary = make_organization()
    selected = make_organization()
    user = add_user(primary, level=Level.OWNER)
    membership = join(user, selected, level=Level.MEMBER)
    if workspace_admin:
        workspace = Workspace.objects.create(
            name="Review",
            organization=selected,
            created_by=user,
            is_default=True,
        )
        create_workspace_membership(
            workspace=workspace,
            user=user,
            role=OrganizationRoles.WORKSPACE_ADMIN,
            level=Level.WORKSPACE_ADMIN,
            organization_membership=membership,
        )

    client = _session(user)
    assert client.get(URL, HTTP_X_ORGANIZATION_ID=str(primary.pk)).status_code == 200
    assert client.get(URL, HTTP_X_ORGANIZATION_ID=str(selected.pk)).status_code == 403


def test_selected_organization_requires_an_active_membership():
    primary = make_organization()
    selected = make_organization()
    admin = add_user(primary, level=Level.ADMIN)
    join(admin, selected, level=Level.ADMIN, active=False)
    client = _session(admin)

    assert client.get(URL).status_code == 200
    assert client.get(URL, HTTP_X_ORGANIZATION_ID=str(selected.pk)).status_code == 403


def test_query_only_organization_selection_is_rejected():
    primary = make_organization()
    selected = make_organization()
    admin = add_user(primary, level=Level.ADMIN)
    join(admin, selected, level=Level.ADMIN)
    client = _session(admin)

    assert client.get(URL, HTTP_X_ORGANIZATION_ID=str(selected.pk)).status_code == 200
    assert client.get(URL, {"organization_id": str(selected.pk)}).status_code == 400


def test_bearer_session_observes_the_selected_organizations_2fa_grace_period():
    primary = make_organization()
    selected = make_organization()
    admin = add_user(primary, level=Level.ADMIN)
    join(admin, selected, level=Level.ADMIN)
    client = _session(admin)
    selected.require_2fa = True
    selected.require_2fa_enforced_at = timezone.now()
    selected.save(update_fields=["require_2fa", "require_2fa_enforced_at"])

    allowed = client.get(URL, HTTP_X_ORGANIZATION_ID=str(selected.pk))
    assert allowed.status_code == 200
    assert allowed["X-2FA-Required"] == "grace-period"

    elapsed_days = selected.require_2fa_grace_period_days + 1
    selected.require_2fa_enforced_at -= timedelta(days=elapsed_days)
    selected.save(update_fields=["require_2fa_enforced_at"])
    denied = client.get(URL, HTTP_X_ORGANIZATION_ID=str(selected.pk))
    assert denied.status_code == 403
    assert denied.json()["code"] == "2fa_required"


def test_pagination_counts_and_orders_only_the_selected_organizations_events():
    primary = make_organization()
    selected = make_organization()
    admin = add_user(primary, level=Level.ADMIN)
    join(admin, selected, level=Level.ADMIN)
    AuditLog.objects.bulk_create(
        [
            AuditLog(
                id=UUID(int=i),
                organization=selected,
                action=AuditAction.MEMBER_INVITED,
                scope=AuditScope.ORGANIZATION,
                target_id=uuid4(),
            )
            for i in range(1, 102)
        ],
    )
    selected_rows = AuditLog.objects.filter(organization=selected)
    older = timezone.now() - timedelta(days=1)
    selected_rows.exclude(pk=UUID(int=1)).update(created_at=older)
    AuditLog.objects.create(
        organization=primary,
        action=AuditAction.INVITE_RESENT,
        scope=AuditScope.ORGANIZATION,
        target_id=uuid4(),
    )

    client = _session(admin)
    for page, expected in [(1, [1, *range(101, 2, -1)]), (2, [2])]:
        response = client.get(
            URL,
            {"limit": 1000, "page": page, "organization_id": str(primary.pk)},
            HTTP_X_ORGANIZATION_ID=str(selected.pk),
        )
        assert response.status_code == 200
        data = response.json()
        assert data["count"] == 101
        assert data["current_page"] == page
        assert data["total_pages"] == 2
        assert [UUID(row["id"]).int for row in data["results"]] == expected
        assert all(row["actor_id"] is None for row in data["results"])


def test_cloud_plan_is_checked_for_the_selected_organization():
    primary = make_organization()
    selected = make_organization()
    admin = add_user(primary, level=Level.ADMIN)
    join(admin, selected, level=Level.ADMIN)
    resolver = Mock(spec=service.CloudPlanResolver)
    resolver.has_feature.side_effect = lambda org, feature: org == str(selected.pk)
    resolver.get_upgrade_cta.return_value = None
    service.configure(
        flavor=DeploymentFlavor.CLOUD,
        location=DeploymentLocation.CLOUD,
        cloud_plan_resolver=resolver,
    )
    client = _session(admin)

    denied = client.get(URL, HTTP_X_ORGANIZATION_ID=str(primary.pk))
    assert denied.status_code == 402
    assert denied.json()["error"]["detail"]["feature"] == "audit_logs"
    resolver.has_feature.assert_called_with(str(primary.pk), "audit_logs")
    allowed = client.get(URL, HTTP_X_ORGANIZATION_ID=str(selected.pk))
    assert allowed.status_code == 200
    resolver.has_feature.assert_called_with(str(selected.pk), "audit_logs")


def test_audit_log_list_is_read_only(organization):
    admin = add_user(organization, level=Level.ADMIN)
    client = _session(admin)
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        assert client.generic(method, URL).status_code == 405
