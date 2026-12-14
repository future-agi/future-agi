from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from accounts.authentication import APIKeyAuthentication, generate_encrypted_message
from accounts.models.auth_token import AuthToken, AuthTokenType
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def session(user):
    row = AuthToken.objects.create(
        user=user,
        auth_type=AuthTokenType.ACCESS,
        last_used_at=timezone.now() - timedelta(minutes=2),
    )
    token = generate_encrypted_message({"id": str(row.pk), "user_id": str(user.pk)})

    def authenticate(method="GET", **headers):
        clear_workspace_context()
        request = Request(
            APIRequestFactory().generic(
                method,
                "/simulate/run-tests/",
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
