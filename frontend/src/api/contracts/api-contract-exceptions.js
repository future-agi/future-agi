export const API_CONTRACT_EXCEPTION_STATUSES = Object.freeze({
  ACTIVE_UNCONTRACTED: "active_uncontracted",
  DEPRECATED_DEAD_REFERENCE: "deprecated_dead_reference",
  ENTERPRISE_CONTRACT_PENDING: "enterprise_contract_pending",
});

const NEXT_GATEWAY_CONSOLE_STEP =
  "Regenerate swagger.json and the API surface once the Django view and serializer exist, switch the endpoint to apiPath(), and delete this entry.";

const gatewayConsoleEndpoint = (reason) =>
  Object.freeze({
    group: "agentcc",
    status: API_CONTRACT_EXCEPTION_STATUSES.ACTIVE_UNCONTRACTED,
    reason,
    next: NEXT_GATEWAY_CONSOLE_STEP,
  });

const CREDIT_RECONCILIATION = gatewayConsoleEndpoint(
  "Credit reconciliation has no route in agentcc/urls_billing.py and is not a served console API.",
);
const MANAGED_CATALOG = gatewayConsoleEndpoint(
  "Gateway console managed-catalog API (endpoints, access, stats, history, refresh and decision replay); the Django view is not built yet.",
);
const CAPABILITIES = gatewayConsoleEndpoint(
  "Gateway console capabilities API; the Django view is not built yet.",
);
const POLICY_ROLLOUT = gatewayConsoleEndpoint(
  "Gateway console staged policy rollout API; the Django view is not built yet.",
);
const ANALYTICS_V2 = gatewayConsoleEndpoint(
  "Gateway console analytics API (billing, agents, failures, health series and reports); the Django view is not built yet.",
);
const RUNS = gatewayConsoleEndpoint(
  "Gateway console agent runs API; the Django view is not built yet.",
);
const MCP_ANALYTICS = gatewayConsoleEndpoint(
  "Gateway console MCP tool analytics API (range/scope KPIs, trend, top apps and clients); the Django view is not built yet.",
);
const CONNECTOR_CONNECTION_SCOPE = gatewayConsoleEndpoint(
  "Gateway console connector connection scope API (Personal vs Workspace connection_scope and owner_label); the Django view is not built yet.",
);

// Keep this manifest to APIs that are intentionally outside the generated
// Management API contract. New frontend API calls must use apiPath(...).
//
// The entries below are the Datasets + Experiments prototype endpoints
// (PRODUCT-SPEC §6.2, answered by MSW in prototype mode; shapes in
// src/_mock/prototype/CONTRACT.md). Call them with uncontractedApiPath(...).
// They move to the generated contract when the backend ships them.
const DSX_PROTOTYPE = Object.freeze({
  group: "model-hub",
  status: API_CONTRACT_EXCEPTION_STATUSES.ACTIVE_UNCONTRACTED,
  reason: "dsx prototype (PRODUCT-SPEC §6.2)",
  next: "Add to the Django swagger when the backend ships these endpoints, then switch callers to apiPath(...)",
});

// The gateway console entries below are registered ahead of their Django
// views so the console pages can be built in parallel; each one moves to
// apiPath(...) when the contracts are regenerated.
const PROJECT_AUTOMATION = Object.freeze({
  group: "model-hub",
  status: API_CONTRACT_EXCEPTION_STATUSES.ACTIVE_UNCONTRACTED,
  reason:
    "Project automation routes are implemented; the generated Swagger surface predates them.",
  next: "Regenerate Swagger and API surface, switch project automation callers to apiPath(), and remove these entries.",
});

const PROJECT_OTLP_FORWARDING = Object.freeze({
  group: "tracer",
  status: API_CONTRACT_EXCEPTION_STATUSES.ACTIVE_UNCONTRACTED,
  reason:
    "Per-project OTLP forwarding routes are implemented; the generated Swagger surface predates them.",
  next: "Publish the OTLP forwarding request and response schemas, regenerate contracts, switch the callers to apiPath(), and remove these entries.",
});

const ACCOUNTS_CHANGE_PASSWORD = Object.freeze({
  group: "accounts",
  status: API_CONTRACT_EXCEPTION_STATUSES.ACTIVE_UNCONTRACTED,
  reason:
    "Authenticated password-change route is implemented; the generated Swagger surface predates it.",
  next: "Regenerate Swagger with EE present and API surface, switch endpoints.auth.changePassword to apiPath(), and remove this entry.",
});

