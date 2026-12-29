"""Settings installed only into the E2E backend image."""

import importlib.machinery
import importlib.util
import os
import sys
import types

from django.apps import AppConfig
from tfc.capabilities.registry import FEATURE_REGISTRY
from tfc.settings import settings as production_settings
from tfc.settings.settings import *

ROOT_URLCONF = "tfc.urls_e2e"

INSTALLED_APPS = list(production_settings.INSTALLED_APPS)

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
    INSTALLED_APPS.append("tfc.e2e_skills_transport.SkillsFixtureConfig")
    SKILLS_TESTING_ENABLED = True
    SKILLS_GITHUB_ENABLED = True
    SKILLS_VERIFIED_MODELS = ["gpt-4o-mini"]
    # Paid assistance (revise from failures, SKILLS-E2E-155) against the same fake;
    # production keeps SKILLS_ASSIST_ENABLED off until its own qualification.
    SKILLS_ASSIST_ENABLED = True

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
# Insights, Error Feed and Epoch stay Enterprise-only on this unlicensed stack,
# so OBS-E2E-053, OBS-E2E-058 and SET-E2E-009 still see their upgrade page,
# except for an organization one of whose members signed up as
# e2e-licensed-…@futureagi.com. Only this test image's self-hosted licence step
# changes; every caller (the capabilities read, the views, the eval-task
# activity) still goes through tfc.capabilities.service.check with its org id.
from tfc.capabilities import service as _capability_service

