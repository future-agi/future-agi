"""Unit tests for self-hosted public signup enforcement, rate limiting, and non-enumeration."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory

from accounts.views.signup import _signup_rate_limit_enabled, user_signup

factory = APIRequestFactory()


def _signup_request(email="newuser@example.com", password="StrongPassword1!"):
    return factory.post(
        "/accounts/signup/",
        {
            "email": email,
            "full_name": "Test User",
            "company_name": "Acme",
            "password": password,
            "recaptcha_response": "",
        },
        format="json",
    )


@pytest.mark.unit
def test_oss_signup_closed_after_first_owner_exists():
    user_qs = MagicMock()
    user_qs.exists.return_value = True

    with (
        patch.dict("os.environ", {"ENV_TYPE": "production"}, clear=False),
        patch("accounts.views.signup.is_oss", return_value=True),
        patch("accounts.views.signup.verify_recaptcha", return_value=True),
        patch("accounts.views.signup.User.objects.using", return_value=user_qs),
        patch("accounts.views.signup.first_signup") as first_signup,
    ):
        response = user_signup(_signup_request())

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.data["result"]["error_code"] == "SIGNUP_CLOSED"
    first_signup.assert_not_called()
    # Must fail closed before any per-email lookup (prevents account enumeration).
    user_qs.filter.assert_not_called()


@pytest.mark.unit
def test_oss_signup_rate_limit_enforced_in_production_and_skipped_in_local_or_test(
    monkeypatch,
):
    with patch("accounts.views.signup.is_oss", return_value=True):
        monkeypatch.setenv("ENV_TYPE", "production")
        assert _signup_rate_limit_enabled() is True
        monkeypatch.setenv("ENV_TYPE", "staging")
        assert _signup_rate_limit_enabled() is True
        monkeypatch.delenv("ENV_TYPE", raising=False)
        assert _signup_rate_limit_enabled() is True
        monkeypatch.setenv("ENV_TYPE", "local")
        assert _signup_rate_limit_enabled() is False
        monkeypatch.setenv("ENV_TYPE", "test")
        assert _signup_rate_limit_enabled() is False

    with patch("accounts.views.signup.is_oss", return_value=False):
        monkeypatch.setenv("ENV_TYPE", "test")
        assert _signup_rate_limit_enabled() is True
        monkeypatch.setenv("ENV_TYPE", "local")
        assert _signup_rate_limit_enabled() is False


@pytest.mark.unit
def test_oss_production_signup_invokes_rate_limit_slots_and_blocks_when_capped():
    user_qs = MagicMock()
    user_qs.exists.return_value = False
    refusal = Response(
        {
            "status": False,
            "result": {
                "error": "Too many signups",
                "error_code": "SIGNUP_IP_RATE_LIMITED",
            },
        },
        status=status.HTTP_403_FORBIDDEN,
    )

    with (
        patch.dict("os.environ", {"ENV_TYPE": "production"}, clear=False),
        patch("accounts.views.signup.is_oss", return_value=True),
        patch("accounts.views.signup.verify_recaptcha", return_value=True),
        patch("accounts.views.signup.User.objects.using", return_value=user_qs),
        patch(
            "accounts.views.signup._reserve_signup_slots",
            return_value=(refusal, []),
        ) as reserve_slots,
        patch("accounts.views.signup.first_signup") as first_signup,
    ):
        response = user_signup(_signup_request())

    assert response is refusal
    reserve_slots.assert_called_once()
    first_signup.assert_not_called()


@pytest.mark.unit
def test_cloud_existing_email_returns_uniform_response_without_enumeration():
    filter_qs = MagicMock()
    filter_qs.exists.return_value = True
    user_qs = MagicMock()
    user_qs.filter.return_value = filter_qs

    with (
        patch.dict("os.environ", {"ENV_TYPE": "production"}, clear=False),
        patch("accounts.views.signup.is_oss", return_value=False),
        patch("accounts.views.signup.verify_recaptcha", return_value=True),
        patch("accounts.views.signup.User.objects.using", return_value=user_qs),
        patch(
            "accounts.views.signup._reserve_signup_slots",
            return_value=(None, ["slot-ip", "slot-domain"]),
        ),
        patch("accounts.views.signup._refund_signup_slots") as refund_slots,
        patch("accounts.views.signup.first_signup") as first_signup,
        # The value checks read the database; these values pass them.
        patch("accounts.views.signup.check_signup_values"),
    ):
        response = user_signup(_signup_request(email="existing@example.com"))

    assert response.status_code == status.HTTP_200_OK
    assert response.data["status"] is True
    assert "already exists" not in str(response.data).lower()
    assert (
        response.data["result"]["message"]
        == "User Created Successfully, Please Check your email to proceed"
    )
    refund_slots.assert_not_called()
    first_signup.assert_not_called()


@pytest.mark.unit
def test_closed_oss_non_uniform_existing_email_refunds_reserved_slots():
    filter_qs = MagicMock()
    filter_qs.exists.return_value = True
    user_qs = MagicMock()
    user_qs.exists.return_value = False
    user_qs.filter.return_value = filter_qs

    with (
        patch.dict("os.environ", {"ENV_TYPE": "production"}, clear=False),
        patch("accounts.views.signup.is_oss", return_value=True),
        patch("accounts.views.signup._oss_public_signup_open", return_value=False),
        patch("accounts.views.signup.verify_recaptcha", return_value=True),
        patch("accounts.views.signup.User.objects.using", return_value=user_qs),
        patch(
            "accounts.views.signup._reserve_signup_slots",
            return_value=(None, ["slot-ip", "slot-domain"]),
        ),
        patch("accounts.views.signup._refund_signup_slots") as refund_slots,
        patch("accounts.views.signup.first_signup") as first_signup,
        patch("accounts.views.signup.check_signup_values"),
    ):
        response = user_signup(_signup_request(email="existing@example.com"))

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    refund_slots.assert_called_once_with(["slot-ip", "slot-domain"])
    first_signup.assert_not_called()


@pytest.mark.unit
def test_oss_explicit_public_signup_opt_in_still_hides_email_existence():
    filter_qs = MagicMock()
    filter_qs.exists.return_value = True
    user_qs = MagicMock()
    user_qs.exists.return_value = True
    user_qs.filter.return_value = filter_qs

    with (
        patch.dict(
            "os.environ",
            {"ENV_TYPE": "test", "OSS_ALLOW_PUBLIC_SIGNUP": "true"},
            clear=False,
        ),
        patch("accounts.views.signup.is_oss", return_value=True),
        patch("accounts.views.signup.verify_recaptcha", return_value=True),
        patch("accounts.views.signup.User.objects.using", return_value=user_qs),
        patch("accounts.views.signup.first_signup") as first_signup,
        patch("accounts.views.signup.check_signup_values"),
    ):
        response = user_signup(_signup_request(email="existing@example.com"))

    assert response.status_code == status.HTTP_200_OK
    message = (response.data.get("result") or response.data).get("message", "")
    assert "already exists" not in message.lower()
    assert message == "User Created Successfully, Please Check your email to proceed"
    first_signup.assert_not_called()


@pytest.mark.unit
def test_refused_value_for_a_taken_address_returns_the_field_error_and_slots():
    filter_qs = MagicMock()
    filter_qs.exists.return_value = True
    user_qs = MagicMock()
    user_qs.exists.return_value = True
    user_qs.filter.return_value = filter_qs

    with (
        patch.dict(
            "os.environ",
            {"ENV_TYPE": "production", "ALLOW_ANY_EMAIL": "true"},
            clear=False,
        ),
        patch("accounts.views.signup.is_oss", return_value=True),
        patch("accounts.views.signup._oss_public_signup_open", return_value=True),
        patch("accounts.views.signup.verify_recaptcha", return_value=True),
        patch("accounts.views.signup.User.objects.using", return_value=user_qs),
        patch(
            "accounts.views.signup._reserve_signup_slots",
            return_value=(None, ["slot-ip", "slot-domain"]),
        ),
        patch("accounts.views.signup._refund_signup_slots") as refund_slots,
        patch("accounts.views.signup.first_signup") as first_signup,
        patch("accounts.utils.is_blocked_email_domain", return_value=False),
        patch("accounts.utils.is_work_email", return_value=False) as work_email,
    ):
        response = user_signup(
            _signup_request(email="existing@example.com", password="12345678")
        )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.data["result"]["error_code"] == "SIGNUP_VALIDATION_FAILED"
    assert response.data["result"]["field_errors"]["password"]
    refund_slots.assert_called_once_with(["slot-ip", "slot-domain"])
    # The work address check runs where any address is accepted, and its result
    # refuses nothing there: the field error is the password's.
    work_email.assert_called_once_with(
        "existing@example.com", refuse_saml_members=False
    )
    # A refused value means that the address is not looked up.
    user_qs.filter.assert_not_called()
    first_signup.assert_not_called()


@pytest.mark.unit
def test_refused_domain_spelling_for_a_taken_address_returns_the_slots():
    address = "existing@\N{LATIN SMALL LETTER LONG S}ample.example"
    # The lookup is mocked, so this holds whatever the database upper-cases.
    filter_qs = MagicMock()
    filter_qs.exists.return_value = True
    user_qs = MagicMock()
    user_qs.exists.return_value = True
    user_qs.filter.return_value = filter_qs

    with (
        patch.dict(
            "os.environ",
            {"ENV_TYPE": "production", "ALLOW_ANY_EMAIL": "true"},
            clear=False,
        ),
        patch("accounts.views.signup.is_oss", return_value=True),
        patch("accounts.views.signup._oss_public_signup_open", return_value=True),
        patch("accounts.views.signup.verify_recaptcha", return_value=True),
        patch("accounts.views.signup.User.objects.using", return_value=user_qs),
        patch(
            "accounts.views.signup._reserve_signup_slots",
            return_value=(None, ["slot-ip", "slot-domain"]),
        ),
        patch("accounts.views.signup._refund_signup_slots") as refund_slots,
        patch("accounts.views.signup.first_signup") as first_signup,
        patch("accounts.utils.is_blocked_email_domain", return_value=False),
        patch("accounts.utils.is_work_email", return_value=False) as work_email,
    ):
        response = user_signup(_signup_request(email=address))

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "An error occurred during signup." in str(response.data)
    work_email.assert_called_once_with(address, refuse_saml_members=False)
    refund_slots.assert_called_once_with(["slot-ip", "slot-domain"])
    user_qs.filter.assert_not_called()
    first_signup.assert_not_called()


@pytest.mark.unit
def test_oss_first_owner_signup_succeeds_when_no_users_exist():
    filter_qs = MagicMock()
    filter_qs.exists.return_value = False
    user_qs = MagicMock()
    user_qs.exists.return_value = False
    user_qs.filter.return_value = filter_qs
    created_user = SimpleNamespace(id="u-1", organization_id="org-1")

    with (
        patch.dict("os.environ", {"ENV_TYPE": "test"}, clear=False),
        patch("accounts.views.signup.is_oss", return_value=True),
        patch("accounts.views.signup.verify_recaptcha", return_value=True),
        patch("accounts.views.signup.User.objects.using", return_value=user_qs),
        patch("accounts.views.signup.first_signup", return_value=created_user),
        patch("accounts.views.signup.check_signup_values"),
        patch(
            "accounts.views.signup._login_payload",
            return_value={"access": "a", "refresh": "r", "new_org": True},
        ),
    ):
        response = user_signup(_signup_request(email="owner@example.com"))

    assert response.status_code == status.HTTP_200_OK
    assert response.data["result"]["access"] == "a"


def _run_first_signup_for_mcp_seed(
    *, cloud_deployment: str, seed_result=True, seed_error=None, real_seed=False
):
    """Run ``first_signup`` with every write mocked.

    Signup seeds the MCP default through the gateway's own org config service
    (``seed_selfhost_mcp_default``), never with a write of its own: the
    service checks the deployment, takes the org config writer lock and
    validates the config before it saves one. With ``real_seed`` the service
    itself runs; otherwise it is replaced and its call recorded.
    """
    import importlib.util
    from contextlib import ExitStack

    from django.test import override_settings

    from accounts.utils import first_signup

    created_user = SimpleNamespace(
        id="u-mcp-1",
        pk="u-mcp-1",
        email="owner@example.com",
        organization=None,
        organization_role=None,
        is_active=False,
        save=MagicMock(),
    )
    created_org = SimpleNamespace(id="org-mcp-1", pk="org-mcp-1", name="Example")

    serializer_instance = MagicMock()
    serializer_instance.is_valid.return_value = True
    serializer_instance.save.return_value = created_user

    # Signup must never write an org config row itself.
    org_config_manager = MagicMock()
    seed = MagicMock(return_value=seed_result, side_effect=seed_error)

    with ExitStack() as stack:
        stack.enter_context(
            override_settings(CLOUD_DEPLOYMENT=cloud_deployment, REGION="us-east-1")
        )
        stack.enter_context(
            patch.dict("os.environ", {"ALLOW_ANY_EMAIL": "true"}, clear=False)
        )
        # The blocked-domain lookup is a database read; no domain is blocked.
        stack.enter_context(
            patch("accounts.utils.is_blocked_email_domain", return_value=False)
        )
        stack.enter_context(
            patch(
                "accounts.utils.UserSignupSerializer", return_value=serializer_instance
            )
        )
        stack.enter_context(
            patch(
                "accounts.utils.Organization.objects.create", return_value=created_org
            )
        )
        stack.enter_context(patch("omega_rollout.service.seed_selfhost_defaults"))
        stack.enter_context(
            patch(
                "accounts.models.organization_membership.OrganizationMembership.objects.get_or_create"
            )
        )
        stack.enter_context(
            patch(
                "accounts.services.default_workspace.get_or_create_default_workspace",
                return_value=(SimpleNamespace(id="ws-mcp-1", pk="ws-mcp-1"), True),
            )
        )
        stack.enter_context(
            patch(
                "accounts.models.workspace.WorkspaceMembership.no_workspace_objects.get_or_create"
            )
        )
        if importlib.util.find_spec("ee.usage.utils.usage_entries") is not None:
            stack.enter_context(
                patch(
                    "ee.usage.utils.usage_entries.create_organization_subscription_if_not_exists"
                )
            )
        stack.enter_context(
            patch(
                "agentcc.models.org_config.AgentccOrgConfig.no_workspace_objects",
                org_config_manager,
            )
        )
        if not real_seed:
            stack.enter_context(
                patch(
                    "agentcc.services.org_config_service.seed_selfhost_mcp_default",
                    seed,
                )
            )
        stack.enter_context(
            patch("accounts.utils.get_user_organization", return_value=created_org)
        )
        stack.enter_context(
            patch("accounts.utils.User.objects.get", return_value=created_user)
        )
        stack.enter_context(
            patch(
                "accounts.utils.OrgApiKey.no_workspace_objects.filter",
                return_value=[SimpleNamespace(id="k-1")],
            )
        )
        stack.enter_context(
            patch("accounts.utils.get_mixpanel_properties", return_value={})
        )
        stack.enter_context(patch("accounts.utils.mixpanel_tracker.set_details"))
        stack.enter_context(patch("accounts.utils.track_mixpanel_event"))
        stack.enter_context(patch("accounts.utils.transaction.on_commit"))
        mock_logger = stack.enter_context(patch("accounts.utils.logger"))
        result = first_signup.__wrapped__(
            {
                "email": "owner@example.com",
                "full_name": "Owner",
                "password": "StrongPassword1!",
            },
            seed_demo_data=False,
        )

    return result, created_org, seed, org_config_manager, mock_logger


@pytest.mark.unit
def test_first_signup_seeds_mcp_default_for_selfhost_through_the_service():
    result, org, seed, manager, mock_logger = _run_first_signup_for_mcp_seed(
        cloud_deployment="SELF_HOSTED",
    )

    assert result.id == "u-mcp-1"
    seed.assert_called_once_with(org)
    manager.create.assert_not_called()
    mock_logger.warning.assert_not_called()


@pytest.mark.unit
def test_first_signup_skips_mcp_seed_on_managed_cloud():
    from tfc.ee_loader import CLOUD_DEPLOYMENTS

    assert CLOUD_DEPLOYMENTS
    for cloud_env in sorted(CLOUD_DEPLOYMENTS):
        _result, _org, _seed, manager, mock_logger = _run_first_signup_for_mcp_seed(
            cloud_deployment=cloud_env, real_seed=True
        )
        manager.filter.assert_not_called()
        manager.create.assert_not_called()
        mock_logger.warning.assert_not_called()


@pytest.mark.unit
def test_first_signup_continues_when_mcp_seed_finds_a_config():
    result, org, seed, manager, mock_logger = _run_first_signup_for_mcp_seed(
        cloud_deployment="SELF_HOSTED",
        seed_result=False,
    )

    assert result.id == "u-mcp-1"
    seed.assert_called_once_with(org)
    manager.create.assert_not_called()
    mock_logger.warning.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize("error", ["database", "rejected"])
def test_first_signup_logs_and_continues_when_mcp_seed_fails(error):
    from django.db import DatabaseError

    from agentcc.services.config_push import OrgConfigRejected

    seed_error = (
        DatabaseError("db boom")
        if error == "database"
        else OrgConfigRejected("Bulk org config budget exceeded")
    )
    result, org, seed, manager, mock_logger = _run_first_signup_for_mcp_seed(
        cloud_deployment="SELF_HOSTED",
        seed_error=seed_error,
    )

    assert result.id == "u-mcp-1"
    seed.assert_called_once_with(org)
    manager.create.assert_not_called()
    mock_logger.warning.assert_any_call(
        "agentcc_selfhost_mcp_seed_failed", org_id=str(org.id), exc_info=True
    )
