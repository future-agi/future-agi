"""Who may start a support (SOS) session, who may be entered, and the hand-off."""

import json
import uuid
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib import admin
from django.contrib.auth.models import Group
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.exceptions import PermissionDenied
from django.test import RequestFactory
from rest_framework import status

from accounts.admin import SOSLoginProxy, has_sos_access
from accounts.models.audit_log import AuditAction, AuditLog
from accounts.models.auth_token import AuthToken
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.services.sos_service import (
    SOS_OPERATORS_GROUP,
    SosTargetRefused,
    start_sos_session,
)

CHANGELIST_URL = "/admin/accounts/sosloginproxy/"
COPY_LINK_URL = "/admin/accounts/sosloginproxy/copy-link/"
EXCHANGE_URL = "/accounts/sos/exchange/"


@pytest.fixture
def sos_admin():
    return admin.site._registry[SOSLoginProxy]


@pytest.fixture(autouse=True)
def app_url(settings):
    settings.APP_URL = "app.futureagi.com"
    settings.APP_BASE_URL = "https://app.futureagi.com"


def _make_user(organization, label, **flags):
    return User.objects.create(
        email=f"{label}-{uuid.uuid4().hex[:8]}@futureagi.com",
        name=label.title(),
        organization=organization,
        is_active=True,
        **flags,
    )


@pytest.fixture
def plain_staff(db, organization):
    return _make_user(organization, "staff", is_staff=True)


@pytest.fixture
def operator(db, organization):
    user = _make_user(organization, "operator", is_staff=True)
    user.groups.add(Group.objects.get_or_create(name=SOS_OPERATORS_GROUP)[0])
    return user


def _request(rf_method, url, user, data=None):
    request = rf_method(url, data) if data is not None else rf_method(url)
    request.user = user
    request.session = {}
    request._messages = FallbackStorage(request)
    return request


def _copy_link(sos_admin, operator, target):
    request = _request(
        RequestFactory().post, COPY_LINK_URL, operator, {"user_id": str(target.id)}
    )
    return sos_admin.copy_sos_link_view(request)


def _code(url):
    return parse_qs(urlsplit(url).fragment)["code"][0]


def _moved_member(first_org, *, joined_another=True):
    """A user created in ``first_org`` and then removed from it.

    Removal deactivates the membership and leaves ``User.organization`` as is.
    With ``joined_another`` the user had joined a second organization first.
    """
    target = _make_user(first_org, "moved")
    OrganizationMembership.no_workspace_objects.create(
        user=target, organization=first_org, is_active=False
    )
    second_org = None
    if joined_another:
        second_org = Organization.objects.create(name=f"Org {uuid.uuid4().hex[:6]}")
        OrganizationMembership.no_workspace_objects.create(
            user=target, organization=second_org, is_active=True
        )
    return target, second_org


@pytest.mark.django_db
class TestWhoMayStartASession:
    def test_staff_status_alone_is_not_enough(self, sos_admin, plain_staff, user):
        assert has_sos_access(plain_staff) is False
        request = _request(RequestFactory().get, CHANGELIST_URL, plain_staff)
        with pytest.raises(PermissionDenied):
            sos_admin.sos_login_view(request)

        response = _copy_link(sos_admin, plain_staff, user)

        assert response.status_code == 403
        assert AuthToken.objects.filter(user=user).count() == 0

    def test_a_member_of_the_operators_group_may(self, operator):
        assert has_sos_access(operator) is True


