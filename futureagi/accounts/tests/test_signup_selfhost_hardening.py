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
    ):
        response = user_signup(_signup_request(email="existing@example.com"))

    assert response.status_code == status.HTTP_200_OK
    message = (response.data.get("result") or response.data).get("message", "")
    assert "already exists" not in message.lower()
    assert message == "User Created Successfully, Please Check your email to proceed"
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
        patch(
            "accounts.views.signup._login_payload",
            return_value={"access": "a", "refresh": "r", "new_org": True},
        ),
    ):
        response = user_signup(_signup_request(email="owner@example.com"))

    assert response.status_code == status.HTTP_200_OK
    assert response.data["result"]["access"] == "a"


def _run_first_signup_for_mcp_seed(
    *, cloud_deployment: str, config_exists: bool = False, create_error=None
):
    import importlib.util
    from contextlib import ExitStack, nullcontext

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

    org_config_qs = MagicMock()
    org_config_qs.exists.return_value = config_exists
    org_config_manager = MagicMock()
    org_config_manager.filter.return_value = org_config_qs
    if create_error is not None:
        org_config_manager.create.side_effect = create_error

    atomic_enters = []

    def fake_atomic(*args, **kwargs):
        atomic_enters.append((args, kwargs))
        return nullcontext()

    with ExitStack() as stack:
        stack.enter_context(
            override_settings(CLOUD_DEPLOYMENT=cloud_deployment, REGION="us-east-1")
        )
        stack.enter_context(
            patch.dict("os.environ", {"ALLOW_ANY_EMAIL": "true"}, clear=False)
        )
        stack.enter_context(
            patch("accounts.utils.transaction.atomic", side_effect=fake_atomic)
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

    return result, created_org, org_config_manager, atomic_enters, mock_logger


@pytest.mark.unit
def test_first_signup_seeds_mcp_enabled_for_selfhost_in_savepoint():
    result, org, manager, atomic_enters, mock_logger = _run_first_signup_for_mcp_seed(
        cloud_deployment="SELF_HOSTED",
    )

    assert result.id == "u-mcp-1"
    manager.filter.assert_called_once_with(organization=org)
    manager.create.assert_called_once_with(
        organization=org,
        mcp={"enabled": True},
    )
    assert len(atomic_enters) >= 1
    mock_logger.warning.assert_not_called()


@pytest.mark.unit
def test_first_signup_skips_mcp_seed_on_managed_cloud():
    from tfc.ee_loader import CLOUD_DEPLOYMENTS

    assert CLOUD_DEPLOYMENTS
    for cloud_env in sorted(CLOUD_DEPLOYMENTS):
        _result, _org, manager, _atomic_enters, mock_logger = (
            _run_first_signup_for_mcp_seed(cloud_deployment=cloud_env)
        )
        manager.filter.assert_not_called()
        manager.create.assert_not_called()
        mock_logger.warning.assert_not_called()


@pytest.mark.unit
def test_first_signup_skips_mcp_seed_when_config_already_exists():
    _result, org, manager, _atomic_enters, _mock_logger = (
        _run_first_signup_for_mcp_seed(
            cloud_deployment="SELF_HOSTED",
            config_exists=True,
        )
    )
    manager.filter.assert_called_once_with(organization=org)
    manager.create.assert_not_called()


@pytest.mark.unit
def test_first_signup_logs_and_continues_when_mcp_seed_raises_db_error():
    from django.db import DatabaseError

    result, _org, manager, atomic_enters, mock_logger = _run_first_signup_for_mcp_seed(
        cloud_deployment="SELF_HOSTED",
        create_error=DatabaseError("db boom"),
    )

    assert result.id == "u-mcp-1"
    manager.create.assert_called_once()
    assert len(atomic_enters) >= 1
    mock_logger.warning.assert_any_call(
        "selfhost_mcp_signup_seed_failed", exc_info=True
    )
