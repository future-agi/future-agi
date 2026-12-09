from django.urls import include, path
from rest_framework.routers import DefaultRouter

from agentcc.views.analytics import AgentccAnalyticsViewSet
from agentcc.views.api_key import AgentccAPIKeyViewSet
from agentcc.views.api_key_bulk import APIKeyBulkView
from agentcc.views.blocklist import AgentccBlocklistViewSet
from agentcc.views.cap_daily import CapDailyView
from agentcc.views.console_models import ConsoleModelsView
from agentcc.views.console_run import (
    ConsoleRunAuthorizationsView,
    ConsoleRunSignView,
)
from agentcc.views.custom_property import AgentccCustomPropertySchemaViewSet
from agentcc.views.decision_models import DecisionModelsView
from agentcc.views.email_alert import AgentccEmailAlertViewSet
from agentcc.views.gateway import AgentccGatewayViewSet
from agentcc.views.guardrail_config import AgentccGuardrailConfigViewSet
from agentcc.views.guardrail_feedback import AgentccGuardrailFeedbackViewSet
from agentcc.views.guardrail_policy import AgentccGuardrailPolicyViewSet
from agentcc.views.managed_models import AgentccManagedModelsViewSet
from agentcc.views.org_config import AgentccOrgConfigViewSet
from agentcc.views.org_config_bulk import OrgConfigBulkView
from agentcc.views.provider_credential import AgentccProviderCredentialViewSet
from agentcc.views.request_log import AgentccRequestLogViewSet
from agentcc.views.routing_policy import AgentccRoutingPolicyViewSet
from agentcc.views.session import AgentccSessionViewSet
from agentcc.views.shadow_experiments import (
    AgentccShadowExperimentViewSet,
    AgentccShadowResultViewSet,
)
from agentcc.views.shadow_webhook import ShadowResultWebhookView
from agentcc.views.spend_summary import SpendSummaryView
from agentcc.views.webhook import GatewayWebhookView
from agentcc.views.webhook_outbound import (
    AgentccWebhookEventViewSet,
    AgentccWebhookViewSet,
)

router = DefaultRouter()
router.register(r"gateways", AgentccGatewayViewSet, basename="agentcc-gateway")
router.register(r"api-keys", AgentccAPIKeyViewSet, basename="agentcc-api-key")
router.register(
    r"request-logs", AgentccRequestLogViewSet, basename="agentcc-request-log"
)
router.register(r"analytics", AgentccAnalyticsViewSet, basename="agentcc-analytics")
router.register(r"org-configs", AgentccOrgConfigViewSet, basename="agentcc-org-config")
router.register(
    r"guardrail-policies",
    AgentccGuardrailPolicyViewSet,
    basename="agentcc-guardrail-policy",
)
router.register(r"blocklists", AgentccBlocklistViewSet, basename="agentcc-blocklist")
router.register(
    r"guardrail-configs",
    AgentccGuardrailConfigViewSet,
    basename="agentcc-guardrail-config",
)
router.register(
    r"guardrail-feedback",
    AgentccGuardrailFeedbackViewSet,
    basename="agentcc-guardrail-feedback",
)
router.register(r"sessions", AgentccSessionViewSet, basename="agentcc-session")
router.register(r"webhooks", AgentccWebhookViewSet, basename="agentcc-webhook")
router.register(
    r"webhook-events", AgentccWebhookEventViewSet, basename="agentcc-webhook-event"
)
router.register(
    r"custom-properties",
    AgentccCustomPropertySchemaViewSet,
    basename="agentcc-custom-property",
)
router.register(
    r"routing-policies", AgentccRoutingPolicyViewSet, basename="agentcc-routing-policy"
)
router.register(
    r"email-alerts", AgentccEmailAlertViewSet, basename="agentcc-email-alert"
)
router.register(
    r"shadow-experiments",
    AgentccShadowExperimentViewSet,
    basename="agentcc-shadow-experiment",
)
router.register(
    r"shadow-results", AgentccShadowResultViewSet, basename="agentcc-shadow-result"
)
router.register(
    r"provider-credentials",
    AgentccProviderCredentialViewSet,
    basename="agentcc-provider-credential",
)
router.register(
    r"managed-models",
    AgentccManagedModelsViewSet,
    basename="agentcc-managed-models",
)

