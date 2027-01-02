"""Expose synthetic-data seeders only in the E2E backend image."""

from importlib.util import find_spec

from accounts.views.e2e_clean_signup import (
    clean_signup,
    existing_user_invite_token,
)
from django.urls import path
from sdk.views.e2e_legacy_eval import E2ELegacyEvalView
from tfc.urls import urlpatterns as product_urlpatterns
from tfc.views.e2e_google import (
    BillingV2AddonPreviewView,
    BillingV2AddonView,
    BillingV2EmptyListView,
    BillingV2FixtureStateView,
    BillingV2OverviewView,
    BillingV2PaymentMethodsView,
    BillingV2PlansView,
    BillingV2PreviewView,
    BillingV2UpgradeView,
    CloudBillingFixtureUsageView,
    FreshSignupSetupChecksView,
    GoogleFixtureDeploymentInfoView,
    billing_v2_checkout,
    fresh_signup,
)


def _e2e_omega_delegation_key() -> None:
    """Omega session exchange (accounts/views/omega_session.py) signs with a key the operator
    provides through OMEGA_SQUAD_DELEGATION_*. The test image has none, so each web process makes
    a throwaway RSA key in a private temporary file and points those variables at it. Nothing is
    committed or shared; a deployment that sets the variables keeps its own."""
    import os
    import tempfile

    if os.environ.get("OMEGA_SQUAD_DELEGATION_PRIVATE_KEY_FILE"):
        return
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    fd, key_path = tempfile.mkstemp(prefix="e2e-omega-delegation-", suffix=".pem")
    with os.fdopen(fd, "wb") as handle:
        handle.write(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    os.environ.update(
        OMEGA_SQUAD_DELEGATION_ISSUER="https://omega-delegation.e2e.invalid",
        OMEGA_SQUAD_DELEGATION_KEY_ID="e2e-delegation-1",
        OMEGA_SQUAD_DELEGATION_PRIVATE_KEY_FILE=key_path,
    )


_e2e_omega_delegation_key()

# Billing V2 for the Cloud-Billing browser identity of a seeded organization (e2e_google.py);
# exact paths, ahead of the product's, and 404 for every other caller.
_billing_v2_urls = [
    path("usage/e2e/billing-v2/state/", BillingV2FixtureStateView.as_view()),
    path("usage/e2e/billing-v2/checkout/<str:session_id>/", billing_v2_checkout),
    path("usage/v2/plans-and-addons/", BillingV2PlansView.as_view()),
    path("usage/v2/billing-overview/", BillingV2OverviewView.as_view()),
    path("usage/v2/invoices/", BillingV2EmptyListView.as_view(key="invoices")),
    path("usage/v2/budgets/", BillingV2EmptyListView.as_view(key="budgets")),
    path("usage/v2/payment-methods/", BillingV2PaymentMethodsView.as_view()),
    path("usage/v2/plan/preview/", BillingV2PreviewView.as_view()),
    path("usage/v2/upgrade-to-payg/", BillingV2UpgradeView.as_view()),
    path("usage/v2/addon/preview/", BillingV2AddonPreviewView.as_view()),
    path("usage/v2/add-addon/", BillingV2AddonView.as_view()),
    path("usage/v2/remove-addon/", BillingV2AddonView.as_view(removing=True)),
]

urlpatterns = [
    path("api/deployment-info/", GoogleFixtureDeploymentInfoView.as_view()),
    path("api/setup-checks/", FreshSignupSetupChecksView.as_view()),
    path("accounts/signup/", fresh_signup, name="user-signup"),
    *_billing_v2_urls,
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
    path(
        "accounts/e2e/existing-user-invite-token/",
        existing_user_invite_token,
    ),
    path("sdk/e2e/legacy-eval/", E2ELegacyEvalView.as_view()),
]
if find_spec("tracer.services.feed_alerts") is not None:
    from tracer.views.e2e_feed_issue import E2EFeedIssueView

    urlpatterns.append(path("tracer/e2e/feed-issue/", E2EFeedIssueView.as_view()))

if find_spec("tracer.views.e2e_attachment_scope") is not None:
    from tracer.views.e2e_attachment_scope import E2EAttachmentScopeView

    urlpatterns.append(
        path("tracer/e2e/attachment-scope/", E2EAttachmentScopeView.as_view())
    )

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

# Observe public query read route (tracer/views/public_query.py, RequiresKeyScope(observe:read))
# exposed in the E2E image for SET-E2E-017 until public/v1 URLs are mounted in tracer/urls.py.
if find_spec("tracer.views.public_query") is not None:
    from tracer.views.public_query import PublicProjectListView

    urlpatterns.append(
        path("tracer/e2e/public-projects/", PublicProjectListView.as_view())
    )

if find_spec("simulate.views.e2e_reading_route") is not None:
    from simulate.views.e2e_reading_route import (
        E2EReadingRouteLogsView,
        E2EReadingRouteOverrideView,
    )

    urlpatterns.extend(
        [
            path(
                "simulate/e2e/reading-route/",
                E2EReadingRouteOverrideView.as_view(),
            ),
            path(
                "simulate/e2e/reading-route/logs/",
                E2EReadingRouteLogsView.as_view(),
            ),
        ]
    )
