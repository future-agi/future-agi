from datetime import timedelta
from importlib import import_module
from unittest.mock import patch

import pytest
from django.db import connection, transaction
from django.db.migrations.state import ProjectState
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied, Throttled
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from accounts.authentication import (
    APIKeyAuthentication,
    decode_token,
    generate_encrypted_message,
)
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.totp_device import UserTOTPDevice
from accounts.models.user import OrgApiKey
from accounts.models.workspace import Workspace, WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db(transaction=True)


def test_scope_migration_retries_and_commits_before_backfill(monkeypatch):
    module = import_module("accounts.migrations.0047_auth_scope_revision")
    migration = module.Migration("0047_auth_scope_revision", "accounts")
    attempts = []
    backfills = []
    with connection.schema_editor(atomic=migration.atomic) as editor:
        execute = editor.execute

        def observe(sql, *args, **kwargs):
            if "CREATE TRIGGER" in sql:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT txid_current(), current_setting('lock_timeout')"
                    )
                    txid, timeout = cursor.fetchone()
                assert timeout == "500ms"
                attempts.append(txid)
                if len(attempts) == 1:
                    execute("DO $$ BEGIN RAISE lock_not_available; END $$")
            elif sql.lstrip().startswith("INSERT INTO accounts_authscoperevision"):
                backfills.append((len(attempts), connection.get_autocommit()))
            return execute(sql, *args, **kwargs)

        monkeypatch.setattr(editor, "execute", observe)
        # Reapply over the existing table and triggers after a simulated lock failure.
        migration.apply(ProjectState(), editor)

    assert len(set(attempts)) == len(module.TABLES) + 1
    assert backfills == [(len(module.TABLES) + 1, True)]


@pytest.fixture
def session(user):
    row = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS,
        last_used_at=timezone.now() - timedelta(minutes=2),
    )
    token = generate_encrypted_message({"id": str(row.pk), "user_id": str(user.pk)})

    def authenticate(method="GET", path="/simulate/run-tests/", **headers):
        clear_workspace_context()
        request = Request(
            APIRequestFactory().generic(
                method,
                path,
                HTTP_AUTHORIZATION=f"Bearer {token}",
                **headers,
            )
        )
        request.user, request.auth = APIKeyAuthentication().authenticate(request)
        return request

    yield row, authenticate
    clear_workspace_context()


def test_warm_request_uses_one_read_and_no_writes(session, user):
    row, authenticate = session
    before = row.last_used_at
    authenticate()
    row.refresh_from_db()
    assert row.last_used_at > before
    touched = row.last_used_at
    with CaptureQueriesContext(connection) as queries:
        assert authenticate().user.pk == user.pk
    assert len(queries) == 1
    assert queries[0]["sql"].lstrip().upper().startswith("SELECT")
    row.refresh_from_db()
    assert row.last_used_at == touched


def test_warm_scope_rechecks_2fa(
    session, user, organization, django_assert_num_queries
):
    _, authenticate = session
    authenticate()
    Organization.objects.filter(pk=organization.pk).update(require_2fa=True)
    with pytest.raises(PermissionDenied, match="2fa_required"):
        authenticate()

    device = UserTOTPDevice.objects.create(
        user=user, confirmed=True, secret_encrypted="synthetic-secret"
    )
    authenticate()
    with django_assert_num_queries(1):
        authenticate()
    UserTOTPDevice.objects.filter(pk=device.pk).update(confirmed=False)
    with pytest.raises(PermissionDenied, match="2fa_required"):
        authenticate()
    authenticate(path="/accounts/2fa/setup/")


@pytest.mark.parametrize(
    "waitlist_enabled,region,gated",
    [(True, "US", False), (False, "US", True), (True, "", True)],
    ids=["admitted", "switched_off", "self_hosted"],
)
def test_waitlist_adds_no_read_to_a_warm_request(
    session,
    organization,
    settings,
    monkeypatch,
    django_assert_num_queries,
    waitlist_enabled,
    region,
    gated,
):
    """The waitlist costs a read only for an organization that is waiting on it."""
    settings.LAUNCH_WAITLIST_ENABLED = waitlist_enabled
    settings.CLOUD_DEPLOYMENT = region
    # Plan limits have their own cache; only the sign-in reads are counted here.
    monkeypatch.setattr(
        "accounts.authentication._enforce_org_api_rate_limit", lambda *args: None
    )
    Organization.objects.filter(pk=organization.pk).update(waitlist_gated=gated)
    _, authenticate = session
    authenticate()
    with (
        patch("accounts.waitlist.gate.WaitlistSettings.load") as load,
        django_assert_num_queries(1),
    ):
        assert authenticate().organization == organization
    load.assert_not_called()


