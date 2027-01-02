from datetime import timedelta
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

import pytest
from django.test import override_settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.test import APIClient

from accounts.authentication import bearer_is_support_session
from accounts.models.audit_log import AuditAction, AuditLog, AuditScope
from accounts.models.organization import Organization
from accounts.models.user import OrgApiKey, User
from accounts.models.workspace import Workspace
from accounts.permissions import RefusesSupportSession, RefusesWorkspaceBoundKey
from accounts.services.default_workspace import get_or_create_default_workspace
from accounts.services.sos_service import start_sos_session
from accounts.services.token_service import issue_tokens
from accounts.services.workspace_membership import create_workspace_membership
from accounts.tests._api_key_tenant import add_user, join, make_key, make_organization
from tfc.capabilities import service
from tfc.capabilities import testing as capability_testing
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.licensing.types import (
    DeploymentFlavor,
    DeploymentLocation,
    LicenseSnapshot,
    LicenseState,
)
from tfc.settings.settings import MIDDLEWARE as DEPLOYED_MIDDLEWARE
from tfc.tests.sign_in import SignedInClient
from tfc.utils.audit import log_audit, mute_audit_signals

pytestmark = pytest.mark.django_db
preserve_capability_service = capability_testing.preserve_capability_service
URL = "/api/audit-logs/"
ORGANIZATION_READER_URL = "/accounts/organization/audit-logs/"


class _License:
    def __init__(self, features: frozenset[str] | None) -> None:
        self.features = features

    def get_snapshot(self) -> LicenseSnapshot:
        if self.features is None:
            return LicenseSnapshot(state=LicenseState.MISSING)
        now = timezone.now()
        return LicenseSnapshot(
            state=LicenseState.ACTIVE,
            features=self.features,
            issued_at=now - timedelta(days=1),
            expires_at=now + timedelta(days=30),
            grace_ends_at=now + timedelta(days=60),
            validated_at=now,
        )


def _license_audit_logs() -> None:
    service.configure(
        flavor=DeploymentFlavor.SELF_HOSTED_EE,
        location=DeploymentLocation.SELF_HOSTED,
        license_resolver=_License(frozenset({"audit_logs"})),
    )


@pytest.fixture(autouse=True)
def _self_hosted(preserve_capability_service: None) -> None:
    _license_audit_logs()


def _session(user: User) -> APIClient:
    client = APIClient()
    token = issue_tokens(user)["access"]
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client


def _unrecorded_default_workspace(organization: Organization, user: User) -> None:
    """Create the organization's default workspace without an audit event.

    A request that finds no default workspace creates one and records
    ``workspace.created`` in the organization's audit log. Creating it first,
    unrecorded, keeps the log to the events a test writes itself.
    """
    with mute_audit_signals():
        get_or_create_default_workspace(organization, created_by=user)


@pytest.mark.parametrize("level", [Level.ADMIN, Level.OWNER])
def test_self_hosted_admin_reads_event_summary(organization, level):
    admin = add_user(organization, level=level)
    _unrecorded_default_workspace(organization, admin)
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
    _unrecorded_default_workspace(selected, admin)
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
            {"limit": 1000, "page": page},
            HTTP_X_ORGANIZATION_ID=str(selected.pk),
        )
        assert response.status_code == 200
        data = response.json()
        assert data["count"] == 101
        assert data["current_page"] == page
        assert data["total_pages"] == 2
        assert [UUID(row["id"]).int for row in data["results"]] == expected
        assert all(row["actor_id"] is None for row in data["results"])


def test_a_query_organization_other_than_the_selected_one_is_refused():
    primary = make_organization()
    selected = make_organization()
    admin = add_user(primary, level=Level.ADMIN)
    join(admin, selected, level=Level.ADMIN)
    AuditLog.objects.create(
        organization=primary,
        action=AuditAction.INVITE_RESENT,
        scope=AuditScope.ORGANIZATION,
        target_id=uuid4(),
    )

    response = _session(admin).get(
        URL,
        {"organization_id": str(primary.pk)},
        HTTP_X_ORGANIZATION_ID=str(selected.pk),
    )
    assert response.status_code == 403
    assert response.data["code"] == "tenant_selection_unavailable"
    assert "results" not in response.data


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


