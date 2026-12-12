export const API_CONTRACT_EXCEPTION_STATUSES = Object.freeze({
  ACTIVE_UNCONTRACTED: "active_uncontracted",
  DEPRECATED_DEAD_REFERENCE: "deprecated_dead_reference",
  ENTERPRISE_CONTRACT_PENDING: "enterprise_contract_pending",
});

// Keep this manifest empty unless an API is intentionally outside the generated
// Management API contract. New frontend API calls must use apiPath(...).
const NEXT_WORKSPACE_API_STEP =
  "Regenerate swagger.json and the API surface once the backend views merge, switch to apiPath(), and remove these entries.";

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
});