def test_warm_scope_preserves_rate_limit_response(session):
    _, authenticate = session
    authenticate()
    with patch("ee.usage.middleware.rate_limit.check_org_api_rate_limit") as check:
        check.return_value.retry_after = 15
        check.return_value.reason = "Rate limit exceeded"
        with pytest.raises(Throttled) as exc:
            authenticate()
        assert exc.value.wait == 15


def test_revoked_personal_key_cannot_reuse_warm_scope(session, user, workspace):
    _, authenticate = session
    key = OrgApiKey.no_workspace_objects.create(
        organization=user.organization, workspace=workspace, type="user", user=user
    )
    authenticate()
    headers = {"HTTP_X_API_KEY": key.api_key, "HTTP_X_SECRET_KEY": key.secret_key}

    def authenticate_key():
        clear_workspace_context()
        request = Request(APIRequestFactory().get("/simulate/run-tests/", **headers))
        return APIKeyAuthentication().authenticate(request)

    assert authenticate_key() == (user, None)
    OrgApiKey.no_workspace_objects.filter(pk=key.pk).update(enabled=False)
    with pytest.raises(AuthenticationFailed, match="disabled"):
        authenticate_key()


def test_read_only_scope_check_skips_cache_and_writes(session, user):
    row, _ = session
    token = generate_encrypted_message({"id": str(row.pk), "user_id": str(user.pk)})
    request = Request(APIRequestFactory().get("/"))
    with patch("accounts.authentication._AccessTokenCache.call") as cache:
        assert decode_token(token, touch=False, scope_request=request)[0] == user
        assert not hasattr(request, "_rest_scope_cache")
        before = row.last_used_at
        row.refresh_from_db()
        assert row.last_used_at == before

        row.last_used_at = timezone.now() - timedelta(days=365)
        row.save(update_fields=["last_used_at"])
        with pytest.raises(AuthenticationFailed, match="inactivity"):
            decode_token(token, touch=False, scope_request=request)
        row.refresh_from_db()
        assert row.is_active
        cache.assert_not_called()


def test_token_touch_resumes_after_sixty_seconds(session):
    row, authenticate = session
    now = timezone.now()
    for elapsed, expected in ((0, 0), (59, 0), (60, 60), (61, 60)):
        with patch(
            "accounts.authentication.timezone.now",
            return_value=now + timedelta(seconds=elapsed),
        ):
            authenticate()
        row.refresh_from_db()
        assert row.last_used_at == now + timedelta(seconds=expected)


def test_membership_queries_are_request_scoped(
    session, user, organization, django_assert_num_queries
):
    _, authenticate = session
    request = authenticate()
    with django_assert_num_queries(0):
        assert request.user.get_membership(organization).is_active
        assert request.user.can_access_organization(organization)
    OrganizationMembership.no_workspace_objects.filter(user=user).update(
        is_active=False
    )
    with pytest.raises(PermissionDenied):
        authenticate()


def test_warm_token_loses_organization_owner_level(
    session, user, organization, django_assert_num_queries
):
    _, authenticate = session
    authenticate()
    with django_assert_num_queries(1):
        assert authenticate().user.get_membership_level(organization) == Level.OWNER

    OrganizationMembership.no_workspace_objects.filter(
        user=user, organization=organization
    ).update(role=OrganizationRoles.MEMBER, level=Level.MEMBER)
    assert authenticate().user.get_membership_level(organization) == Level.MEMBER