# Insights starts a report only when its default Turing models are allowed
# (tfc/ee_gates.py insights_turing_denied), so a licence that includes
# Insights includes turing_models too. EVAL-E2E-011 runs on an ordinary org
# and still sees Turing models denied.
# Audit Logs is licensed here so SET-E2E-013 can list an organization's audit
# events; ordinary organizations keep it locked for SET-E2E-009 (see also
# E2EAuditLogsPathMiddleware below).
# Data masking is licensed here so GW-E2E-071 can turn redaction on.
E2E_LICENSED_FEATURES = frozenset(
    {
        "instant_eval",
        "insights",
        "turing_models",
        "fix_my_agent",
        "error_feed",
        "falcon_ai",
        "audit_logs",
        "data_masking",
    }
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

# The Topics fault switch (tracer/services/topics/faults.py): a recording arms
# `manage.py topics_fault` to make the overview, changes or an Explore view
# fail and show its error states. Production settings keep it off and never
# read it; the switch also stays shut unless ENV_TYPE is local or test and the
# install is not hosted. Off unless the backend container sets
# TOPICS_FAULT_SWITCH=1.
TOPICS_FAULT_SWITCH = os.environ.get("TOPICS_FAULT_SWITCH", "").strip() == "1"

# Google fixture endpoints exist only in this E2E image. Production settings
# and accepted Google issuer policy are unchanged. The callback module imports
# these legacy constants directly from tfc.settings.settings.
production_settings.AUTH0_DOMAIN = AUTH0_DOMAIN = "mock-google:28443"
production_settings.AUTH0_CLIENT_ID = AUTH0_CLIENT_ID = "e2e-google-client"
production_settings.AUTH0_CLIENT_SECRET = AUTH0_CLIENT_SECRET = "e2e-google-secret"
GOOGLE_OAUTH_JWKS_URL = "https://mock-google:28443/certs"

# Standalone can bind-mount these settings without the distributed byte store.
# When attachments are enabled, a missing fixture must fail startup, not fall
# back to the production storage registry.
if getattr(production_settings, "FI_ATTACHMENTS_ENABLED", False):
    import e2e_attachment_storage

    FI_ATTACHMENTS_STORAGE_REGISTRY = e2e_attachment_storage

# Connecting a Vapi agent reads its assistant from Vapi first. mock-llm answers
# 404 to every route it does not serve, as Vapi does for an unknown assistant,
# so AGENT-E2E-007 sees the refusal without a real Vapi account.
VAPI_API_BASE_URL = "http://mock-llm:8080/vapi"

# Drive Live View flag-off through the real SIMULATE_LIVE_VIEW_ENABLED and
# SIMULATE_LIVE_VIEW_ORG_IDS settings path (never monkeypatching live_view_enabled).
E2E_LIVE_VIEW_DISABLED_ORG_PREFIX = "e2e:live_view_disabled_org:"
E2E_LIVE_VIEW_ENABLED_ORG_PREFIX = "e2e:live_view_enabled_org:"
E2E_LIVE_VIEW_GLOBAL_DISABLED_KEY = "e2e:live_view_global_disabled"
_E2E_LIVE_VIEW_DEFAULT_ENABLED = bool(production_settings.SIMULATE_LIVE_VIEW_ENABLED)
_E2E_LIVE_VIEW_STATIC_ORG_IDS = frozenset(
    production_settings.SIMULATE_LIVE_VIEW_ORG_IDS
)


class _E2ELiveViewOrgAllowlist:
    """Dynamic SIMULATE_LIVE_VIEW_ORG_IDS container for E2E settings.

    Keeps SIMULATE_LIVE_VIEW_ENABLED=False so every caller evaluates the real
    production rollout path in simulate.services.live_view_flag.live_view_enabled
    and views checking settings.SIMULATE_LIVE_VIEW_ENABLED / ORG_IDS.
    """

    def __bool__(self) -> bool:
        from django.core.cache import cache

        return not cache.get(E2E_LIVE_VIEW_GLOBAL_DISABLED_KEY)

    def __contains__(self, org_id: object) -> bool:
        from django.core.cache import cache

        if cache.get(E2E_LIVE_VIEW_GLOBAL_DISABLED_KEY):
            return False
        if org_id is None:
            return False
        org_str = str(org_id)
        if cache.get(f"{E2E_LIVE_VIEW_DISABLED_ORG_PREFIX}{org_str}"):
            return False
        if cache.get(f"{E2E_LIVE_VIEW_ENABLED_ORG_PREFIX}{org_str}"):
            return True
        if org_str in _E2E_LIVE_VIEW_STATIC_ORG_IDS:
            return True
        return _E2E_LIVE_VIEW_DEFAULT_ENABLED

    def __iter__(self):
        return iter(_E2E_LIVE_VIEW_STATIC_ORG_IDS)

    def __len__(self) -> int:
        return 1 if bool(self) else 0


SIMULATE_LIVE_VIEW_ENABLED = False
SIMULATE_LIVE_VIEW_ORG_IDS = _E2ELiveViewOrgAllowlist()

# Allow fake-guest execution in the E2E test image. When HARNESS_GUEST_DRIVER is
# not globally set to "fake" (mixed E2E CI running flows/simulate/* alongside
# flows/live-view/*), install per-job routing in AppConfig.ready() so settings
# import never loads Django models before apps are ready.
ALLOW_FAKE_HARNESS_GUEST = True


def _job_uses_e2e_fake_guest(job_id: str) -> bool:
    from simulate.models import HostedHarnessJob

    job = (
        HostedHarnessJob.no_workspace_objects.filter(id=job_id)
        .values("environment_id", "payload")
        .first()
    )
    if not job:
        return False
    metadata = (job.get("payload") or {}).get("metadata") or {}
    if metadata.get("fake_guest_script") or metadata.get("fake_guest_dispatch_faults"):
        return True
    env_id = job.get("environment_id")
    if env_id is None:
        return False
    parent_payload = (
        HostedHarnessJob.no_workspace_objects.filter(id=env_id)
        .values_list("payload", flat=True)
        .first()
    )
    parent_meta = (
        (parent_payload or {}).get("metadata") or {}
        if isinstance(parent_payload, dict)
        else {}
    )
    return bool(
        parent_meta.get("fake_guest_script")
        or parent_meta.get("fake_guest_dispatch_faults")
    )


def _issue_job_uses_e2e_fake_guest(issue_job_id: str) -> bool:
    from simulate.models import AgentFixIssueJob

    env_id = (
        AgentFixIssueJob.no_workspace_objects.filter(id=issue_job_id)
        .values_list("environment_id", flat=True)
        .first()
    )
    return bool(env_id and _job_uses_e2e_fake_guest(str(env_id)))


def _install_e2e_fake_guest_routing() -> None:
    from django.conf import settings as django_settings

    if (
        getattr(django_settings, "configured", False)
        and str(getattr(django_settings, "HARNESS_GUEST_DRIVER", "")).strip().lower()
        == "fake"
    ):
        return

    from simulate.temporal import client as _temporal_client

    if getattr(_temporal_client, "_e2e_fake_guest_routing_installed", False):
        return

    _orig_start_harness_wf = _temporal_client.start_hosted_harness_gateway_workflow
    _orig_cancel_harness_wf = _temporal_client.cancel_hosted_harness_gateway_workflow
    _orig_running_harness_wf = _temporal_client.hosted_harness_gateway_workflow_running
    _orig_start_fix_issue_wf = _temporal_client.start_agent_fix_issue_workflow

    def _e2e_start_harness_wf(
        job_id: str,
        endpoint_base_url: str,
        max_infrastructure_attempts: int,
        initial_backoff_seconds: float,
        max_backoff_seconds: float,
        allow_completed_replay: bool = True,
    ) -> str:
        if _job_uses_e2e_fake_guest(job_id):
            from simulate.testing.fake_guest.driver import dispatch_fake_guest_workflow

            return dispatch_fake_guest_workflow(
                job_id,
                endpoint_base_url=endpoint_base_url,
                allow_completed_replay=allow_completed_replay,
            )
        return _orig_start_harness_wf(
            job_id,
            endpoint_base_url,
            max_infrastructure_attempts,
            initial_backoff_seconds,
            max_backoff_seconds,
            allow_completed_replay=allow_completed_replay,
        )

    def _e2e_cancel_harness_wf(job_id: str) -> None:
        if _job_uses_e2e_fake_guest(job_id):
            from simulate.testing.fake_guest.driver import signal_fake_guest_cancel

            signal_fake_guest_cancel(job_id)
            return
        _orig_cancel_harness_wf(job_id)

    def _e2e_running_harness_wf(job_id: str) -> bool:
        if _job_uses_e2e_fake_guest(job_id):
            from simulate.testing.fake_guest.driver import (
                is_fake_guest_workflow_running,
            )

            return is_fake_guest_workflow_running(job_id)
        return _orig_running_harness_wf(job_id)

    def _e2e_start_fix_issue_wf(job_id: str) -> str:
        if _issue_job_uses_e2e_fake_guest(job_id):
            from simulate.testing.fake_guest.driver import (
                dispatch_fake_agent_fix_issue_workflow,
            )

            return dispatch_fake_agent_fix_issue_workflow(job_id)
        return _orig_start_fix_issue_wf(job_id)

    _temporal_client.start_hosted_harness_gateway_workflow = _e2e_start_harness_wf
    _temporal_client.cancel_hosted_harness_gateway_workflow = _e2e_cancel_harness_wf
    _temporal_client.hosted_harness_gateway_workflow_running = _e2e_running_harness_wf
    _temporal_client.start_agent_fix_issue_workflow = _e2e_start_fix_issue_wf
    _temporal_client._e2e_fake_guest_routing_installed = True


class E2EFakeGuestRoutingConfig(AppConfig):
    name = __name__
    label = "e2e_fake_guest_routing"

    def ready(self) -> None:
        _install_e2e_fake_guest_routing()


if str(os.environ.get("HARNESS_GUEST_DRIVER", "")).strip().lower() != "fake":
    INSTALLED_APPS.append(f"{__name__}.E2EFakeGuestRoutingConfig")

# Per-run Live View E2E log capture for T17 leak audits (configured by stack launcher).
LIVE_VIEW_BACKEND_LOG_PATH = os.environ.get("LIVE_VIEW_BACKEND_LOG_PATH", "").strip()
LIVE_VIEW_WORKER_LOG_PATH = os.environ.get("LIVE_VIEW_WORKER_LOG_PATH", "").strip()
if LIVE_VIEW_BACKEND_LOG_PATH or LIVE_VIEW_WORKER_LOG_PATH:
    import copy
    from pathlib import Path

    def _can_append_log_file(path_str: str) -> bool:
        if not path_str:
            return False
        try:
            target = Path(path_str)
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("a", encoding="utf-8"):
                pass
        except OSError:
            return False
        return True

    _backend_log_writable = _can_append_log_file(LIVE_VIEW_BACKEND_LOG_PATH)
    _worker_log_writable = _can_append_log_file(LIVE_VIEW_WORKER_LOG_PATH)
    if _backend_log_writable or _worker_log_writable:
        LOGGING = copy.deepcopy(production_settings.LOGGING)
        if _backend_log_writable:
            LOGGING["handlers"]["e2e_live_view_backend"] = {
                "class": "logging.FileHandler",
                "filename": LIVE_VIEW_BACKEND_LOG_PATH,
                "formatter": "structured",
                "encoding": "utf-8",
            }
            for _logger_name in ("", "django", "django_structlog"):
                if _logger_name in LOGGING["loggers"]:
                    LOGGING["loggers"][_logger_name].setdefault("handlers", []).append(
                        "e2e_live_view_backend"
                    )
            if not _worker_log_writable:
                _fg_cfg = LOGGING["loggers"].setdefault(
                    "simulate.testing.fake_guest",
                    {"handlers": ["console"], "level": "INFO", "propagate": True},
                )
                _fg_cfg.setdefault("handlers", []).append("e2e_live_view_backend")
        if _worker_log_writable:
            LOGGING["handlers"]["e2e_live_view_worker"] = {
                "class": "logging.FileHandler",
                "filename": LIVE_VIEW_WORKER_LOG_PATH,
                "formatter": "structured",
                "encoding": "utf-8",
            }
            if not _backend_log_writable and "" in LOGGING["loggers"]:
                LOGGING["loggers"][""].setdefault("handlers", []).append(
                    "e2e_live_view_worker"
                )
            for _worker_logger in (
                "celery",
                "simulate.testing.fake_guest",
                "simulate.tasks",
                "tfc.temporal",
            ):
                _logger_cfg = LOGGING["loggers"].setdefault(
                    _worker_logger,
                    {"handlers": ["console"], "level": "INFO", "propagate": True},
                )
                _logger_cfg.setdefault("handlers", []).append("e2e_live_view_worker")
# Agent evaluations on this unlicensed stack take the direct-provider path
# (ee/evals/llm/agent_evaluator/evaluator.py), which sends the organization's
# saved OpenAI key to OpenAI's API. Here that path reaches mock-llm instead,
# still with the key the organization saved, so SIM-E2E-081 saves one first.
AGENT_EVAL_DIRECT_PROVIDER_URLS = {"openai": "http://mock-llm:8080"}

# Standalone E2E runs the slim backend image (no optional `sandbox` extra and no
# mock-daytona container). Satisfy hosted-runner preflight settings and SDK
# discovery ONLY when E2E_SIMULATE_MOCK_SANDBOX=1 is set in the standalone E2E
# overlay, so Run Plan flows that enqueue jobs in Postgres (SIM-E2E-045,
# SIM-E2E-070, SIM-E2E-090) stay unblocked without weakening production
# preflight or placing DAYTONA_API_KEY in the container environment.
if os.environ.get("E2E_SIMULATE_MOCK_SANDBOX") == "1":
    HOSTED_SANDBOX_PROVIDER = "daytona"
    DAYTONA_API_KEY = "e2e-mock"
    ALK_DAYTONA_SNAPSHOT = "e2e-mock"
    if importlib.util.find_spec("daytona") is None:
        _daytona_stub = types.ModuleType("daytona")
        _daytona_stub.__spec__ = importlib.machinery.ModuleSpec("daytona", None)
        sys.modules["daytona"] = _daytona_stub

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


class E2EAuditLogsPathMiddleware:
    """Leave /api/audit-logs/ to the view's per-organization licence check.

    EEFeatureMiddleware gates that prefix before authentication, so it checks
    the licence with no organization, which the per-organization licence above
    cannot answer. AuditLogListView checks audit_logs again for the selected
    organization, so an ordinary organization still gets 402 there.
    """

    def __init__(self, get_response):
        try:
            from ee.usage.middleware import ee as _ee_middleware
        except ImportError:
            pass
        else:
            _ee_middleware.EE_FEATURE_PATHS.pop("/api/audit-logs/", None)
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)


