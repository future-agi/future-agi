"""Account-test fixtures shared across RBAC suites.

EE mocking strategy
-------------------
Account RBAC tests assert role/membership semantics, not billing entitlements.

Production gates custom-role edits through the EE entitlement layer
(``tfc.ee_gating.check_ee_feature`` / ``Entitlements.check_feature``). Test
settings use a fake EE license key, so those gates can return 402 before RBAC
assertions run.

These autouse fixtures keep RBAC suites green with *and without* a real EE
checkout:

1. ``_allow_custom_role_gate_for_accounts_tests`` — force-allow CUSTOM_ROLES via
   ``tfc.ee_gating`` (always present in this repo).
2. ``_bypass_plan_entitlement_check_for_accounts_tests`` — if ``ee.usage`` is
   importable, patch ``Entitlements.check_feature`` to allow custom roles.

Non-custom-role product behavior is covered in ``ee/usage`` tests, not here.
Live outbound calls (HubSpot / SMTP / Slack) must be mocked in the test module
that exercises them (see ``test_post_registration.py``).
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from accounts.tests.waitlist_fixtures import gated_org, waitlist_on  # noqa: F401


@pytest.fixture(autouse=True)
def _allow_custom_role_gate_for_accounts_tests(monkeypatch):
    """Allow CUSTOM_ROLES through tfc.ee_gating for all accounts tests."""
    import tfc.ee_gating as ee_gating

    original_check = ee_gating.check_ee_feature

    def check_ee_feature(feature, *args, **kwargs):
        if ee_gating._feature_name(feature) == ee_gating.EEFeature.CUSTOM_ROLES.value:
            return None
        return original_check(feature, *args, **kwargs)

    monkeypatch.setattr(ee_gating, "check_ee_feature", check_ee_feature)


@pytest.fixture(autouse=True)
def _bypass_plan_entitlement_check_for_accounts_tests():
    """Bypass plan-gating on role-update endpoints when ee.usage is present.

    ``MemberRoleUpdateAPIView`` / workspace role updates call
    ``Entitlements.check_feature("has_custom_roles")``. Without this patch, free
    test orgs get 402 before permission-matrix assertions run.

    No-op when the ``ee`` package is not installed (OSS checkout).
    """
    try:
        from ee.usage.schemas.events import CheckResult
    except ImportError:
        yield
        return

    from ee.usage.services.entitlements import Entitlements

    original_check_feature = Entitlements.check_feature

    def check_feature(org_id, feature):
        if feature == "has_custom_roles":
            return CheckResult(allowed=True)
        return original_check_feature(org_id, feature)

    with patch(
        "ee.usage.services.entitlements.Entitlements.check_feature",
        side_effect=check_feature,
    ):
        yield


@pytest.fixture(autouse=True)
def deliver_reset_mail_inline(monkeypatch):
    """Exercise link issuance/confirmation without a live Temporal server."""
    from accounts.services import password_reset
    from tfc.temporal.drop_in import get_activity_by_name

    task = password_reset.send_password_reset_email
    deliver = get_activity_by_name(task.name)["func"]
    # Use the registered handler on the test's open DB transaction; only a
    # real worker owns the connection that it closes between activities.
    monkeypatch.setattr(task, "apply_async", lambda *, args, **options: deliver(*args))
    monkeypatch.setattr(password_reset, "track_mixpanel_event", lambda *args: None)


# A monitor with two alert recipients, for the unsubscribe tests (TH-9836).
@pytest.fixture
def monitor(db, organization, workspace):
    from model_hub.models.ai_model import AIModel
    from tracer.models.monitor import UserAlertMonitor
    from tracer.models.project import Project

    project = Project.objects.create(
        name="Unsub Observe",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    return UserAlertMonitor.objects.create(
        organization=organization,
        workspace=workspace,
        project=project,
        name="Errors",
        metric_type="count_of_errors",
        threshold_operator="greater_than",
        threshold_type="static",
        critical_threshold_value=0.1,
        alert_frequency=60,
        notification_emails=["oncall@example.com", "Lead@Example.com"],
    )


@pytest.fixture
def listed_example_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """List provider.example.invalid in the common shared-provider set."""
    from tfc.constants import email

    monkeypatch.setattr(
        email,
        "SHARED_MAIL_PROVIDER_DOMAINS",
        email.SHARED_MAIL_PROVIDER_DOMAINS | {"provider.example.invalid"},
    )


@pytest.fixture(autouse=True)
def _captcha_off_by_default(monkeypatch):
    # Account-flow tests do not need a provider. Policy tests enable it explicitly.
    monkeypatch.setattr("accounts.views.signup.RECAPTCHA_ENABLED", False)


@pytest.fixture(autouse=True)
def _signup_caps_off(settings):
    """Leave the sign-up caps off unless a test turns them on.

    They count in the process-wide test cache, so suites that sign up several
    accounts from one address and domain would otherwise hit them depending on
    test order. ``test_signup_rate_limits.py`` sets its own limits.
    """
    settings.SIGNUP_MAX_PER_IP_PER_DAY = 0
    settings.SIGNUP_MAX_PER_EMAIL_DOMAIN_PER_DAY = 0
    settings.SIGNUP_MAX_PER_FREE_MAIL_DOMAIN_PER_DAY = 0


@pytest.fixture
def signed_in_client(user, workspace):
    """API client carrying the user's own sign-in, as the web app sends it.

    ``auth_client`` forces the user in with no token, the way a connected app's
    call reaches the API, so endpoints that need the user's own sign-in refuse it.
    """
    from tfc.tests.sign_in import password_sign_in

    return password_sign_in(user, workspace)
