"""Settings installed only into the E2E backend image."""

import os
from dataclasses import replace

from tfc.capabilities.registry import FEATURE_REGISTRY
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

# The managed mock stack has no EE license. This test-image-only registry
# replacement keeps the product capability decision and image untouched.
FEATURE_REGISTRY["error_feed"] = replace(
    FEATURE_REGISTRY["error_feed"], oss_baseline=True
)

# The licensed customer (e2e/lib/licensed-customer.ts): Instant eval and
# Insights stay Enterprise-only on this unlicensed stack, so OBS-E2E-053 and
# OBS-E2E-058 still see their upgrade page, except for an organization one
# of whose members signed up as e2e-licensed-…@futureagi.com. Only this
# test image's self-hosted licence step changes; every caller (the
# capabilities read, the views, the eval-task activity) still goes through
# tfc.capabilities.service.check with its org id.
from tfc.capabilities import service as _capability_service

# Insights starts a report only when its default Turing models are allowed
# (tfc/ee_gates.py insights_turing_denied), so a licence that includes
# Insights includes turing_models too. EVAL-E2E-011 runs on an ordinary org
# and still sees Turing models denied.
E2E_LICENSED_FEATURES = frozenset({"instant_eval", "insights", "turing_models"})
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

# AUTH-E2E-018 invite cells: the fixture-only rendered-mail transport
# (e2e/lib/local_mail_backend.py). Off unless the stack is started with the
# runner's socket path (bin/e2e adds docker-compose.mail-capture*.yml, which binds
# the runner's e2e-mail-<uuid4> directory read-only at the same absolute path).
# Invitation links then point at the harness app origin the fixture checks.
_E2E_MAIL_CAPTURE_SOCKET = os.environ.get("E2E_MAIL_CAPTURE_SOCKET", "")
if _E2E_MAIL_CAPTURE_SOCKET:
    EMAIL_BACKEND = "local_mail_backend.EmailBackend"
    E2E_MAIL_CAPTURE_SOCKET = _E2E_MAIL_CAPTURE_SOCKET
    # The runner's uid, which owns the socket (bin/e2e exports `id -u`); the
    # backend may run as another user and still requires that exact owner.
    _E2E_MAIL_CAPTURE_UID = os.environ.get("E2E_MAIL_CAPTURE_UID", "")
    if _E2E_MAIL_CAPTURE_UID:
        if not _E2E_MAIL_CAPTURE_UID.isdigit():
            raise ValueError("E2E_MAIL_CAPTURE_UID must be a uid")
        E2E_MAIL_CAPTURE_UID = int(_E2E_MAIL_CAPTURE_UID)
    _E2E_APP_ORIGIN = os.environ.get("E2E_MAIL_APP_ORIGIN", "http://localhost:3100")
    product_settings.APP_URL = APP_URL = _E2E_APP_ORIGIN
    product_settings.APP_BASE_URL = APP_BASE_URL = _E2E_APP_ORIGIN
