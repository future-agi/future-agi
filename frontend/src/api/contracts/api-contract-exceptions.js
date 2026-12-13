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
  "Dataset classification, schema, transfer, folders, trace-runs, and result-review routes not yet in backend Swagger.",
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
  "/tracer/omega/deployments/{deployment_id}/observe/": Object.freeze({
    group: "tracer",
    status: API_CONTRACT_EXCEPTION_STATUSES.ACTIVE_UNCONTRACTED,
    reason: "Deployment observe-project ensure endpoint; backend PR pending.",
    next: NEXT_WORKSPACE_API_STEP,
  }),
  "/omega-rollout/early-access/": Object.freeze({
    group: "omega-rollout",
    status: API_CONTRACT_EXCEPTION_STATUSES.ACTIVE_UNCONTRACTED,
    reason: "Agent workspace early-access enrollment endpoint; backend PR pending.",
    next: NEXT_WORKSPACE_API_STEP,
  }),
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
  "/model-hub/dataset-folders/": MODEL_HUB_DATASETS,
  "/model-hub/dataset-folders/move-datasets/": MODEL_HUB_DATASETS,
  "/model-hub/eval-mapping-preview/": MODEL_HUB_EVALS,
  "/model-hub/eval-templates/dag/inputs/": MODEL_HUB_EVALS,
  "/model-hub/eval-templates/{template_id}/composite/jury/config/": MODEL_HUB_EVALS,
  "/model-hub/eval-templates/{template_id}/composite/jury/": MODEL_HUB_EVALS,
  "/model-hub/r4/endpoints/test/": MODEL_HUB_ENDPOINTS,
  "/model-hub/annotation-queues/{queue_id}/invites/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/audit/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/imports/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/imports/jobs/{job_id}/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/query/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/access/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/assignments/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/baseline/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/best-of/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/comments/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/corrections/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/derived-metrics/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/experiment-trend/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/quick-tests/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/result-columns/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/result-columns/values/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/results/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/results/analysis/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/rows/from-results/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/rows/{row_id}/activity/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/rows/{row_id}/comments/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/rows/{row_id}/runs/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/runs/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/sources/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/sources/{source_id}/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/splits/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/splits/{split_id}/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/star/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/task-compare/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/task-compare/review/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/translate/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/versions/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/versions/{version_id}/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/develops/{dataset_id}/add_expression_column/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/eval-templates/create-dag/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/eval-templates/create-remote/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/eval-templates/dag/execute-adhoc/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/eval-templates/remote/jobs/{job_id}/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/eval-templates/remote/test/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/eval-templates/{template_id}/agreement/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/eval-templates/{template_id}/dag/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/eval-templates/{template_id}/dag/paths/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/eval-templates/{template_id}/improve/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/eval-templates/{template_id}/remote/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/eval-templates/{template_id}/remote/score-run/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/experiment-runs/{run_id}/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/experiments/v2/{experiment_id}/resume/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/experiments/v2/{experiment_id}/runs/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/results/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/traces/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/experiments/v2/{experiment_id}/schedule/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/experiments/v2/{experiment_id}/tags/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/leaderboards/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/leaderboards/{leaderboard_id}/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/r3/saved-views/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/r3/saved-views/{view_id}/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/r4/calls/{call_id}/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/r4/calls/{call_id}/audio/{channel}": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/r4/connect/agents/{agent_id}/try/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/r4/connect/machines/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/r4/connect/machines/{machine_id}/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/r4/connect/sessions/{token}/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/r4/connect/sessions/{token}/simulate/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/r4/connect/tokens/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/r4/datasets/{dataset_id}/voice-summary/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/r4/run-sources/catalog/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/r4/runs/{run_id}/activity/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/r4/runs/{run_id}/control/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/r4/runs/{run_id}/paths/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/r4/runs/{run_id}/rerun/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/r4/runs/{run_id}/simulate-upload/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/results/match/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/review-links/{token}/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/review-links/{token}/items/{item_id}/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/tags/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/tags/{tag_id}/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/workspaces/{workspace_id}/sharing-policy/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/annotation-queues/{queue_id}/invites/{invite_id}/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/assignments/{assignment_id}/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/corrections/{correction_id}/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/rows/{row_id}/comments/{comment_id}/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/sources/{source_id}/refresh/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/versions/{version_id}/changes/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/datasets/{dataset_id}/versions/{version_id}/table/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/eval-templates/{template_id}/versions/{version}/preview/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/record/": {
    reason: "Datasets and Experiments V2 parity route",
  },
  "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/session/": {
    reason: "Datasets and Experiments V2 parity route",
  },
});
