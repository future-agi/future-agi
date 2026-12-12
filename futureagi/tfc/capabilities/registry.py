from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class ExecutionLocation(StrEnum):
    LOCAL = "local"
    FUTUREAGI_SERVICE = "futureagi_service"
    HYBRID = "hybrid"


class GraceBehavior(StrEnum):
    ALLOWED = "allowed"
    DENIED = "denied"


class AirGapBehavior(StrEnum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    DEGRADED = "degraded"


@dataclass(frozen=True)
class FeatureDefinition:
    id: str
    display_name: str
    oss_baseline: bool
    requires_license: bool
    execution_location: ExecutionLocation
    # Two-tier gating: requires_license=True features are cloud-plan products
    # by default and run FREE on self-hosted deployments (OSS or EE, any
    # license state). Setting oss_locked=True additionally requires a valid
    # license off-cloud — reserved for managed compute, the error feed,
    # Instant eval, Insights, Epoch (fix_my_agent), and Enterprise security /
    # governance / retention / privacy features.
    oss_locked: bool = False
    required_service: str | None = None
    metering_dimension: str | None = None
    air_gap_behavior: AirGapBehavior = AirGapBehavior.AVAILABLE
    allowed_during_grace: bool = True
    quota_key: str | None = None
    # A hosted Omega product under controlled rollout (READINESS 3.13, 1.10): its decision is the
    # rollout step in service.check() (omega_rollout), combined by AND with any plan row, never the
    # license path. The product id is omega_rollout.products' (console, sandboxes, ...).
    rollout_product: str | None = None
    # One part of a hosted Omega product that is shown only when it works today (omega_rollout
    # readiness: a released CLI command, a configured Hub checker). Decided by readiness alone, for
    # every org; the part's product keeps its own rollout gate.
    readiness_part: str | None = None


# --- OSS Baseline Features (always available, may have quota) ---

FEATURE_KNOWLEDGE_BASE = FeatureDefinition(
    id="knowledge_base",
    display_name="Knowledge Bases",
    oss_baseline=True,
    requires_license=False,
    execution_location=ExecutionLocation.LOCAL,
)

FEATURE_REVIEW_WORKFLOW = FeatureDefinition(
    id="review_workflow",
    display_name="Review Workflows",
    oss_baseline=True,
    requires_license=False,
    execution_location=ExecutionLocation.LOCAL,
)

FEATURE_TRACE_INGESTION = FeatureDefinition(
    id="trace_ingestion",
    display_name="Trace Ingestion",
    oss_baseline=True,
    requires_license=False,
    execution_location=ExecutionLocation.LOCAL,
    quota_key="traces_monthly",
)

FEATURE_GATEWAY_REQUESTS = FeatureDefinition(
    id="gateway_requests",
    display_name="Gateway Requests",
    oss_baseline=True,
    requires_license=False,
    execution_location=ExecutionLocation.LOCAL,
    quota_key="gateway_requests_monthly",
)

# --- Enterprise Features (require valid license) ---

FEATURE_FALCON_AI = FeatureDefinition(
    id="falcon_ai",
    oss_locked=True,
    display_name="Falcon AI",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.FUTUREAGI_SERVICE,
    required_service="falcon",
    metering_dimension="managed_ai_credits_monthly",
    air_gap_behavior=AirGapBehavior.UNAVAILABLE,
)

FEATURE_TURING_MODELS = FeatureDefinition(
    id="turing_models",
    oss_locked=True,
    display_name="Turing Models",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.FUTUREAGI_SERVICE,
    required_service="turing",
    metering_dimension="managed_ai_credits_monthly",
    air_gap_behavior=AirGapBehavior.UNAVAILABLE,
)

# Jev runs on the org's own TypeSafe key (Settings -> AI Providers), so no
# FutureAGI service or managed credits are involved; it still needs TypeSafe.
# Community: every self-hosted install runs it, licensed or not. It stays a
# paid feature so Cloud resolves it through the plan (has_jev_models).
FEATURE_JEV_MODELS = FeatureDefinition(
    id="jev_models",
    display_name="Jev Models",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.LOCAL,
    air_gap_behavior=AirGapBehavior.UNAVAILABLE,
)

FEATURE_PROTECT = FeatureDefinition(
    id="protect",
    oss_locked=True,
    display_name="Protect",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.FUTUREAGI_SERVICE,
    required_service="protect",
    metering_dimension="managed_ai_credits_monthly",
    air_gap_behavior=AirGapBehavior.UNAVAILABLE,
)

FEATURE_VOICE_SIM = FeatureDefinition(
    id="voice_sim",
    display_name="Voice Simulation",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.HYBRID,
    required_service="voice",
    metering_dimension="voice_minutes_monthly",
    air_gap_behavior=AirGapBehavior.UNAVAILABLE,
)

FEATURE_AGENTIC_EVAL = FeatureDefinition(
    id="agentic_eval",
    display_name="Agentic Evaluations",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.LOCAL,
)

FEATURE_SYNTHETIC_DATA = FeatureDefinition(
    id="synthetic_data",
    display_name="Synthetic Data",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.LOCAL,
)

FEATURE_SCENARIOS = FeatureDefinition(
    id="scenarios",
    display_name="Scenarios",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.LOCAL,
)

FEATURE_ERROR_FEED = FeatureDefinition(
    id="error_feed",
    oss_locked=True,
    display_name="Error Feed",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.LOCAL,
)

# Instant eval and Insights are Enterprise-only, like the error feed:
# self-hosted needs a licence that lists them, Cloud a plan that does.
FEATURE_INSTANT_EVAL = FeatureDefinition(
    id="instant_eval",
    oss_locked=True,
    display_name="Instant eval",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.LOCAL,
)

FEATURE_INSIGHTS = FeatureDefinition(
    id="insights",
    oss_locked=True,
    display_name="Insights",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.LOCAL,
)

FEATURE_FIX_MY_AGENT = FeatureDefinition(
    id="fix_my_agent",
    oss_locked=True,
    display_name="Epoch",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.LOCAL,
)

FEATURE_OPTIMIZATION = FeatureDefinition(
    id="optimization",
    display_name="Optimization",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.LOCAL,
)

FEATURE_SCIM = FeatureDefinition(
    id="scim",
    oss_locked=True,
    display_name="SCIM",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.LOCAL,
)

FEATURE_SAML_SSO = FeatureDefinition(
    id="saml_sso",
    display_name="SAML SSO",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.LOCAL,
)

FEATURE_PROJECT_RBAC = FeatureDefinition(
    id="project_rbac",
    oss_locked=True,
    display_name="Project RBAC",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.LOCAL,
)

FEATURE_CUSTOM_ROLES = FeatureDefinition(
    id="custom_roles",
    oss_locked=True,
    display_name="Custom Roles",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.LOCAL,
)

FEATURE_AUDIT_LOGS = FeatureDefinition(
    id="audit_logs",
    oss_locked=True,
    display_name="Audit Logs",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.LOCAL,
)

FEATURE_DATA_MASKING = FeatureDefinition(
    id="data_masking",
    oss_locked=True,
    display_name="Data Masking",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.LOCAL,
)

FEATURE_CUSTOM_BRAND = FeatureDefinition(
    id="custom_brand",
    oss_locked=True,
    display_name="Custom Branding",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.LOCAL,
)

FEATURE_EXTENDED_RETENTION = FeatureDefinition(
    id="extended_retention",
    oss_locked=True,
    display_name="Extended Retention",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.LOCAL,
)

FEATURE_DEDICATED_SUPPORT = FeatureDefinition(
    id="dedicated_support",
    oss_locked=True,
    display_name="Dedicated Support",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.LOCAL,
    air_gap_behavior=AirGapBehavior.UNAVAILABLE,
)

FEATURE_AGREEMENT_METRICS = FeatureDefinition(
    id="agreement_metrics",
    display_name="Agreement Metrics",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.LOCAL,
)

FEATURE_REQUIRED_LABELS = FeatureDefinition(
    id="required_labels",
    display_name="Required Labels",
    oss_baseline=False,
    requires_license=True,
    execution_location=ExecutionLocation.LOCAL,
)


# --- Hosted Omega products (controlled rollout, READINESS 3.13) ---
# Not plan features and not license features: each ships dark and enters each stage by a server-side
# rollout flag. `/api/capabilities/` reports them with PRODUCT_NOT_ADMITTED or PRODUCT_PAUSED.


def _omega_product(product: str, display_name: str) -> FeatureDefinition:
    return FeatureDefinition(
        id=f"omega_{product}",
        display_name=display_name,
        oss_baseline=False,
        requires_license=False,
        execution_location=ExecutionLocation.FUTUREAGI_SERVICE,
        air_gap_behavior=AirGapBehavior.UNAVAILABLE,
        rollout_product=product,
    )


FEATURE_OMEGA_CONSOLE = _omega_product("console", "Omega Console")
FEATURE_OMEGA_SANDBOXES = _omega_product("sandboxes", "Sandboxes")
FEATURE_OMEGA_DEPLOYMENTS = _omega_product("deployments", "Deployments")
FEATURE_OMEGA_STUDIO_TAB = _omega_product("studio_tab", "Studio")
FEATURE_OMEGA_HUB = _omega_product("hub", "Omega Hub")


# --- Parts of the hosted Omega products, shown only when they work today (omega_rollout.readiness) ---
# A declared part answers PRODUCT_NOT_ADMITTED until it is released, so the UI hides it. An observed
# part (hub_publish) answers SERVICE_UNAVAILABLE until it is usable: its screens stay and say why.


def _omega_part(part: str, display_name: str) -> FeatureDefinition:
    return FeatureDefinition(
        id=f"omega_part_{part}",
        display_name=display_name,
        oss_baseline=False,
        requires_license=False,
        execution_location=ExecutionLocation.FUTUREAGI_SERVICE,
        air_gap_behavior=AirGapBehavior.UNAVAILABLE,
        readiness_part=part,
    )


FEATURE_OMEGA_PART_HUB_CLI = _omega_part("hub_cli", "Omega Hub from the CLI")
FEATURE_OMEGA_PART_HUB_PUBLISH = _omega_part("hub_publish", "Publish to the Omega Hub")
FEATURE_OMEGA_PART_DEPLOY_CLI = _omega_part("deploy_cli", "Deploy from the CLI")
FEATURE_OMEGA_PART_DEPLOYMENT_STUDIO = _omega_part(
    "deployment_studio", "Open a deployment in Studio"
)
# The parity program's hide switches (omega_rollout/readiness.py SWITCH_PARTS).
FEATURE_OMEGA_PART_DEPLOY_NO_DOWNTIME = _omega_part(
    "deploy_no_downtime", "Revision switches without downtime"
)
FEATURE_OMEGA_PART_DEPLOY_LANGGRAPH_JS = _omega_part(
    "deploy_langgraph_js", "Deploy LangGraph.js projects"
)
FEATURE_OMEGA_PART_SDK_PYTHON = _omega_part("sdk_python", "Python SDK published")
FEATURE_OMEGA_PART_SDK_TYPESCRIPT = _omega_part(
    "sdk_typescript", "TypeScript SDK published"
)
FEATURE_OMEGA_PART_HOSTED_SANDBOXES = _omega_part(
    "hosted_sandboxes", "Sandboxes on hosted Future AGI"
)
FEATURE_OMEGA_PART_HOSTED_DEPLOYMENTS = _omega_part(
    "hosted_deployments", "Deployments on hosted Future AGI"
)
# The managed learning service's parts (omega_rollout/readiness.py LEARNING_PARTS).
FEATURE_OMEGA_PART_AGENT_OBSERVE = _omega_part(
    "agent_observe", "An Observe project for each Console agent"
)
FEATURE_OMEGA_PART_LEARNING_CURVES = _omega_part(
    "learning_curves", "Learning curves for each Console agent"
)

_ALL_FEATURES: tuple[FeatureDefinition, ...] = (
    FEATURE_KNOWLEDGE_BASE,
    FEATURE_REVIEW_WORKFLOW,
    FEATURE_TRACE_INGESTION,
    FEATURE_GATEWAY_REQUESTS,
    FEATURE_FALCON_AI,
    FEATURE_TURING_MODELS,
    FEATURE_PROTECT,
    FEATURE_VOICE_SIM,
    FEATURE_AGENTIC_EVAL,
    FEATURE_SYNTHETIC_DATA,
    FEATURE_SCENARIOS,
    FEATURE_ERROR_FEED,
    FEATURE_INSTANT_EVAL,
    FEATURE_INSIGHTS,
    FEATURE_FIX_MY_AGENT,
    FEATURE_OPTIMIZATION,
    FEATURE_SCIM,
    FEATURE_SAML_SSO,
    FEATURE_PROJECT_RBAC,
    FEATURE_CUSTOM_ROLES,
    FEATURE_AUDIT_LOGS,
    FEATURE_DATA_MASKING,
    FEATURE_CUSTOM_BRAND,
    FEATURE_EXTENDED_RETENTION,
    FEATURE_DEDICATED_SUPPORT,
    FEATURE_AGREEMENT_METRICS,
    FEATURE_REQUIRED_LABELS,
    FEATURE_OMEGA_CONSOLE,
    FEATURE_OMEGA_SANDBOXES,
    FEATURE_OMEGA_DEPLOYMENTS,
    FEATURE_OMEGA_STUDIO_TAB,
    FEATURE_OMEGA_HUB,
    FEATURE_OMEGA_PART_HUB_CLI,
    FEATURE_OMEGA_PART_HUB_PUBLISH,
    FEATURE_OMEGA_PART_DEPLOY_CLI,
    FEATURE_OMEGA_PART_DEPLOYMENT_STUDIO,
    FEATURE_OMEGA_PART_DEPLOY_NO_DOWNTIME,
    FEATURE_OMEGA_PART_DEPLOY_LANGGRAPH_JS,
    FEATURE_OMEGA_PART_SDK_PYTHON,
    FEATURE_OMEGA_PART_SDK_TYPESCRIPT,
    FEATURE_OMEGA_PART_HOSTED_SANDBOXES,
    FEATURE_OMEGA_PART_HOSTED_DEPLOYMENTS,
    FEATURE_OMEGA_PART_AGENT_OBSERVE,
    FEATURE_OMEGA_PART_LEARNING_CURVES,
    FEATURE_JEV_MODELS,
)


FEATURE_REGISTRY: dict[str, FeatureDefinition] = {f.id: f for f in _ALL_FEATURES}


OSS_BASELINE_FEATURES: frozenset[str] = frozenset(
    f.id for f in _ALL_FEATURES if f.oss_baseline
)

PAID_FEATURES: frozenset[str] = frozenset(
    f.id for f in _ALL_FEATURES if f.requires_license
)

# Paid features that stay license-gated even off-cloud (managed compute,
# Error Feed, Instant eval, Insights, Epoch, and Enterprise security /
# governance / retention / privacy features). Everything else in
# PAID_FEATURES, Jev included, is free on self-hosted.
OSS_LOCKED_FEATURES: frozenset[str] = frozenset(
    f.id for f in _ALL_FEATURES if f.oss_locked
)

MANAGED_SERVICE_FEATURES: frozenset[str] = frozenset(
    f.id
    for f in _ALL_FEATURES
    if f.execution_location == ExecutionLocation.FUTUREAGI_SERVICE
    and f.rollout_product is None
    and f.readiness_part is None
)

# The hosted Omega products, decided by the rollout step.
ROLLOUT_FEATURES: frozenset[str] = frozenset(
    f.id for f in _ALL_FEATURES if f.rollout_product is not None
)

# Parts of those products, decided by readiness.
READINESS_FEATURES: frozenset[str] = frozenset(
    f.id for f in _ALL_FEATURES if f.readiness_part is not None
)


def get_feature(feature_id: str) -> FeatureDefinition | None:
    return FEATURE_REGISTRY.get(feature_id)


def is_registered(feature_id: str) -> bool:
    return feature_id in FEATURE_REGISTRY
