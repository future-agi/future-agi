"""Credential and profile operations use the current persisted account."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from django.db import close_old_connections
from rest_framework.test import APIClient

from accounts.models import Organization, User
from accounts.models.auth_token import SOS_ORIGIN, AuthToken, AuthTokenType
from accounts.models.organization_membership import OrganizationMembership
from accounts.serializers.user import UserSignupSerializer
from accounts.services.sos_service import start_sos_session
from accounts.services.token_service import CredentialStateChanged, issue_tokens
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

pytestmark = pytest.mark.django_db


def test_signup_policy_receives_the_candidate_name(settings):
    settings.AUTH_PASSWORD_VALIDATORS = [
        {
            "NAME": (
                "django.contrib.auth.password_validation."
                "UserAttributeSimilarityValidator"
            ),
            "OPTIONS": {"user_attributes": ["name"]},
        }
    ]
    fields = {
        "full_name": "ExampleAccountName",
        "email": "signup@example.test",
        "company_name": "",
        "password": "ExampleAccountName",
    }
    denied = UserSignupSerializer(data=fields)
    assert not denied.is_valid()
    assert "password" in denied.errors
    allowed = UserSignupSerializer(data={**fields, "password": "Orchid-Forest-951!"})
    assert allowed.is_valid(), allowed.errors


@pytest.mark.parametrize("support", [False, True])
@pytest.mark.parametrize("change", ["new_password", "inactive"])
def test_pair_issuance_rechecks_the_snapshot(user, support, change):
    issue_tokens(user)
    if change == "new_password":
        current = User.objects.get(pk=user.pk)
        current.set_password("Updated-Passphrase-951!")
        current.save(update_fields=["password"])
    else:
        User.objects.filter(pk=user.pk).update(is_active=False)

    with pytest.raises(CredentialStateChanged):
        if support:
            start_sos_session(user, source="test")
        else:
            issue_tokens(user)
    rows = AuthToken.objects.filter(user=user)
    assert rows.count() == 2
    assert rows.filter(is_active=True, auth_type=AuthTokenType.REFRESH).count() == 1


def test_refresh_uses_current_user_even_with_warm_cache(
    api_client, user, django_capture_on_commit_callbacks, monkeypatch
):
    monkeypatch.setattr("accounts.views.user.verify_recaptcha", lambda *a, **kw: True)
    with django_capture_on_commit_callbacks(execute=True):
        pair = issue_tokens(user)
    User.objects.filter(pk=user.pk).update(is_active=False)
    response = api_client.post(
        "/accounts/token/refresh/", {"refresh": pair["refresh"]}, format="json"
    )
    assert response.status_code == 400
    assert "User is inactive or not found." in str(response.json())
    access_rows = AuthToken.objects.filter(user=user, auth_type=AuthTokenType.ACCESS)
    assert access_rows.count() == 1


@pytest.mark.django_db(transaction=True)
def test_two_ordinary_issuers_leave_one_refresh(user):
    start = Barrier(2)

    def mint(_):
        close_old_connections()
        try:
            snapshot = User.objects.get(pk=user.pk)
            start.wait(timeout=10)
            return issue_tokens(snapshot)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        pairs = list(pool.map(mint, range(2)))
    assert pairs[0] != pairs[1]
    rows = AuthToken.objects.filter(user=user, is_active=True)
    assert rows.filter(auth_type=AuthTokenType.REFRESH).count() == 1
    assert rows.filter(auth_type=AuthTokenType.ACCESS).count() == 2
    start_sos_session(user, source="test")
    # A support session adds one access row and no refresh row, and leaves the
    # user's own refresh row alone.
    assert rows.filter(auth_type=AuthTokenType.REFRESH).count() == 1
    assert (
        rows.filter(auth_type=AuthTokenType.ACCESS, auth_origin=SOS_ORIGIN).count() == 1
    )


def _session(user):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION="Bearer " + issue_tokens(user)["access"])
    return client


def _read(client, path):
    response = client.get("/accounts/" + path + "/")
    assert response.status_code == 200, response.content
    return response.json()


def _assert_setup_only(client, user):
    profile = _read(client, "user-info")
    assert profile["email"] == user.email
    assert profile["organization"] is None
    assert profile["organization_role"] is None
    assert profile["default_workspace_id"] is None
    assert profile["requires_org_setup"]
    assert not profile["get_started_completed"]
    assert _read(client, "organizations/current")["result"]["organization"] is None
    checks = _read(client, "first-checks")["result"]
    names = ("keys", "dataset", "evaluation", "experiment", "observe", "invite")
    assert checks == dict.fromkeys(names, False)


def test_first_account_without_membership_can_read_setup():
    user = User.objects.create_user(email="setup@example.test", name="Setup")
    _assert_setup_only(_session(user), user)


def test_removed_invited_user_gets_setup_then_current_alternate_profile(user):
    inviter = User.objects.create_user(email="inviter@example.test", name="Inviter")
    user.invited_by = inviter
    user.save(update_fields=["invited_by"])
    client = _session(user)
    assert _read(client, "user-info")["get_started_completed"]
    assert all(_read(client, "first-checks")["result"].values())
    memberships = OrganizationMembership.no_workspace_objects
    memberships.filter(user=user).update(is_active=False)
    _assert_setup_only(client, user)

    alternate = Organization.objects.create(name="Current organization")
    memberships.create(
        user=user,
        organization=alternate,
        role=OrganizationRoles.MEMBER,
        level=Level.MEMBER,
        is_active=True,
    )
    profile = _read(client, "user-info")
    assert profile["organization"]["id"] == str(alternate.pk)
    assert profile["organization_role"] == OrganizationRoles.MEMBER
    assert user.organization.name not in str(profile["organization"])
