"""Expose synthetic-data seeders only in the E2E backend image."""

from importlib.util import find_spec

from accounts.views.e2e_clean_signup import clean_signup
from django.urls import path
from sdk.views.e2e_legacy_eval import E2ELegacyEvalView
from tfc.urls import urlpatterns as product_urlpatterns
from tfc.views.e2e_google import (
    CloudBillingFixtureUsageView,
    FreshSignupSetupChecksView,
    GoogleFixtureDeploymentInfoView,
    fresh_signup,
)

urlpatterns = [
    path("api/deployment-info/", GoogleFixtureDeploymentInfoView.as_view()),
    path("api/setup-checks/", FreshSignupSetupChecksView.as_view()),
    path("accounts/signup/", fresh_signup, name="user-signup"),
    path(
        "usage/v2/usage-overview/",
        CloudBillingFixtureUsageView.as_view(kind="overview"),
    ),
    path(
        "usage/v2/notifications/",
        CloudBillingFixtureUsageView.as_view(kind="notifications"),
    ),
    path(
        "usage/v2/usage-time-series/",
        CloudBillingFixtureUsageView.as_view(kind="time_series"),
    ),
    path(
        "usage/v2/usage-workspace-breakdown/",
        CloudBillingFixtureUsageView.as_view(kind="workspace_breakdown"),
    ),
    path(
        "usage/v2/billing-overview/",
        CloudBillingFixtureUsageView.as_view(kind="billing_overview"),
    ),
    path(
        "usage/v2/budgets/",
        CloudBillingFixtureUsageView.as_view(kind="budgets"),
    ),
    path(
        "usage/v2/invoices/",
        CloudBillingFixtureUsageView.as_view(kind="invoices"),
    ),
    path(
        "usage/v2/payment-methods/",
        CloudBillingFixtureUsageView.as_view(kind="payment_methods"),
    ),
    path(
        "usage/v2/plans-and-addons/",
        CloudBillingFixtureUsageView.as_view(kind="plans_and_addons"),
    ),
    *product_urlpatterns,
    path("accounts/e2e/clean-signup/", clean_signup),
    path("sdk/e2e/legacy-eval/", E2ELegacyEvalView.as_view()),
]
if find_spec("tracer.services.feed_alerts") is not None:
    from tracer.views.e2e_feed_issue import E2EFeedIssueView

    urlpatterns.append(path("tracer/e2e/feed-issue/", E2EFeedIssueView.as_view()))

# J4: test-image-only retention clock seam (see e2e_j4_evidence_clock.py).
if find_spec("model_hub.views.e2e_j4_evidence_clock") is not None:
    from model_hub.views.e2e_j4_evidence_clock import E2EJ4EvidenceClockView

    urlpatterns.append(
        path("model-hub/e2e/j4/evidence-clock/", E2EJ4EvidenceClockView.as_view())
    )

# The isolated E2E stack runs without an Enterprise license, so enable the
# SAML protocol gate in this test image only (matches saml2_auth/tests/conftest.py)
# so SAML-E2E-001 exercises real SAML tenant isolation without modifying product code.
if find_spec("saml2_auth.views") is not None:
    from saml2_auth import views as _saml_views

    _saml_views._saml_sso_entitled = lambda: True
