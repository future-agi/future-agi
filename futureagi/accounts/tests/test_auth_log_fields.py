"""Sign-in and invite log lines name accounts by id, never by address or IP.

Login, 2FA and invite delivery log the account id (or "unknown account") and
the outcome. Mail failures log the failure class only, because mail errors
often repeat the recipient address.
"""

from unittest.mock import patch

import pyotp
import pytest
from django.core.cache import cache
from django.db import OperationalError
from rest_framework import status
from structlog.testing import capture_logs

from accounts.models import User
from accounts.models.organization_invite import InviteStatus, OrganizationInvite
from accounts.services.totp_service import confirm_totp_device, create_totp_device
from accounts.utils import send_invite_email
from tfc.constants.levels import Level

PASSWORD = "testpassword123"
CLIENT_IP = "203.0.113.7"
INVITEE = "invitee-logcheck@example.com"
LOGIN_URL = "/accounts/token/"
VERIFY_TOTP_URL = "/accounts/2fa/verify/totp/"
INVITE_URL = "/accounts/organization/invite/"
BULK_RESEND_URL = "/accounts/resend-invitation-emails/"
WORKSPACES_URL = "/accounts/workspaces/"
USER_RESEND_URL = "/accounts/user/resend-invite/"
WORKSPACE_MEMBER = "workspace_member"
SYNTHETIC_PASSWORD = "Synthetic-Pass-7q!"
INVITE_FAILED = "Could not send the invitation."


@pytest.fixture(autouse=True)
def clear_cache():
    cache.clear()
    yield
    cache.clear()


def _login(api_client, email, password=PASSWORD):
    return api_client.post(
        LOGIN_URL,
        {"email": email, "password": password},
        format="json",
        REMOTE_ADDR=CLIENT_IP,
    )


def _account(organization, email, is_active=True, invited_by=None):
    from tfc.constants.roles import OrganizationRoles

    return User.objects.create_user(
        email=email,
        password=PASSWORD,
        name="Log Check",
        organization=organization,
        organization_role=OrganizationRoles.MEMBER,
        is_active=is_active,
        invited_by=invited_by,
    )


def _invitee(organization, inviter):
    """An invited account still waiting on its first activation."""
    return _account(organization, INVITEE, is_active=False, invited_by=inviter)


def _events(logs, name):
    return [event for event in logs if event["event"] == name]


def _assert_no_address_or_ip(logs, email):
    rendered = str(logs)
    assert email not in rendered
    assert CLIENT_IP not in rendered


@pytest.mark.integration
@pytest.mark.api
class TestLoginLogFields:
    def test_successful_login_lines_carry_no_address_or_ip(self, api_client, user):
        with capture_logs() as logs:
            response = _login(api_client, user.email)

        assert response.status_code == status.HTTP_200_OK
        _assert_no_address_or_ip(logs, user.email)

    def test_wrong_password_lines_carry_no_address_or_ip(self, api_client, user):
        with capture_logs() as logs:
            response = _login(api_client, user.email, password="wrong-password")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        _assert_no_address_or_ip(logs, user.email)

    def test_deactivated_account_line_names_the_account_id(
        self, api_client, organization
    ):
        account = _account(organization, "deactivated-logcheck@example.com", False)
        with capture_logs() as logs:
            response = _login(api_client, account.email)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert _events(logs, "login_deactivated_user") == [
            {
                "event": "login_deactivated_user",
                "user_id": str(account.id),
                "log_level": "warning",
            }
        ]
        _assert_no_address_or_ip(logs, account.email)

    def test_config_save_failure_line_names_the_account_id(self, api_client, user):
        def fail_remember_me(**changes):
            if "remember_me" in changes:
                raise RuntimeError("config store unavailable")

        with (
            patch.object(User, "update_config", side_effect=fail_remember_me),
            capture_logs() as logs,
        ):
            _login(api_client, user.email)

        failed = _events(logs, "login_config_save_failed")
        assert len(failed) == 1
        assert failed[0]["user_id"] == str(user.id)
        assert "email" not in failed[0]
        _assert_no_address_or_ip(logs, user.email)

    def test_infrastructure_line_has_no_address(self, api_client, user):
        with (
            patch(
                "accounts.views.user.User.objects.select_related",
                side_effect=OperationalError("connection to server failed"),
            ),
            capture_logs() as logs,
        ):
            response = _login(api_client, user.email)

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        failed = _events(logs, "login_infrastructure_unavailable")
        assert len(failed) == 1
        assert failed[0]["user_id"] == "unknown account"
        assert failed[0]["error_type"] == "OperationalError"
        assert "email" not in failed[0]
        _assert_no_address_or_ip(logs, user.email)

    def test_unexpected_error_line_has_no_address_or_ip(self, api_client, user):
        with (
            patch(
                "accounts.views.user.check_password",
                side_effect=RuntimeError("unexpected failure"),
            ),
            capture_logs() as logs,
        ):
            response = _login(api_client, user.email)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        failed = _events(logs, "login_unexpected_error")
        assert len(failed) == 1
        assert failed[0]["user_id"] == str(user.id)
        assert "email" not in failed[0]
        assert "client_ip" not in failed[0]
        _assert_no_address_or_ip(logs, user.email)

    def test_two_factor_lines_carry_no_address_or_ip(self, api_client, user):
        _device, _uri, secret = create_totp_device(user)
        confirm_totp_device(user, pyotp.TOTP(secret).now())

        def verify(code):
            return api_client.post(
                VERIFY_TOTP_URL,
                {"challenge_token": challenge_token, "code": code},
                format="json",
                REMOTE_ADDR=CLIENT_IP,
            )

        with capture_logs() as logs:
            challenge = _login(api_client, user.email)
            assert challenge.status_code == status.HTTP_200_OK
            assert challenge.json()["requires_two_factor"] is True
            challenge_token = challenge.json()["challenge_token"]
            wrong = verify("000000")
            right = verify(pyotp.TOTP(secret).now())

        assert wrong.status_code == status.HTTP_400_BAD_REQUEST
        assert right.status_code == status.HTTP_200_OK
        _assert_no_address_or_ip(logs, user.email)