def _configure_cloud_plan(entitled: set[str]) -> None:
    resolver = Mock(spec=service.CloudPlanResolver)
    resolver.has_feature.side_effect = lambda org, feature: org in entitled
    resolver.get_upgrade_cta.return_value = None
    service.configure(
        flavor=DeploymentFlavor.CLOUD,
        location=DeploymentLocation.CLOUD,
        cloud_plan_resolver=resolver,
    )


@pytest.mark.requires_ee
@pytest.mark.parametrize("url", [URL, ORGANIZATION_READER_URL])
@override_settings(MIDDLEWARE=DEPLOYED_MIDDLEWARE, STARTUP_SCHEMA_GUARD_ENABLED=False)
def test_cloud_audit_log_access_through_deployed_middleware(url: str) -> None:
    assert "tfc.middleware.ee_features.ee_feature_middleware" in DEPLOYED_MIDDLEWARE
    organization = make_organization()
    admin = add_user(organization, level=Level.ADMIN)
    member = add_user(organization, level=Level.MEMBER)

    with patch("ee.usage.middleware.ee.DeploymentMode.is_cloud", return_value=True):
        _configure_cloud_plan(entitled=set())
        assert _session(member).get(url).status_code == 403

        client = _session(admin)
        refused = client.get(url)
        assert refused.status_code == 402
        assert refused.json()["code"] == "PLAN_FEATURE_MISSING"
        assert refused.json()["error"]["detail"]["feature"] == "audit_logs"

        _configure_cloud_plan(entitled={str(organization.pk)})
        assert client.get(url).status_code == 200


def test_both_readers_refuse_a_cloud_plan_without_audit_logs() -> None:
    organization = make_organization()
    admin = add_user(organization, level=Level.ADMIN)
    AuditLog.objects.create(
        organization=organization,
        action=AuditAction.INVITE_RESENT,
        scope=AuditScope.ORGANIZATION,
        target_id=uuid4(),
    )
    _configure_cloud_plan(entitled=set())
    client = _session(admin)

    reader = client.get(ORGANIZATION_READER_URL)
    gated = client.get(URL)

    assert reader.status_code == gated.status_code == 402
    assert reader.json() == gated.json()
    assert reader.json()["code"] == "PLAN_FEATURE_MISSING"
    assert reader.json()["error"]["detail"]["feature"] == "audit_logs"


def test_organization_reader_lists_only_the_entitled_orgs_events():
    entitled = make_organization()
    other = make_organization()
    admin = add_user(entitled, level=Level.ADMIN)
    _unrecorded_default_workspace(entitled, admin)
    own_event = AuditLog.objects.create(
        organization=entitled,
        action=AuditAction.INVITE_RESENT,
        scope=AuditScope.ORGANIZATION,
        target_id=uuid4(),
    )
    AuditLog.objects.create(
        organization=other,
        action=AuditAction.MEMBER_INVITED,
        scope=AuditScope.ORGANIZATION,
        target_id=uuid4(),
    )
    _configure_cloud_plan(entitled={str(entitled.pk)})

    response = _session(admin).get(ORGANIZATION_READER_URL)

    assert response.status_code == 200
    payload = response.json()["result"]
    assert payload["total"] == 1
    assert [row["id"] for row in payload["results"]] == [str(own_event.pk)]