def test_warm_token_refuses_deleted_organization(
    session, user, django_assert_num_queries
):
    _, authenticate = session
    other = Organization.objects.create(name="Invited organization")
    membership = OrganizationMembership.no_workspace_objects.create(
        user=user, organization=other, role=OrganizationRoles.MEMBER, level=Level.MEMBER
    )
    select = {"path": "/accounts/user-info/", "HTTP_X_ORGANIZATION_ID": str(other.pk)}
    authenticate(**select)
    with django_assert_num_queries(1):
        assert authenticate(**select).organization == other

    # Bypass the membership signal that would otherwise evict Redis.
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "DELETE FROM accounts_organization_membership WHERE id = %s",
            [membership.pk],
        )
        other.delete()
    with pytest.raises(PermissionDenied, match="Access denied to this organization"):
        authenticate(**select)


def test_bulk_revoked_warm_token_is_refused(session, django_assert_num_queries):
    row, authenticate = session
    authenticate()
    with django_assert_num_queries(1):
        authenticate()
    AuthToken.objects.filter(pk=row.pk).update(is_active=False)
    with pytest.raises(AuthenticationFailed):
        authenticate()


@pytest.mark.parametrize("change", ["expired", "user_deactivated"])
def test_warm_token_still_checks_liveness(session, user, change):
    row, authenticate = session
    authenticate()
    if change == "expired":
        AuthToken.objects.filter(pk=row.pk).update(
            last_used_at=timezone.now() - timedelta(days=3)
        )
    else:
        user.is_active = False
        user.save(update_fields=["is_active"])
    with pytest.raises(AuthenticationFailed):
        authenticate()


def test_workspace_role_and_removal_take_effect(session, user, workspace):
    _, authenticate = session
    OrganizationMembership.no_workspace_objects.filter(user=user).update(
        role=OrganizationRoles.MEMBER, level=Level.MEMBER
    )
    seats = WorkspaceMembership.no_workspace_objects.filter(
        user=user, workspace=workspace
    )
    seats.update(role=OrganizationRoles.WORKSPACE_MEMBER, level=Level.WORKSPACE_MEMBER)
    select = {"HTTP_X_WORKSPACE_ID": str(workspace.pk)}
    assert authenticate("POST", **select).workspace == workspace
    seats.update(role=OrganizationRoles.WORKSPACE_VIEWER, level=Level.WORKSPACE_VIEWER)
    with pytest.raises(PermissionDenied):
        authenticate("POST", **select)
    assert authenticate(**select).workspace == workspace
    seats.update(is_active=False)
    with pytest.raises(PermissionDenied):
        authenticate(**select)


def test_bulk_deleted_workspace_seat_is_refused_without_model_signals(
    session, user, workspace, django_assert_num_queries
):
    _, authenticate = session
    OrganizationMembership.no_workspace_objects.filter(user=user).update(
        role=OrganizationRoles.MEMBER, level=Level.MEMBER
    )
    select = {"HTTP_X_WORKSPACE_ID": str(workspace.pk)}
    authenticate(**select)
    with django_assert_num_queries(1):
        assert authenticate(**select).workspace.pk == workspace.pk

    with connection.cursor() as cursor:
        cursor.execute(
            "DELETE FROM accounts_workspacemembership WHERE user_id = %s AND workspace_id = %s",
            [user.pk, workspace.pk],
        )
    with pytest.raises(PermissionDenied):
        authenticate(**select)


def test_preference_change_replaces_cached_default(session, workspace, user):
    _, authenticate = session
    assert authenticate().workspace.pk == workspace.pk
    other = Workspace.no_workspace_objects.create(
        name="Another workspace", organization=workspace.organization
    )
    type(user).objects.filter(pk=user.pk).update(
        config={"currentWorkspaceId": str(other.pk)}
    )
    assert authenticate().workspace.pk == other.pk


def test_warm_request_checks_scope_selectors_and_workspace_state(session, workspace):
    _, authenticate = session
    assert authenticate().workspace == workspace
    other_org = Organization.objects.create(name="Other organization")
    other_ws = Workspace.no_workspace_objects.create(
        name="Other workspace", organization=other_org
    )
    for headers in (
        {"HTTP_X_ORGANIZATION_ID": str(other_org.pk)},
        {"HTTP_X_WORKSPACE_ID": str(other_ws.pk)},
    ):
        with pytest.raises(PermissionDenied):
            authenticate(**headers)
    Workspace.no_workspace_objects.filter(pk=workspace.pk).update(deleted=True)
    with pytest.raises(PermissionDenied):
        authenticate(HTTP_X_WORKSPACE_ID=str(workspace.pk))
