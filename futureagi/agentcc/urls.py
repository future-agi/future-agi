from django.urls import include, path
from rest_framework.routers import DefaultRouter

from agentcc.urls_account_pools import urlpatterns as account_pools_urlpatterns
from agentcc.urls_connector_catalog import urlpatterns as connector_catalog_urlpatterns
from agentcc.urls_connector_oauth_clients import (
    urlpatterns as connector_oauth_clients_urlpatterns,
)
from agentcc.urls_hosted_connect import urlpatterns as hosted_connect_urlpatterns
from agentcc.urls_hosted_connect_accounts import (
    urlpatterns as hosted_connect_accounts_urlpatterns,
)
from agentcc.urls_mcp_analytics import urlpatterns as mcp_analytics_urlpatterns
from agentcc.urls_mcp_approvals import urlpatterns as mcp_approvals_urlpatterns
from agentcc.urls_mcp_connect import urlpatterns as mcp_connect_urlpatterns
from agentcc.urls_mcp_credentials import urlpatterns as mcp_credentials_urlpatterns
from agentcc.urls_mcp_registry import urlpatterns as mcp_registry_urlpatterns
from agentcc.urls_mcp_revisions import urlpatterns as mcp_revisions_urlpatterns
from agentcc.urls_mcp_toolcalls import urlpatterns as mcp_toolcalls_urlpatterns
from agentcc.urls_mcp_vendors import urlpatterns as mcp_vendors_urlpatterns
from agentcc.urls_siem import urlpatterns as siem_urlpatterns
from agentcc.views.agent_runs import AgentccAgentRunViewSet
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
from agentcc.views.managed_tool_pricing import ManagedToolPriceCardsInternalView
from agentcc.views.managed_tool_usage import (
    ManagedToolSettingsView,
    ManagedToolUsageView,
)
from agentcc.views.mcp_internal_tool_prices import ManagedToolPriceRatesInternalView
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
router.register(r"agent-runs", AgentccAgentRunViewSet, basename="agentcc-agent-run")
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
    path(
        "console-models/",
        ConsoleModelsView.as_view(),
        name="agentcc-console-models",
    ),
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
    path("spend-summary/", SpendSummaryView.as_view(), name="agentcc-spend-summary"),
    path("caps/daily/", CapDailyView.as_view(), name="agentcc-cap-daily"),
    path(
        "internal/mcp/tool-price-cards/",
        ManagedToolPriceCardsInternalView.as_view(),
        name="agentcc-internal-mcp-tool-price-cards",
    ),
    path(
        "internal/mcp/tool-price-rates/",
        ManagedToolPriceRatesInternalView.as_view(),
        name="agentcc-internal-mcp-tool-price-rates",
    ),
    path(
        "managed-tools/usage/",
        ManagedToolUsageView.as_view(),
        name="agentcc-managed-tools-usage",
    ),
    path(
        "managed-tools/settings/",
        ManagedToolSettingsView.as_view(),
        name="agentcc-managed-tools-settings",
    ),
    *mcp_analytics_urlpatterns,
    *mcp_approvals_urlpatterns,
    *mcp_connect_urlpatterns,
    *hosted_connect_urlpatterns,
    *hosted_connect_accounts_urlpatterns,
    *mcp_credentials_urlpatterns,
    path("", include("agentcc.urls_mcp_oauth")),
    *mcp_registry_urlpatterns,
    *mcp_revisions_urlpatterns,
    *mcp_toolcalls_urlpatterns,
    *connector_catalog_urlpatterns,
    *connector_oauth_clients_urlpatterns,
    *mcp_vendors_urlpatterns,
    path("", include("agentcc.urls_mcp_service_provisioning")),
    *account_pools_urlpatterns,
    path(
        "decisions/models/",
        DecisionModelsView.as_view(),
        name="agentcc-decision-models",
    ),
    *siem_urlpatterns,
    path("", include("agentcc.urls_billing")),
    # Settled-entry stream for enterprise billing service credentials.
    path("", include("agentcc.urls_settled_entries")),
    *router.urls,
]