@pytest.mark.integration
@pytest.mark.django_db
class TestInviteLogFields:
    def test_skip_without_account_logs_no_address(self, user, organization):
        with capture_logs() as logs:
            send_invite_email(INVITEE, organization, user)

        assert _events(logs, "invite_email_skipped_no_user") == [
            {
                "event": "invite_email_skipped_no_user",
                "user_id": "unknown account",
                "organization_id": str(organization.id),
                "log_level": "info",
            }
        ]
        assert INVITEE not in str(logs)

    def test_delivery_failure_logs_the_class_only(
        self, user, organization, django_capture_on_commit_callbacks
    ):
        invitee = _invitee(organization, user)
        with (
            patch(
                "accounts.utils.email_helper",
                side_effect=RuntimeError(f"550 recipient {INVITEE} refused"),
            ),
            capture_logs() as logs,
            django_capture_on_commit_callbacks(execute=True),
        ):
            send_invite_email(INVITEE, organization, user)

        # Exact match: no address, no exception text and no traceback.
        assert _events(logs, "invite_email_failed") == [
            {
                "event": "invite_email_failed",
                "user_id": str(invitee.id),
                "organization_id": str(organization.id),
                "error_type": "RuntimeError",
                "log_level": "error",
            }
        ]
        assert INVITEE not in str(logs)

    @pytest.mark.api
    def test_org_invite_failure_logs_the_class_only(self, auth_client):
        with (
            patch(
                "accounts.views.rbac_views.send_invite_email",
                side_effect=RuntimeError(f"550 recipient {INVITEE} refused"),
            ),
            capture_logs() as logs,
        ):
            response = auth_client.post(
                INVITE_URL,
                {"emails": [INVITEE], "org_level": Level.MEMBER},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["invited"] == []
        assert INVITEE not in response.content.decode()
        failed = _events(logs, "invite_unexpected_error")
        assert len(failed) == 1
        assert failed[0]["error_type"] == "RuntimeError"
        assert "email" not in failed[0]
        assert not failed[0].get("exc_info")
        assert INVITEE not in str(failed)

    @pytest.mark.api
    def test_bulk_resend_lines_name_the_account_id(
        self, auth_client, user, organization
    ):
        invitee = _invitee(organization, user)
        with (
            patch(
                "accounts.views.signup.email_helper",
                side_effect=RuntimeError(f"550 recipient {INVITEE} refused"),
            ),
            capture_logs() as logs,
        ):
            response = auth_client.post(
                BULK_RESEND_URL, {"user_ids": [str(invitee.id)]}, format="json"
            )

        assert response.status_code == status.HTTP_200_OK
        assert _events(logs, "invite_email_resending") == [
            {
                "event": "invite_email_resending",
                "user_id": str(invitee.id),
                "log_level": "info",
            }
        ]
        assert _events(logs, "invite_email_resend_failed") == [
            {
                "event": "invite_email_resend_failed",
                "user_id": str(invitee.id),
                "error_type": "RuntimeError",
                "log_level": "error",
            }
        ]
        assert INVITEE not in str(logs)


def _quoting_mail_failure(sent):
    """A mail error that quotes the message: the new password and the link."""

    def fail(_subject, _template, context, recipients):
        sent.update(context)
        link = f"/accounts/accept-invitation/{context['uid']}/{context['token']}/"
        raise RuntimeError(
            f"550 {recipients[0]} refused: password={context['password']} {link}"
        )

    return fail


def _assert_no_credential(response, sent):
    # The mail helper was reached with the generated password and link token.
    assert sent["password"] == SYNTHETIC_PASSWORD
    assert sent["token"]
    body = response.content.decode()
    assert SYNTHETIC_PASSWORD not in body
    assert sent["token"] not in body
    assert "refused" not in body


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestInviteMailFailureResponses:
    """A failed invitation email is answered with fixed text per address."""

    def test_workspace_create_answers_with_fixed_text(
        self, auth_client, django_capture_on_commit_callbacks
    ):
        sent: dict = {}
        with (
            patch(
                "accounts.views.workspace.generate_password",
                return_value=SYNTHETIC_PASSWORD,
            ),
            patch(
                "accounts.views.workspace.email_helper",
                side_effect=_quoting_mail_failure(sent),
            ),
            capture_logs() as logs,
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = auth_client.post(
                WORKSPACES_URL,
                {
                    "name": "Mail Failure Space",
                    "emails": [INVITEE],
                    "role": WORKSPACE_MEMBER,
                },
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED
        _assert_no_credential(response, sent)
        failed = _events(logs, "workspace_new_member_email_failed")
        assert len(failed) == 1
        assert failed[0]["error_type"] == "RuntimeError"
        assert SYNTHETIC_PASSWORD not in str(logs)
        assert sent["token"] not in str(logs)
        assert INVITEE not in str(logs)

    def test_workspace_member_add_answers_with_fixed_text(
        self, auth_client, workspace, django_capture_on_commit_callbacks
    ):
        sent: dict = {}
        with (
            patch(
                "accounts.views.workspace.generate_password",
                return_value=SYNTHETIC_PASSWORD,
            ),
            patch(
                "accounts.views.workspace.email_helper",
                side_effect=_quoting_mail_failure(sent),
            ),
            capture_logs() as logs,
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = auth_client.post(
                f"{WORKSPACES_URL}{workspace.id}/members/",
                {"users": [{"email": INVITEE, "role": WORKSPACE_MEMBER}]},
                format="json",
            )

        assert response.status_code == status.HTTP_201_CREATED
        _assert_no_credential(response, sent)
        failed = _events(logs, "workspace_member_email_failed")
        assert len(failed) == 1
        assert failed[0]["error_type"] == "RuntimeError"
        assert SYNTHETIC_PASSWORD not in str(logs)
        assert sent["token"] not in str(logs)
        assert INVITEE not in str(logs)

    def test_user_resend_answers_with_fixed_text(self, auth_client, user, organization):
        invitee = _invitee(organization, user)
        OrganizationInvite.objects.create(
            organization=organization,
            target_email=INVITEE,
            level=Level.MEMBER,
            invited_by=user,
            status=InviteStatus.PENDING,
        )
        sent: dict = {}
        with (
            patch(
                "accounts.views.workspace_management.generate_password",
                return_value=SYNTHETIC_PASSWORD,
            ),
            patch(
                "accounts.views.workspace_management.email_helper",
                side_effect=_quoting_mail_failure(sent),
            ),
            capture_logs() as logs,
        ):
            response = auth_client.post(
                USER_RESEND_URL, {"user_id": str(invitee.id)}, format="json"
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Failed to send email" in response.content.decode()
        _assert_no_credential(response, sent)
        assert _events(logs, "invite_resend_email_failed") == [
            {
                "event": "invite_resend_email_failed",
                "user_id": str(invitee.id),
                "error_type": "RuntimeError",
                "log_level": "error",
            }
        ]