@pytest.mark.parametrize("level", [Level.ADMIN, Level.OWNER])
@pytest.mark.parametrize(
    "resolver,reason",
    [
        (None, "EE_CODE_UNAVAILABLE"),
        (_License(None), "LICENSE_MISSING"),
        (_License(frozenset({"scim"})), "LICENSE_FEATURE_MISSING"),
    ],
)
@override_settings(MIDDLEWARE=DEPLOYED_MIDDLEWARE, STARTUP_SCHEMA_GUARD_ENABLED=False)
def test_self_hosted_records_events_before_read_access_is_licensed(
    level: int, resolver: _License | None, reason: str
) -> None:
    # Test settings omit the feature middleware that runs before authentication.
    service.configure(
        flavor=(
            DeploymentFlavor.OSS
            if resolver is None
            else DeploymentFlavor.SELF_HOSTED_EE
        ),
        location=DeploymentLocation.SELF_HOSTED,
        license_resolver=resolver,
    )
    organization = make_organization()
    admin = add_user(organization, level=level)
    member = add_user(organization, level=Level.MEMBER)
    _unrecorded_default_workspace(organization, admin)
    event = log_audit(
        organization=organization,
        actor=admin,
        action=AuditAction.INVITE_RESENT,
        scope=AuditScope.ORGANIZATION,
        target_id=uuid4(),
    )
    assert event is not None

    member_client = _session(member)
    for url in (ORGANIZATION_READER_URL, URL):
        assert member_client.get(url).status_code == 403

    client = _session(admin)
    reader = client.get(ORGANIZATION_READER_URL)
    summary = client.get(URL)
    assert reader.status_code == summary.status_code == 402
    body = reader.json()
    assert body == summary.json()
    assert body["code"] == reason
    assert body["error"]["detail"]["feature"] == "audit_logs"
    assert body["upgrade_required"] is True
    assert "results" not in body
    assert str(event.pk) not in reader.content.decode()
    saved = AuditLog.no_workspace_objects.get(pk=event.pk)
    assert saved.organization_id == organization.pk
    assert saved.actor_id == admin.pk
    assert saved.action == AuditAction.INVITE_RESENT
    assert saved.target_id == event.target_id

    _license_audit_logs()
    assert str(event.pk) in _reader_ids(client.get(ORGANIZATION_READER_URL))
    assert str(event.pk) in _listed_ids(client.get(URL))


def test_both_readers_check_the_admin_level_before_the_cloud_plan() -> None:
    organization = make_organization()
    member = add_user(organization, level=Level.MEMBER)
    _configure_cloud_plan(entitled=set())

    client = _session(member)
    for url in (ORGANIZATION_READER_URL, URL):
        assert client.get(url).status_code == 403


def test_audit_log_list_is_read_only(organization):
    admin = add_user(organization, level=Level.ADMIN)
    client = _session(admin)
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        assert client.generic(method, URL).status_code == 405


def _event(organization: Organization) -> AuditLog:
    return AuditLog.objects.create(
        organization=organization,
        action=AuditAction.MEMBER_INVITED,
        scope=AuditScope.ORGANIZATION,
        target_id=uuid4(),
    )


def _admin_with_events() -> tuple[Organization, User, set[str]]:
    """An Admin of an organization holding two events, and the ids of those
    events. Another organization holds a third event."""
    organization = make_organization()
    admin = add_user(organization, level=Level.ADMIN)
    held = {str(_event(organization).pk), str(_event(organization).pk)}
    _event(make_organization())
    return organization, admin, held


def _admin_key(organization: Organization, admin: User) -> OrgApiKey:
    """The Admin's own key, bound to a new workspace of the organization."""
    with mute_audit_signals():  # The new workspace is setup, not a listed event.
        key = make_key(organization, admin, key_type="user", user=admin)
    assert key.workspace_id is not None
    return key


def _key_client(key: OrgApiKey) -> APIClient:
    # SignedInClient clears the workspace context each request sets.
    client = SignedInClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _listed_ids(response) -> set[str]:
    assert response.status_code == 200, response.content
    return {row["id"] for row in response.json()["results"]}


