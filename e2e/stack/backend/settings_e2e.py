"""Settings installed only into the E2E backend image."""

import os

from tfc.settings import settings as production_settings
from tfc.settings.settings import *  # noqa: F403

ROOT_URLCONF = "tfc.urls_e2e"

# Test-image-only speedup: avoid 870k-iteration PBKDF2 hashing on synthetic E2E
# accounts (matches tfc/settings/test.py). Keep stock CONN_MAX_AGE=0 under ASGI:
# Django's per-request ThreadSensitiveContext isolates Local(thread_critical=True)
# per request, so CONN_MAX_AGE > 0 leaks one Postgres socket per HTTP request.
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.MD5PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
]

# This switch is intentionally unknown to production settings. The fake does not
# qualify a real provider or add a production allowlist entry.
if os.environ.get("E2E_SKILLS_FIXTURES") == "1":
    INSTALLED_APPS = [
        *production_settings.INSTALLED_APPS,
        "tfc.e2e_skills_transport.SkillsFixtureConfig",
    ]
    SKILLS_TESTING_ENABLED = True
    SKILLS_GITHUB_ENABLED = True
    SKILLS_VERIFIED_MODELS = ["gpt-4o-mini"]

    # J6: exercise purpose-bound reporting on the isolated managed stack.
    # This is not qualification of a production SDK, runtime or application.
    SKILLS_CONTEXT_CONSUMPTION_ENABLED = True

    # J2: the hosted native container runtime (synthetic fixture evidence class).
    for _name in (
        "SKILLS_NATIVE_RUNTIME_URL",
        "SKILLS_NATIVE_CALLBACK_URL",
        "SKILLS_NATIVE_RUNTIME_TOKEN",
        "SKILLS_NATIVE_RUNTIME_NAME",
        "SKILLS_NATIVE_EVIDENCE_CLASS",
    ):
        if os.environ.get(_name):
            globals()[_name] = os.environ[_name]

# The licensed customer (e2e/lib/licensed-customer.ts): Instant eval,
# Insights, Error Feed and Epoch stay Enterprise-only on this unlicensed
# stack, so OBS-E2E-053, OBS-E2E-058 and SET-E2E-009 still see their upgrade
# page, except for an organization one of whose members signed up as
# e2e-licensed-…@futureagi.com. Only this test image's self-hosted licence
# step changes; every caller (the capabilities read, the views, the
# eval-task activity, the Error Feed alert and Epoch workers) still goes
# through tfc.capabilities.service.check with its org id.
from tfc.capabilities import service as _capability_service

# Insights starts a report only when its default Turing models are allowed
# (tfc/ee_gates.py insights_turing_denied), so a licence that includes
# Insights includes turing_models too. EVAL-E2E-011 runs on an ordinary org
# and still sees Turing models denied. Error Feed and Epoch (fix_my_agent)
# flows run on licensed orgs; an ordinary org is refused both.
E2E_LICENSED_FEATURES = frozenset(
    {"instant_eval", "insights", "turing_models", "error_feed", "fix_my_agent"}
)
E2E_LICENSED_EMAIL_PREFIX = "e2e-licensed-"
_product_check_self_hosted_ee = _capability_service._check_self_hosted_ee


def _e2e_licensed_org(org_id):
    from accounts.models.organization_membership import OrganizationMembership

    return OrganizationMembership.objects.filter(
        organization_id=org_id, user__email__startswith=E2E_LICENSED_EMAIL_PREFIX
    ).exists()


def _e2e_check_self_hosted_ee(feature, org_id):
    if feature.id in E2E_LICENSED_FEATURES and org_id and _e2e_licensed_org(org_id):
        return _capability_service.CapabilityDecision(
            allowed=True, feature_id=feature.id
        )
    return _product_check_self_hosted_ee(feature, org_id)


_capability_service._check_self_hosted_ee = _e2e_check_self_hosted_ee

# Google fixture endpoints exist only in this E2E image. Production settings
# and accepted Google issuer policy are unchanged. The callback module imports
# these legacy constants directly from tfc.settings.settings.
from tfc.settings import settings as product_settings

product_settings.AUTH0_DOMAIN = AUTH0_DOMAIN = "mock-google:28443"
product_settings.AUTH0_CLIENT_ID = AUTH0_CLIENT_ID = "e2e-google-client"
product_settings.AUTH0_CLIENT_SECRET = AUTH0_CLIENT_SECRET = "e2e-google-secret"
GOOGLE_OAUTH_JWKS_URL = "https://mock-google:28443/certs"

# Connecting a Vapi agent reads its assistant from Vapi first. mock-llm answers
# 404 to every route it does not serve, as Vapi does for an unknown assistant,
# so AGENT-E2E-007 sees the refusal without a real Vapi account.
VAPI_API_BASE_URL = "http://mock-llm:8080/vapi"

# Request-scoped Cloud billing fixture (e2e/lib/cloud-billing-customer.ts):
# enables real per-run credit limits, estimates, run cost breakdowns and
# workspace run-policy enforcement ONLY for requests carrying the synthetic
# E2E Cloud-Billing User-Agent. Every ordinary E2E actor stays in OSS mode
# (billing_off) so existing flows and entitlement checks remain untouched.
import threading as _threading
from contextvars import ContextVar as _ContextVar
from decimal import Decimal as _Decimal

