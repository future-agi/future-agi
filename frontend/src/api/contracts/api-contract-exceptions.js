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

const GATEWAY_MCP = gatewayException(
  "AI Gateway MCP management, approvals, credentials, tool calls, and registry API; backend Swagger regeneration pending.",
);
const GATEWAY_SIEM = gatewayException(
  "AI Gateway SIEM destinations and delivery log API; backend Swagger regeneration pending.",
);
const GATEWAY_CONNECTORS = gatewayException(
  "AI Gateway connectors catalog and OAuth client API; backend Swagger regeneration pending.",
);
const GATEWAY_MODELS_LOGS = gatewayException(
  "AI Gateway managed models, playground stream, account pools analytics, and request-log volume API; backend Swagger regeneration pending.",
);
const GATEWAY_ACCOUNT_POOLS = gatewayException(
  "AI Gateway account-pool model discovery and test routes; backend Swagger regeneration pending.",
);
const GATEWAY_BILLING_CREDITS = gatewayException(
  "AI Gateway managed-credits billing summary route; dev does not serve /agentcc/managed-credits/ yet (tracked in #11757).",
);
const GATEWAY_PROVIDER_CREDENTIAL_TEST = gatewayException(
  "AI Gateway provider credential test route (/agentcc/provider-credentials/{id}/test/); tracked backend endpoint work in #11723.",
);

const GATEWAY_CONSOLE_MODELS = gatewayException(
  "Agent workspace Console model list and run-authorization API; backend PR pending.",
);

const ACCOUNTS_STEP_UP = Object.freeze({
  group: "accounts",
  status: API_CONTRACT_EXCEPTION_STATUSES.ACTIVE_UNCONTRACTED,
  reason:
    "Agent workspace step-up re-auth (password and passkey) endpoints; backend PR pending.",
  next: NEXT_WORKSPACE_API_STEP,
});

const modelHubException = (reason) =>
  Object.freeze({
    group: "model-hub",
    status: API_CONTRACT_EXCEPTION_STATUSES.ACTIVE_UNCONTRACTED,
    reason,
    next: NEXT_WORKSPACE_API_STEP,
  });

const MODEL_HUB_EXPERIMENTS = modelHubException(
  "Experiment run-control, frozen results, and pairwise judge routes not yet in backend Swagger.",
);
const MODEL_HUB_DATASETS = modelHubException(
  "Dataset classification, schema, transfer, trace-runs, and result-review routes not yet in backend Swagger.",
);
const MODEL_HUB_EVALS = modelHubException(
  "Eval mapping preview, DAG inputs, and composite jury config/report routes not yet in backend Swagger.",
);
const MODEL_HUB_ENDPOINTS = modelHubException(
  "Run source endpoint test route not yet in backend Swagger.",
);