_E2E_RETELL_FIXTURE_PREFIX = "retell-e2e-secret-"
_e2e_probe_fixture_lock = _threading.Lock()


def _install_e2e_credential_probe_fixture() -> None:
    """Recognise the synthetic Retell key minted by agent-connections-seed.ts
    for SIM-E2E-068 without making live calls to api.retellai.com. All other
    keys still run the real credential probes."""
    with _e2e_probe_fixture_lock:
        from simulate.services import harness_agent_versions as _hav
        from simulate.services import harness_credential_probes as _probes
        from simulate.services.harness_credential_probes import ProbeResult

        if getattr(_hav, "_e2e_probe_fixture_installed", False):
            return
        _orig_probe_values = _hav._probe_values

        def _e2e_probe_values(values):
            retell_key = str((values or {}).get("RETELL_API_KEY") or "").strip()
            if retell_key.startswith(_E2E_RETELL_FIXTURE_PREFIX):
                rest = {k: v for k, v in values.items() if k != "RETELL_API_KEY"}
                results = _orig_probe_values(rest) if rest else []
                return [
                    ProbeResult(
                        provider="retell",
                        label="Retell",
                        aliases=("RETELL_API_KEY",),
                        ok=True,
                        message="Retell accepted RETELL_API_KEY",
                    ),
                    *results,
                ]
            return _orig_probe_values(values)

        _orig_probe_target = _probes.probe_provider_target

        def _e2e_probe_target(connector, target_id, values):
            retell_key = str((values or {}).get("RETELL_API_KEY") or "").strip()
            if retell_key.startswith(_E2E_RETELL_FIXTURE_PREFIX):
                return None
            return _orig_probe_target(connector, target_id, values)

        _hav._probe_values = _e2e_probe_values
        _probes.probe_provider_target = _e2e_probe_target
        _hav._e2e_probe_fixture_installed = True


class E2ECredentialProbeFixtureMiddleware:
    def __init__(self, get_response):
        _install_e2e_credential_probe_fixture()
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)


MIDDLEWARE = [
    "tfc.settings.e2e.E2ECloudBillingMiddleware",
    "tfc.settings.e2e.E2EAuditLogsPathMiddleware",
    "tfc.settings.e2e.E2ECredentialProbeFixtureMiddleware",
    *production_settings.MIDDLEWARE,
]