E2E_CLOUD_BILLING_UA = "FutureAGI-E2E-Cloud-Billing"
_e2e_cloud_billing_active: _ContextVar[bool] = _ContextVar(
    "_e2e_cloud_billing_active", default=False
)
_e2e_cloud_billing_lock = _threading.Lock()
_e2e_cloud_billing_installed = False


def _ensure_e2e_cloud_billing_hooks() -> None:
    global _e2e_cloud_billing_installed
    if _e2e_cloud_billing_installed:
        return
    with _e2e_cloud_billing_lock:
        if _e2e_cloud_billing_installed:
            return
        from ee.usage.schemas.billing_config import PricingTier
        from ee.usage.services.config import BillingConfig
        from simulate.selectors import run_cost as _run_cost_selector
        from simulate.services import harness_usage as _harness_usage
        from simulate.services import native_run_budget as _native_run_budget
        from simulate.views import run_policy as _run_policy_view

        _tiers = {
            "text_sim_tokens": [
                PricingTier(up_to=_Decimal("100000"), price_per_unit=_Decimal("0")),
                PricingTier(up_to=None, price_per_unit=_Decimal("0.000002")),
            ],
            "voice_sim_minutes": [
                PricingTier(up_to=_Decimal("100"), price_per_unit=_Decimal("0")),
                PricingTier(up_to=None, price_per_unit=_Decimal("0.08")),
            ],
        }
        _orig_is_oss = _harness_usage.is_oss
        _orig_cloud_active = _harness_usage.is_cloud_billing_active
        _orig_get_tiers = BillingConfig.get_pricing_tiers

        def _is_oss() -> bool:
            if _e2e_cloud_billing_active.get():
                return False
            return _orig_is_oss()

        def _is_cloud_billing_active() -> bool:
            if _e2e_cloud_billing_active.get():
                return True
            return _orig_cloud_active()

        def _get_pricing_tiers(self, dim_key: str):
            if _e2e_cloud_billing_active.get() and dim_key in _tiers:
                return list(_tiers[dim_key])
            return _orig_get_tiers(self, dim_key)

        _harness_usage.is_oss = _is_oss
        _harness_usage.is_cloud_billing_active = _is_cloud_billing_active
        _run_cost_selector.is_cloud_billing_active = _is_cloud_billing_active
        _run_policy_view.is_cloud_billing_active = _is_cloud_billing_active
        _native_run_budget.is_cloud_billing_active = _is_cloud_billing_active
        BillingConfig.get_pricing_tiers = _get_pricing_tiers
        _e2e_cloud_billing_installed = True


class E2ECloudBillingMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        active = request.headers.get("User-Agent") == E2E_CLOUD_BILLING_UA
        if active:
            _ensure_e2e_cloud_billing_hooks()
        token = _e2e_cloud_billing_active.set(active)
        try:
            return self.get_response(request)
        finally:
            _e2e_cloud_billing_active.reset(token)


# SAML SSO for the licensed customer (SAML-E2E-001..006). The product asks
# whether the deployment holds a usable licence (saml2_auth.views
# _saml_sso_entitled), which this unlicensed stack never does. In this image
# that question becomes the licensed-customer one, per organization: IdP
# management (SamlSSOLicenseRequired, every method) and the ACS step
# (_require_saml_sso_entitlement with the IdP's org) refuse every other org
# with the product's 402 ENTITLEMENT_DENIED. Sign-in start and completion
# carry no org of their own; a login reaches completion only through an ACS
# step its IdP's org passed, and only a licensed org can upload an IdP.
# Installed on the first SAML request: saml2_auth.views needs the app registry.
_e2e_saml_lock = _threading.Lock()
_e2e_saml_installed = False


def _ensure_e2e_saml_hooks() -> None:
    global _e2e_saml_installed
    if _e2e_saml_installed:
        return
    with _e2e_saml_lock:
        if _e2e_saml_installed:
            return
        from accounts.utils import get_request_organization
        from saml2_auth import views as _saml_views
        from tfc.ee_gating import FeatureUnavailable

        _product_entitled = _saml_views._saml_sso_entitled
        _product_require = _saml_views._require_saml_sso_entitlement
        _mixin = _saml_views.SamlSSOLicenseRequired

        def _org_entitled(org_id) -> bool:
            return _product_entitled() or bool(org_id and _e2e_licensed_org(org_id))

        def _refuse():
            raise FeatureUnavailable(
                "saml_sso", detail="SAML SSO needs an Enterprise license."
            )

        def _require(org_id):
            _product_require(org_id)
            if org_id is not None and not _org_entitled(org_id):
                _refuse()

        def _initial(self, request, *args, **kwargs):
            super(_mixin, self).initial(request, *args, **kwargs)
            organization = get_request_organization(request)
            if not _org_entitled(organization.id if organization else None):
                _refuse()

        def _sign_in_entitled() -> bool:
            # The per-org decision is _initial's and _require's.
            return True

        _saml_views._saml_sso_entitled = _sign_in_entitled
        _saml_views._require_saml_sso_entitlement = _require
        _mixin.initial = _initial
        _e2e_saml_installed = True


class E2ESamlLicenceMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path.startswith("/saml2_auth/"):
            _ensure_e2e_saml_hooks()
        return self.get_response(request)


MIDDLEWARE = [
    "tfc.settings.e2e.E2ECloudBillingMiddleware",
    "tfc.settings.e2e.E2ESamlLicenceMiddleware",
    *production_settings.MIDDLEWARE,
]