def _assert_refused_without_events(response, held: set[str]) -> None:
    assert response.status_code == 403, response.content
    assert "results" not in response.json()
    body = response.content.decode()
    assert not any(event_id in body for event_id in held)


def test_an_admins_workspace_bound_key_is_refused():
    # A workspace-bound key acts only in its own workspace; the audit log covers
    # the whole organization.
    organization, admin, held = _admin_with_events()
    key = _admin_key(organization, admin)

    response = _key_client(key).get(URL)

    _assert_refused_without_events(response, held)
    assert response.data["detail"] == RefusesWorkspaceBoundKey.message


def test_an_admins_key_without_a_workspace_reads_the_organizations_events():
    organization, admin, held = _admin_with_events()
    key = _admin_key(organization, admin)
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=None)

    response = _key_client(key).get(URL)

    assert _listed_ids(response) == held


def test_the_system_key_reads_the_organizations_events():
    # The system key acts as the organization's earliest member, here the Admin.
    # Its workspace is a default, not a limit.
    organization, admin, held = _admin_with_events()
    with mute_audit_signals():  # The key's workspace is setup, not a listed event.
        key = make_key(organization, admin, key_type="system")
    assert key.workspace_id is not None

    response = _key_client(key).get(URL)

    assert _listed_ids(response) == held


def test_a_support_session_for_an_admin_is_refused():
    # A session support started for the Admin signs in as the Admin but is not
    # the Admin's own sign-in, so it may not read the organization's audit log.
    # The Admin's own sign-in reads it.
    organization, admin, held = _admin_with_events()
    _unrecorded_default_workspace(organization, admin)
    access = start_sos_session(admin, source="test")["access"]
    assert bearer_is_support_session(admin, access) is True
    client = SignedInClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")

    response = client.get(URL)

    _assert_refused_without_events(response, held)
    assert response.json()["code"] == "support_session"
    assert response.data["detail"] == RefusesSupportSession.message
    assert _listed_ids(_session(admin).get(URL)) == held


def _reader_ids(response) -> set[str]:
    """The ids listed by the organization reader, which wraps its page in
    ``result``."""
    assert response.status_code == 200, response.content
    return {row["id"] for row in response.json()["result"]["results"]}


def test_organization_reader_refuses_a_workspace_bound_key():
    organization, admin, held = _admin_with_events()
    key = _admin_key(organization, admin)

    response = _key_client(key).get(ORGANIZATION_READER_URL)

    _assert_refused_without_events(response, held)
    assert response.data["detail"] == RefusesWorkspaceBoundKey.message


def test_organization_reader_lists_events_for_a_key_without_a_workspace():
    organization, admin, held = _admin_with_events()
    key = _admin_key(organization, admin)
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(workspace=None)

    response = _key_client(key).get(ORGANIZATION_READER_URL)

    assert _reader_ids(response) == held


def test_organization_reader_lists_events_for_the_system_key():
    # The system key's workspace is a default, not a limit.
    organization, admin, held = _admin_with_events()
    with mute_audit_signals():  # The key's workspace is setup, not a listed event.
        key = make_key(organization, admin, key_type="system")
    assert key.workspace_id is not None

    response = _key_client(key).get(ORGANIZATION_READER_URL)

    assert _reader_ids(response) == held


def test_organization_reader_refuses_a_support_session():
    # The Admin's own sign-in reads the events; a session support started for
    # the Admin does not.
    organization, admin, held = _admin_with_events()
    _unrecorded_default_workspace(organization, admin)
    access = start_sos_session(admin, source="test")["access"]
    assert bearer_is_support_session(admin, access) is True
    client = SignedInClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")

    response = client.get(ORGANIZATION_READER_URL)

    _assert_refused_without_events(response, held)
    assert response.json()["code"] == "support_session"
    assert response.data["detail"] == RefusesSupportSession.message
    assert _reader_ids(_session(admin).get(ORGANIZATION_READER_URL)) == held