urlpatterns = [
    path(
        "decisions/models/",
        DecisionModelsView.as_view(),
        name="agentcc-decision-models",
    ),
    path("console-models/", ConsoleModelsView.as_view(), name="agentcc-console-models"),
    path(
        "console-run/authorizations/",
        ConsoleRunAuthorizationsView.as_view(),
        name="agentcc-console-run-authorizations",
    ),
    path(
        "console-run/sign/",
        ConsoleRunSignView.as_view(),
        name="agentcc-console-run-sign",
    ),
    path("webhook/logs/", GatewayWebhookView.as_view(), name="agentcc-webhook-logs"),
    path(
        "webhook/shadow-results/",
        ShadowResultWebhookView.as_view(),
        name="agentcc-webhook-shadow-results",
    ),
    path(
        "org-configs/bulk/", OrgConfigBulkView.as_view(), name="agentcc-org-config-bulk"
    ),
    path("api-keys/bulk/", APIKeyBulkView.as_view(), name="agentcc-api-key-bulk"),
    path("spend-summary/", SpendSummaryView.as_view(), name="agentcc-spend-summary"),
    path("caps/daily/", CapDailyView.as_view(), name="agentcc-cap-daily"),
    # One module per console concern. They come before the router so that a
    # detail route such as analytics/<pk>/ cannot shadow an explicit path.
    path("", include("agentcc.urls_billing")),
    # EE's r2.1b settled-entry stream (FA-8a); EE's service credential only.
    path("", include("agentcc.urls_settled_entries")),
    path("", include("agentcc.urls_catalog")),
    path("", include("agentcc.urls_policy")),
    path("", include("agentcc.urls_analytics_v2")),
    path("", include("agentcc.urls_playground")),
    path("", include("agentcc.urls_capabilities")),
    # MCP era (lane M3). /.well-known/ lives at the site root, in tfc/urls.py.
    path("", include("agentcc.urls_mcp_credentials")),
    path("", include("agentcc.urls_mcp_toolcalls")),
    path("", include("agentcc.urls_siem")),
    path("", include("agentcc.urls_mcp_revisions")),
    path("", include("agentcc.urls_mcp_approvals")),
    path("", include("agentcc.urls_mcp_connect")),
    path("", include("agentcc.urls_hosted_connect")),
    path("", include("agentcc.urls_hosted_connect_accounts")),
    path("", include("agentcc.urls_mcp_oauth")),
    path("", include("agentcc.urls_mcp_registry")),
    path("", include("agentcc.urls_mcp_doctor")),
    path("", include("agentcc.urls_mcp_review_pack")),
    path("", include("agentcc.urls_mcp_policy")),
    path("", include("agentcc.urls_mcp_vendors")),
    # Omega EE's provisioning API (CN22a, agent mode): EE's per-org service
    # credential calls ensure, detach and the agent-key routes; an Owner or
    # Admin manages that credential. Mounted in the CW2 integration after
    # CN22 R3 (gateway_url_not_public in CN5's v1), R4 (Helm sets
    # AGENTCC_GATEWAY_PUBLIC_URL) and one live run through the real gateway.
    path("", include("agentcc.urls_mcp_service_provisioning")),
    path("", include("agentcc.urls_run_envelope")),
    path("", include("agentcc.urls_identity")),
    path("", include("agentcc.urls_importers")),
    path("", include("agentcc.urls_enterprise_evidence")),
    path("", include("agentcc.urls_budgets")),
    path("", include("agentcc.urls_memory")),
    # Connectors (CONNECTORS-PLAN CN9): the catalog and add-from-catalog
    # routes, ahead of the router. Mounted by CN-ADD (MCP-APPS-PLAN 2.3):
    # an add lists the provider's tools through the gateway's probe with the
    # org's own key and sets each tool's posture from its annotations, so
    # every vendor MCP provider of the real catalog whose key goes in a
    # header, alone, is addable (test_connector_catalog.py pins the set).
    # A key in a query parameter or a URL variable waits for a probe that
    # places it as the push does, with CN8-IR-2 (agentcc-mcpmock witnesses
    # the placement); OAuth waits for M25x and CN24.
    path("", include("agentcc.urls_connector_catalog")),
    # The organization's own OAuth clients (CN11): read by the connect flow
    # through CN3's resolver (mcp_connect_clients), so a connect signs in
    # through the client an Owner or Admin stores here.
    path("", include("agentcc.urls_connector_oauth_clients")),
    # Connected Accounts (BYO API-key + OAuth2 account pools) proxy to Go Gateway.
    path("", include("agentcc.urls_account_pools")),
    *router.urls,
]
