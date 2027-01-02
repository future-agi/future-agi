export const API_CONTRACT_EXCEPTION_STATUSES = Object.freeze({
  ACTIVE_UNCONTRACTED: "active_uncontracted",
  DEPRECATED_DEAD_REFERENCE: "deprecated_dead_reference",
  ENTERPRISE_CONTRACT_PENDING: "enterprise_contract_pending",
});

// Keep this manifest to APIs intentionally outside the generated Management
// API contract. New frontend API calls must use apiPath(...).
const NEXT_WORKSPACE_API_STEP =
  "Regenerate swagger.json and the API surface once the backend views merge, switch to apiPath(), and remove these entries.";

const NEXT_GATEWAY_API_STEP =
  "Regenerate swagger.json and the API surface once the gateway backend routes merge, switch to apiPath(), and remove these entries.";

const gatewayException = (reason) =>
  Object.freeze({
    group: "agentcc",
    status: API_CONTRACT_EXCEPTION_STATUSES.ACTIVE_UNCONTRACTED,
    reason,
    next: NEXT_GATEWAY_API_STEP,
  });

const GATEWAY_ACCOUNT_POOLS = gatewayException(
  "AI Gateway account-pool model discovery and test routes; backend Swagger regeneration pending.",
);

const GATEWAY_USAGE_LIMITS = gatewayException(
  "AI Gateway live usage and limits of a connected account or an API key, and removal of a saved OAuth client; backend routes and Swagger pending.",
);

const modelHubException = (reason) =>
  Object.freeze({
    group: "model-hub",
    status: API_CONTRACT_EXCEPTION_STATUSES.ACTIVE_UNCONTRACTED,
    reason,
    next: NEXT_WORKSPACE_API_STEP,
  });

const MODEL_HUB_EXPERIMENTS = modelHubException(
  "Experiment run-control and frozen results routes not yet in backend Swagger.",
);

export const API_CONTRACT_EXCEPTIONS = Object.freeze({
  "/accounts/organization/audit-logs/": Object.freeze({
    group: "accounts",
    status: API_CONTRACT_EXCEPTION_STATUSES.ACTIVE_UNCONTRACTED,
    reason:
      "Organization audit log reader; the backend view opts out of Swagger (swagger_schema = None).",
    next: "Add a Swagger schema to OrganizationAuditLogListAPIView, regenerate swagger.json and the API surface, switch to apiPath(), and remove this entry.",
  }),
  "/accounts/omega/session-exchange/": Object.freeze({
    group: "accounts",
    status: API_CONTRACT_EXCEPTION_STATUSES.ACTIVE_UNCONTRACTED,
    reason: "Agent workspace session-exchange endpoint; backend PR pending.",
    next: NEXT_WORKSPACE_API_STEP,
  }),
  "/agentcc/mcp-oauth/.well-known/openid-configuration": Object.freeze({
    group: "agentcc",
    status: API_CONTRACT_EXCEPTION_STATUSES.ACTIVE_UNCONTRACTED,
    reason:
      "RFC 8414 metadata of the AI Gateway MCP OAuth authorization server (agentcc/urls_mcp_oauth.py), a public discovery document outside the Management API.",
    next: "Keep outside apiPath(): discovery documents are not part of the generated Management API contract; switch to apiPath() only if the backend adds it to swagger.json.",
  }),
  "/agentcc/account-pools/models": GATEWAY_ACCOUNT_POOLS,
  "/agentcc/account-pools/test": GATEWAY_ACCOUNT_POOLS,
  "/agentcc/account-pools/models/refresh": GATEWAY_ACCOUNT_POOLS,
  "/agentcc/account-pools/oauth/client-config/{provider}/":
    GATEWAY_USAGE_LIMITS,
  "/falcon-ai/files/{file_id}/": Object.freeze({
    group: "falcon-ai",
    status: API_CONTRACT_EXCEPTION_STATUSES.ACTIVE_UNCONTRACTED,
    reason:
      "Download of a file that was attached in Falcon AI; the backend view opts out of Swagger (swagger_schema = None).",
    next: "Add a Swagger schema to FileDownloadView, regenerate swagger.json and the API surface, switch to apiPath(), and remove this entry.",
  }),
  "/model-hub/experiments/v2/{experiment_id}/frozen-results/":
    MODEL_HUB_EXPERIMENTS,
  "/model-hub/experiments/v2/{experiment_id}/frozen-results/{snapshot_id}/":
    MODEL_HUB_EXPERIMENTS,
  "/simulate/api/rl-access/ready/{suite_release_id}/": Object.freeze({
    group: "simulate",
    status: API_CONTRACT_EXCEPTION_STATUSES.ACTIVE_UNCONTRACTED,
    reason:
      "Ready environment RL access reader (ReadyRlAccessView); the backend view opts out of Swagger (swagger_schema = None).",
    next: "Add a Swagger schema to ReadyRlAccessView, regenerate swagger.json and the API surface, switch to apiPath(), and remove this entry.",
  }),
});