export const API_CONTRACT_EXCEPTIONS = Object.freeze({
  "/accounts/change-password/": {
    ...ACCOUNTS_CHANGE_PASSWORD,
    methods: ["post"],
  },
  "/tracer/project/{project_id}/otlp-forwarding/": {
    ...PROJECT_OTLP_FORWARDING,
    methods: ["get", "put", "delete"],
  },
  "/tracer/project/{project_id}/otlp-forwarding/test/": {
    ...PROJECT_OTLP_FORWARDING,
    methods: ["post"],
  },
  "/model-hub/projects/{project_id}/automation-rules/": {
    ...PROJECT_AUTOMATION,
    methods: ["get", "post"],
  },
  "/model-hub/projects/{project_id}/automation-rules/{id}/": {
    ...PROJECT_AUTOMATION,
    methods: ["get", "put", "patch", "delete"],
  },
  "/model-hub/projects/{project_id}/automation-rules/{id}/evaluate/": {
    ...PROJECT_AUTOMATION,
    methods: ["post"],
  },
  "/agentcc/managed-credits/reconciliation/": CREDIT_RECONCILIATION,
  "/agentcc/managed-models/catalog/endpoints/": MANAGED_CATALOG,
  "/agentcc/managed-models/catalog/access/": MANAGED_CATALOG,
  "/agentcc/managed-models/catalog/stats/": MANAGED_CATALOG,
  "/agentcc/managed-models/catalog/history/": MANAGED_CATALOG,
  "/agentcc/managed-models/catalog/refresh/": MANAGED_CATALOG,
  "/agentcc/managed-models/catalog/replay/": MANAGED_CATALOG,
  "/agentcc/capabilities/": CAPABILITIES,
  "/agentcc/policy-rollout/": POLICY_ROLLOUT,
  "/agentcc/policy-rollout/stage/": POLICY_ROLLOUT,
  "/agentcc/policy-rollout/promote/": POLICY_ROLLOUT,
  "/agentcc/policy-rollout/abort/": POLICY_ROLLOUT,
  "/agentcc/analytics/billing-summary/": ANALYTICS_V2,
  "/agentcc/analytics/billing-margin/": ANALYTICS_V2,
  "/agentcc/analytics/agents/": ANALYTICS_V2,
  "/agentcc/analytics/failures/": ANALYTICS_V2,
  "/agentcc/analytics/health-series/": ANALYTICS_V2,
  "/agentcc/analytics/report/": ANALYTICS_V2,
  "/agentcc/runs/": RUNS,
  "/agentcc/runs/{run_id}/": RUNS,
  "/agentcc/gateways/{gateway_id}/mcp-analytics/": MCP_ANALYTICS,
  "/agentcc/mcp/analytics/": MCP_ANALYTICS,
  "/agentcc/account-pools/analytics": MCP_ANALYTICS,
  "/agentcc/connectors/apps/{app_id}/connection/": CONNECTOR_CONNECTION_SCOPE,
  "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/results/": {
    ...DSX_PROTOTYPE,
    methods: ["post"],
  },
  // Round 4 (implementation; CONTRACT.md "Round 4").
  "/model-hub/r4/run-sources/catalog/": { ...DSX_PROTOTYPE, methods: ["get"] },
  "/model-hub/r4/calls/{call_id}/": { ...DSX_PROTOTYPE, methods: ["get"] },
  "/model-hub/r4/calls/{call_id}/audio/{channel}": {
    ...DSX_PROTOTYPE,
    methods: ["get"],
  },
  "/model-hub/r4/connect/machines/{machine_id}/": {
    ...DSX_PROTOTYPE,
    methods: ["patch"],
  },
  "/model-hub/r4/connect/tokens/": { ...DSX_PROTOTYPE, methods: ["post"] },
  "/model-hub/r4/connect/sessions/{token}/": {
    ...DSX_PROTOTYPE,
    methods: ["get"],
  },
  "/model-hub/r4/connect/sessions/{token}/simulate/": {
    ...DSX_PROTOTYPE,
    methods: ["post"],
  },
  "/model-hub/r4/connect/agents/{agent_id}/try/": {
    ...DSX_PROTOTYPE,
    methods: ["post"],
  },
  "/model-hub/r4/runs/{run_id}/simulate-upload/": {
    ...DSX_PROTOTYPE,
    methods: ["post"],
  },
  "/model-hub/r4/runs/{run_id}/rerun/": { ...DSX_PROTOTYPE, methods: ["post"] },
  // Run traces.
  "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/traces/": {
    ...DSX_PROTOTYPE,
    methods: ["get"],
  },
  // Evaluator decision trees, composites, agreement, judge refinement,
  // and remote scorers.
  // shared-edit(F69): Agreement uses the generated GET contract.
  "/model-hub/eval-templates/{template_id}/improve/": {
    ...DSX_PROTOTYPE,
    methods: ["post"],
  },
  "/model-hub/eval-templates/create-remote/": {
    ...DSX_PROTOTYPE,
    methods: ["post"],
  },
  "/model-hub/eval-templates/{template_id}/remote/": {
    ...DSX_PROTOTYPE,
    methods: ["get", "patch"],
  },
  "/model-hub/eval-templates/remote/test/": {
    ...DSX_PROTOTYPE,
    methods: ["post"],
  },
  "/model-hub/eval-templates/{template_id}/remote/score-run/": {
    ...DSX_PROTOTYPE,
    methods: ["post"],
  },
  "/model-hub/eval-templates/remote/jobs/{job_id}/": {
    ...DSX_PROTOTYPE,
    methods: ["get"],
  },
});