export const API_CONTRACT_EXCEPTIONS = Object.freeze({
  "/accounts/omega/session-exchange/": Object.freeze({
    group: "accounts",
    status: API_CONTRACT_EXCEPTION_STATUSES.ACTIVE_UNCONTRACTED,
    reason: "Agent workspace session-exchange endpoint; backend PR pending.",
    next: NEXT_WORKSPACE_API_STEP,
  }),
  "/accounts/step-up/password/": ACCOUNTS_STEP_UP,
  "/accounts/step-up/passkey/options/": ACCOUNTS_STEP_UP,
  "/accounts/step-up/passkey/": ACCOUNTS_STEP_UP,
  "/agentcc/console-run/authorizations/": GATEWAY_CONSOLE_MODELS,
  "/agentcc/gateways/{id}/test-playground-stream/": GATEWAY_MODELS_LOGS,
  "/agentcc/managed-models/": GATEWAY_MODELS_LOGS,
  "/agentcc/managed-models/catalog/": GATEWAY_MODELS_LOGS,
  "/agentcc/gateways/{id}/mcp-served-tools/": GATEWAY_MCP,
  "/agentcc/mcp/approvals/": GATEWAY_MCP,
  "/agentcc/mcp/approvals/{approval_id}/": GATEWAY_MCP,
  "/agentcc/mcp/approvals/{approval_id}/decision/": GATEWAY_MCP,
  "/agentcc/mcp/tool-calls/": GATEWAY_MCP,
  "/agentcc/mcp/tool-calls/export/": GATEWAY_MCP,
  "/agentcc/mcp/tool-calls/{pk}/": GATEWAY_MCP,
  "/agentcc/mcp/connect/": GATEWAY_MCP,
  "/agentcc/mcp/connect/{server_id}/tools/": GATEWAY_MCP,
  "/agentcc/mcp/connect/{server_id}/start/": GATEWAY_MCP,
  "/agentcc/mcp/credentials/": GATEWAY_MCP,
  "/agentcc/mcp/credentials/{credential_id}/": GATEWAY_MCP,
  "/agentcc/mcp/credentials/{credential_id}/rotate/": GATEWAY_MCP,
  "/agentcc/mcp/probe/": GATEWAY_MCP,
  "/agentcc/gateways/{gateway_id}/mcp-analytics/": GATEWAY_MCP,
  "/agentcc/mcp/analytics/": GATEWAY_MCP,
  "/agentcc/siem/destinations/": GATEWAY_SIEM,
  "/agentcc/siem/destinations/test-connection/": GATEWAY_SIEM,
  "/agentcc/siem/destinations/{id}/": GATEWAY_SIEM,
  "/agentcc/siem/deliveries/": GATEWAY_SIEM,
  "/agentcc/siem/deliveries/{id}/retry/": GATEWAY_SIEM,
  "/agentcc/siem/deliveries/{id}/discard/": GATEWAY_SIEM,
  "/agentcc/connectors/oauth-clients/": GATEWAY_CONNECTORS,
  "/agentcc/connectors/oauth-clients/{credential_id}/": GATEWAY_CONNECTORS,
  "/agentcc/connectors/apps/{app_id}/add/": GATEWAY_CONNECTORS,
  "/agentcc/connectors/apps/{app_id}/connection/": GATEWAY_CONNECTORS,
  "/agentcc/connectors/apps/{app_id}/oauth/": GATEWAY_CONNECTORS,
  "/agentcc/connectors/apps/{app_id}/oauth/discovery/": GATEWAY_CONNECTORS,
  "/agentcc/request-logs/volume/": GATEWAY_MODELS_LOGS,
  "/agentcc/mcp/runs/{run_id}/guard/": GATEWAY_MCP,
  "/agentcc/mcp/runs/{run_id}/stop/": GATEWAY_MCP,
  "/agentcc/mcp/runs/{run_id}/resume/": GATEWAY_MCP,
  "/agentcc/mcp-oauth/consent/{request_id}/": GATEWAY_MCP,
  "/agentcc/mcp-oauth/consents/": GATEWAY_MCP,
  "/agentcc/mcp-oauth/consents/{id}/": GATEWAY_MCP,
  "/agentcc/mcp/revisions/": GATEWAY_MCP,
  "/agentcc/mcp/revisions/{id}/{action}/": GATEWAY_MCP,
  "/agentcc/account-pools/models": GATEWAY_ACCOUNT_POOLS,
  "/agentcc/account-pools/test": GATEWAY_ACCOUNT_POOLS,
  "/agentcc/account-pools/models/refresh": GATEWAY_ACCOUNT_POOLS,
  "/agentcc/managed-credits/": GATEWAY_BILLING_CREDITS,
  "/agentcc/provider-credentials/{id}/test/": GATEWAY_PROVIDER_CREDENTIAL_TEST,
  "/model-hub/experiments/v2/{experiment_id}/run-control/":
    MODEL_HUB_EXPERIMENTS,
  "/model-hub/experiments/v2/{experiment_id}/frozen-results/":
    MODEL_HUB_EXPERIMENTS,
  "/model-hub/experiments/v2/{experiment_id}/frozen-results/{snapshot_id}/":
    MODEL_HUB_EXPERIMENTS,
  "/model-hub/experiments/v2/{experiment_id}/pairwise/judges/":
    MODEL_HUB_EXPERIMENTS,
  "/model-hub/experiments/v2/{experiment_id}/pairwise/judges/{job_id}/":
    MODEL_HUB_EXPERIMENTS,
  "/model-hub/experiments/v2/{experiment_id}/pairwise/summary/":
    MODEL_HUB_EXPERIMENTS,
  "/model-hub/experiments/v2/{experiment_id}/pairwise/judges/{job_id}/cancel/":
    MODEL_HUB_EXPERIMENTS,
  "/tracer/dataset/preview_sources/": Object.freeze({
    group: "tracer",
    status: API_CONTRACT_EXCEPTION_STATUSES.ACTIVE_UNCONTRACTED,
    reason: "Dataset source preview route not yet in backend Swagger.",
    next: NEXT_WORKSPACE_API_STEP,
  }),
  "/model-hub/experiments/v2/{experiment_id}/run-control/": MODEL_HUB_EXPERIMENTS,
  "/model-hub/experiments/v2/{experiment_id}/frozen-results/": MODEL_HUB_EXPERIMENTS,
  "/model-hub/experiments/v2/{experiment_id}/frozen-results/{snapshot_id}/": MODEL_HUB_EXPERIMENTS,
  "/model-hub/experiments/v2/{experiment_id}/pairwise/judges/": MODEL_HUB_EXPERIMENTS,
  "/model-hub/experiments/v2/{experiment_id}/pairwise/judges/{job_id}/": MODEL_HUB_EXPERIMENTS,
  "/model-hub/experiments/v2/{experiment_id}/pairwise/summary/": MODEL_HUB_EXPERIMENTS,
  "/model-hub/experiments/v2/{experiment_id}/pairwise/judges/{job_id}/cancel/": MODEL_HUB_EXPERIMENTS,
  "/model-hub/datasets/{dataset_id}/trace-runs/": MODEL_HUB_DATASETS,
  "/model-hub/datasets/{dataset_id}/classification/": MODEL_HUB_DATASETS,
  "/model-hub/datasets/{dataset_id}/schema/": MODEL_HUB_DATASETS,
  "/model-hub/datasets/{dataset_id}/transfer/": MODEL_HUB_DATASETS,
  "/model-hub/datasets/{dataset_id}/result-reviews/": MODEL_HUB_DATASETS,
  "/model-hub/eval-mapping-preview/": MODEL_HUB_EVALS,
  "/model-hub/eval-templates/dag/inputs/": MODEL_HUB_EVALS,
  "/model-hub/eval-templates/{template_id}/composite/jury/config/":
    MODEL_HUB_EVALS,
  "/model-hub/eval-templates/{template_id}/composite/jury/": MODEL_HUB_EVALS,
  "/model-hub/r4/endpoints/test/": MODEL_HUB_ENDPOINTS,
});