@pytest.mark.django_db
class TestWhoMayBeEntered:
    @pytest.mark.parametrize(
        "flags",
        [{"is_staff": True}, {"is_staff": False, "is_superuser": True}],
        ids=["staff", "superuser"],
    )
    def test_staff_and_superuser_accounts_are_refused(
        self, sos_admin, operator, organization, flags
    ):
        target = _make_user(organization, "target", **flags)

        response = _copy_link(sos_admin, operator, target)

        assert response.status_code == 400
        assert "staff" in json.loads(response.content)["error"]
        assert AuthToken.objects.filter(user=target).count() == 0
        assert not AuditLog.objects.filter(target_id=target.id).exists()

    def test_direct_callers_are_refused_too(self, organization):
        target = _make_user(organization, "target", is_staff=True)

        with pytest.raises(SosTargetRefused):
            start_sos_session(target, source="test")

        assert AuthToken.objects.filter(user=target).count() == 0

    def test_a_user_removed_from_every_organization_is_refused(
        self, sos_admin, operator, organization
    ):
        target, _ = _moved_member(organization, joined_another=False)

        response = _copy_link(sos_admin, operator, target)

        assert response.status_code == 400
        assert "organization" in json.loads(response.content)["error"]
        assert AuthToken.objects.filter(user=target).count() == 0
        assert not AuditLog.objects.filter(target_id=target.id).exists()


@pytest.mark.django_db
class TestEveryHandOffIsRecorded:
    def test_a_hand_off_writes_an_audit_row(self, sos_admin, operator, user):
        response = _copy_link(sos_admin, operator, user)

        assert response.status_code == 200
        row = AuditLog.objects.get(
            action=AuditAction.SOS_LOGIN_STARTED, target_id=user.id
        )
        assert row.actor_id == operator.id
        assert row.organization_id == user.organization_id
        assert row.metadata == {"source": "django_admin_copy_link"}
        assert row.created_at is not None

    def test_the_row_names_the_organization_the_user_now_belongs_to(
        self, sos_admin, operator, organization
    ):
        target, current_org = _moved_member(organization)

        response = _copy_link(sos_admin, operator, target)

        assert response.status_code == 200
        row = AuditLog.objects.get(
            action=AuditAction.SOS_LOGIN_STARTED, target_id=target.id
        )
        target.refresh_from_db()
        assert target.organization_id == organization.id
        assert row.organization_id == current_org.id

    def test_an_account_with_no_memberships_uses_its_organization_link(
        self, sos_admin, operator, organization
    ):
        target = _make_user(organization, "legacy")

        response = _copy_link(sos_admin, operator, target)

        assert response.status_code == 200
        row = AuditLog.objects.get(
            action=AuditAction.SOS_LOGIN_STARTED, target_id=target.id
        )
        assert row.organization_id == organization.id

    def test_no_tokens_are_minted_when_the_record_cannot_be_written(self, user):
        with (
            patch.object(AuditLog.objects, "create", side_effect=RuntimeError),
            pytest.raises(RuntimeError),
        ):
            start_sos_session(user, source="test")

        assert AuthToken.objects.filter(user=user).count() == 0


@pytest.mark.django_db
class TestTheHandOffCarriesNoToken:
    def test_the_url_carries_only_a_code_in_its_fragment(
        self, sos_admin, operator, user
    ):
        url = json.loads(_copy_link(sos_admin, operator, user).content)["url"]

        parts = urlsplit(url)
        assert parts.path == "/sos"
        assert parts.query == ""
        assert set(parse_qs(parts.fragment)) == {"code"}
        assert "access" not in url
        assert "refresh" not in url

    def test_the_code_is_exchanged_for_the_tokens_once(
        self, sos_admin, operator, user, api_client
    ):
        code = _code(json.loads(_copy_link(sos_admin, operator, user).content)["url"])

        first = api_client.post(EXCHANGE_URL, {"code": code}, format="json")
        second = api_client.post(EXCHANGE_URL, {"code": code}, format="json")

        assert first.status_code == status.HTTP_200_OK, first.content
        assert set(first.json()) >= {"access", "refresh"}
        assert second.status_code == status.HTTP_400_BAD_REQUEST
        assert "access" not in second.json()

    def test_an_unknown_code_gets_nothing(self, api_client):
        response = api_client.post(
            EXCHANGE_URL, {"code": "not-a-real-code"}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "access" not in response.json()
