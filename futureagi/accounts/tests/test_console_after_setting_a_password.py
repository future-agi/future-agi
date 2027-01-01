"""Every session opens the Console; one that typed a password in the same request says when."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework.test import APIClient

from accounts.models.auth_token import AuthToken
from accounts.models.organization_invite import OrganizationInvite
from accounts.models.user import User
from accounts.models.workspace import Workspace
from accounts.omega_session import AUDIENCE, HostAssertionSigner
from accounts.services.token_service import issue_tokens
from accounts.tests.omega_test_support import (
    claims_of,
    ephemeral_signer,
    install_rollout,
)
from accounts.utils import build_invite_accept_link
from tfc.constants.levels import Level

pytestmark = [pytest.mark.django_db, pytest.mark.integration, pytest.mark.api]

OLD = "testpassword123"
NEW = "Fresh-pass-2026!"


@pytest.fixture(autouse=True)
def console(monkeypatch):
    install_rollout(monkeypatch)
    with patch.object(
        HostAssertionSigner, "from_environment", return_value=ephemeral_signer()
    ):
        yield


@pytest.fixture
def nothing_leaves():
    with (
        patch("accounts.views.signup.email_helper"),
        patch("accounts.utils.process_post_registration"),
        patch("accounts.utils.track_mixpanel_event"),
        patch("accounts.utils.mixpanel_tracker"),
        patch("accounts.views.signup.schedule_invite_acceptance_reporting"),
    ):
        yield


def _open_console(access, workspace):
    return APIClient().post(
        "/accounts/omega/session-exchange/",
        {"audience": AUDIENCE},
        format="json",
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.pk),
    )


def _assert_opens(access, workspace, person):
    answer = _open_console(access, workspace)
    assert answer.status_code == 200, answer.content
    claims = claims_of(answer.json()["accessToken"])
    assert claims["sub"] == str(person.pk)
    assert timezone.now().timestamp() - claims["auth_time"] < 60


def _assert_opens_without_a_check(access, workspace):
    answer = _open_console(access, workspace)
    assert answer.status_code == 200, answer.content
    assert "auth_time" not in claims_of(answer.json()["accessToken"])


def _change_password(access, current):
    return APIClient().post(
        "/accounts/change-password/",
        {"current_password": current, "new_password": NEW, "repeat_password": NEW},
        format="json",
        HTTP_AUTHORIZATION=f"Bearer {access}",
    )


def test_after_a_password_change(user, workspace):
    before = issue_tokens(user)["access"]
    _assert_opens_without_a_check(before, workspace)

    answer = _change_password(before, OLD)

    assert answer.status_code == 200, answer.content
    _assert_opens(answer.json()["result"]["access"], workspace, user)


def test_a_wrong_current_password_marks_nothing(user, workspace):
    before = issue_tokens(user)["access"]
    assert _change_password(before, "not-the-password").status_code == 400
    _assert_opens_without_a_check(before, workspace)


def _sign_up(**fields):
    with patch("accounts.views.signup.is_oss", return_value=True):
        answer = APIClient().post(
            "/accounts/signup/",
            {"email": "first-owner@futureagi.com", "full_name": "First", **fields},
            format="json",
        )
    assert answer.status_code == 200, answer.content
    person = User.objects.get(email="first-owner@futureagi.com")
    workspace = Workspace.objects.get(organization=person.organization)
    return answer.json()["result"]["access"], workspace, person


@pytest.mark.usefixtures("nothing_leaves")
def test_after_the_first_sign_up():
    _assert_opens(*_sign_up(password=NEW))


@pytest.mark.usefixtures("nothing_leaves")
def test_a_sign_up_without_a_password_marks_nothing():
    access, workspace, person = _sign_up()
    assert not person.has_usable_password()
    _assert_opens_without_a_check(access, workspace)


@pytest.fixture
def invited(organization, workspace, user):
    person = User.objects.create(
        email="invited@console.example.com",
        name="Invited",
        organization=organization,
        invited_by=user,
        is_active=False,
    )
    person.set_unusable_password()
    person.save(update_fields=["password"])
    offer = OrganizationInvite.objects.create(
        organization=organization,
        target_email=person.email,
        level=Level.MEMBER,
        workspace_access=[
            {"workspace_id": str(workspace.id), "level": Level.WORKSPACE_MEMBER}
        ],
        invited_by=user,
    )
    return person, offer


def _accept(person, offer, **headers):
    token = build_invite_accept_link(person, offer=offer).rsplit("/", 1)[1]
    uid = urlsafe_base64_encode(force_bytes(person.pk))
    return APIClient().post(
        f"/accounts/accept-invitation/{uid}/{token}/",
        {"new_password": NEW, "repeat_password": NEW},
        format="json",
        **headers,
    )


@pytest.mark.usefixtures("nothing_leaves")
def test_after_an_accepted_invitation(invited, workspace):
    person, offer = invited
    answer = _accept(person, offer)
    assert answer.status_code == 200, answer.content
    _assert_opens(answer.json()["access"], workspace, person)


@pytest.mark.usefixtures("nothing_leaves")
def test_an_invitee_already_in_use_typed_no_password(invited, workspace):
    """The link leaves the password of such an account as it is."""
    person, offer = invited
    person.set_password(OLD)
    person.is_active = True
    person.save()
    access = issue_tokens(person)["access"]
    AuthToken.objects.filter(user=person).update(interactive_auth_at=None)
    person.refresh_from_db()

    answer = _accept(person, offer, HTTP_AUTHORIZATION=f"Bearer {access}")

    assert answer.status_code == 200, answer.content
    person.refresh_from_db()
    assert person.check_password(OLD)
    _assert_opens_without_a_check(answer.json()["access"], workspace)
