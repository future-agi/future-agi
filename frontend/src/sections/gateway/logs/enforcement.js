// How a refused MCP tool call reads: "Denied", why in plain words, and the
// layer that refused it (denied_by). The reason is built from the denial's
// typed code first, then its layer, else a general sentence; it never reads
// the free-form denial message, which may carry anything the caller sent,
// and never echoes a code or layer it does not know.

/**
 * Who stopped a failed request (its error_category), in the viewer's words:
 * a tool call the gateway denied, the viewer's own budget or rate limit at
 * the gateway, or an error the provider answered with. A log without a
 * category (stored before it was recorded, or any other error) has none.
 */
export const CATEGORY_LABELS = {
  denied: "Denied",
  budget: "Budget limit",
  rate_limit: "Rate limited by your gateway",
  provider: "Provider error",
};

/** The categories the request filter accepts, in the order they are offered. */
export const ERROR_CATEGORIES = Object.keys(CATEGORY_LABELS);

/** The layer that refused a denied call, in words. */
export const DENIED_BY_LABELS = {
  policy: "Gateway policy",
  registry: "MCP registry",
  run_guard: "Run guard",
  budget: "Budget",
  rate_limit: "Rate limit",
};

// The run guard's reasons name only what can really get a run going. An
// Owner or Admin can resume a stopped or paused run (AI Gateway > Runs, Connectors & MCP >
// Analytics & tool calls > Call log, or POST /agentcc/mcp/runs/<run scope>/resume/): resume reopens the
// run with a fresh tool-call allowance and does not clear its model or tool
// budgets. A paused call is not held as an approval, so the Approvals tab
// cannot release it.
// A run is keyed by its budget scope before its run id, and a runtime token
// pins the scope, so a new run needs a new scope (for a runtime-token agent,
// a new token); at a limit of zero a new run is refused too. An Owner or Admin
// can raise max_calls in Gateway > Settings > Run guard (it saves through the
// org-config API, /agentcc/gateways/<id>/update-config/),
// and the same run's calls are admitted again once the gateway applies a
// limit above the calls already counted for it.
const NEW_RUN =
  "a new run with a new budget scope (or, if it sends none, a new run id; an agent on an Agent runtime token needs a new token with a new budget scope, because the token fixes the scope)";
const RESUME_RUN =
  "An Owner or Admin can resume this run in AI Gateway > Runs, in Connectors & MCP > Analytics & tool calls > Call log, or with POST /agentcc/mcp/runs/<run scope>/resume/. Resuming reopens the run with a fresh tool-call allowance; it doesn't clear the run's model or tool budgets.";
const ENVELOPE_WAY_FORWARD = `To go on, the agent can start ${NEW_RUN}, as long as the limit is above zero. Or an Owner or Admin can raise the limit (routing.agents.envelopes.defaults.max_calls) in Gateway > Settings > Run guard, or through the org-config API. Once the gateway applies a limit above the number of calls it has counted for this run, this run can make calls again.`;

const CODE_REASONS = {
  agent_run_stopped: `This agent run was stopped, so the call was refused. ${RESUME_RUN} Or the agent can start ${NEW_RUN}.`,
  agent_envelope_exceeded: `This agent run reached its tool-call limit, so the call was refused. ${ENVELOPE_WAY_FORWARD}`,
  agent_run_paused: `This agent run reached its tool-call limit and is paused, so the call was refused. This refusal didn't create an approval, and the Approvals tab can't release the run. ${RESUME_RUN} ${ENVELOPE_WAY_FORWARD}`,
  policy_unavailable:
    "The gateway couldn't check its policy, so it refused the call.",
  tool_denied: "A gateway policy doesn't allow this tool.",
  approval_required: "This tool needs an approval first.",
  approval_mismatch: "This tool needs an approval first.",
  unknown_tool: "This tool isn't in the MCP registry for this key.",
  tool_not_found: "This tool isn't in the MCP registry for this key.",
  tool_quarantined: "This tool is quarantined in the MCP registry.",
  virtual_server_not_found:
    "This MCP server isn't in the registry for this key.",
  tool_budget_exhausted: "The tool budget for this period is used up.",
  tool_rate_limited: "This tool's rate limit was reached.",
  tool_call_blocked: "A guardrail blocked this call.",
  tool_result_blocked: "A guardrail blocked the result of this call.",
};

const LAYER_REASONS = {
  policy: "A gateway policy refused this call.",
  registry: "The MCP registry refused this call.",
  run_guard: "The run guard refused this call.",
  budget: "Your budget refused this call.",
  rate_limit: "Your rate limit refused this call.",
};

const GENERAL_REASON = "The gateway refused this call.";

const own = (map, key) =>
  typeof key === "string" && Object.prototype.hasOwnProperty.call(map, key)
    ? map[key]
    : undefined;

/** The plain-language reason for a denial, from its code and layer only. */
export function denialReason(denial) {
  return (
    own(CODE_REASONS, denial?.error_code) ||
    own(LAYER_REASONS, denial?.denied_by) ||
    GENERAL_REASON
  );
}

/** The refusing layer's label, or "" when the layer is not one of the five. */
export function deniedByLabel(deniedBy) {
  return own(DENIED_BY_LABELS, deniedBy) || "";
}

/** The denial codes a guardrail answers with: it blocks the call or its result. */
const GUARDRAIL_CODES = ["tool_call_blocked", "tool_result_blocked"];

/**
 * Who refused a denied call, in words, from its denial code and the layer the
 * gateway recorded (denied_by): a guardrail for either guardrail code, else the
 * layer's label; "" when the call names neither. Every page that names the
 * refuser reads it from here.
 */
export function refuserLabel(errorCode, deniedBy) {
  if (GUARDRAIL_CODES.includes(errorCode)) return "Guardrail";
  return deniedByLabel(deniedBy);
}

/**
 * The layer that refused a denied row, in words. The Logs Status column, the
 * phone card and the drawer all read it from here.
 */
export function deniedLayerOf(log) {
  return refuserLabel(log?.error_code, log?.metadata?.denied_by);
}

/** Whether a Logs row is a tool call the gateway denied. */
export function isDenied(log) {
  return log?.error_category === "denied";
}

/** The MCP tool a denied row refused (it has no model), or "" for any other row. */
export function deniedToolOf(log) {
  return isDenied(log) ? log.metadata?.mcp_tool || "" : "";
}

/**
 * The categories the gateway refused a request in: a denied tool call, the
 * viewer's budget, the viewer's rate limit. A refusal is its own bucket and
 * never counts as an error (the volume API's refused_count). A provider
 * error, and an error without a category, are errors.
 */
export const REFUSED_CATEGORIES = ["denied", "budget", "rate_limit"];

// The gateway's budget-block error codes. Rows stored before the block was
// answered as type insufficient_quota carry type rate_limit_error and may
// carry the category rate_limit or none, so the code decides; error type
// insufficient_quota alone is shared with upstream providers, so it counts as
// a gateway budget block only when the row says the gateway refused it.
const BUDGET_CODES = ["budget_exceeded", "org_budget_exceeded"];

function isProviderSource(log) {
  return log?.error_source === "provider";
}

function isGatewayRefusal(log) {
  return (
    log?.error_source === "gateway" ||
    log?.error_category === "budget" ||
    log?.error_category === "rate_limit"
  );
}

/**
 * The category a row reads as: its error_category, except that a gateway
 * budget block (code budget_exceeded / org_budget_exceeded, or type
 * insufficient_quota on a row the gateway refused) is "budget" even when the
 * row's category is missing or "rate_limit". A denied tool call, a provider's
 * own error (category or source) and an unattributed insufficient_quota 429
 * keep theirs; a genuine rate limit and the budget throttle stay rate limits.
 */
function isBudgetBlock(log) {
  if (log?.error_category === "provider" || isProviderSource(log)) {
    return false;
  }
  return (
    BUDGET_CODES.includes(log?.error_code) ||
    (log?.error_type === "insufficient_quota" && isGatewayRefusal(log))
  );
}

export function categoryOf(log) {
  const category = log?.error_category;
  if (
    category === "denied" ||
    category === "provider" ||
    isProviderSource(log)
  ) {
    return category;
  }
  if (isBudgetBlock(log)) {
    return "budget";
  }
  return category;
}

/**
 * How a refused row reads: by its code first, since the budget category holds
 * both a budget block ("Budget exceeded") and a budget throttle ("Budget
 * throttled"); any other row reads as its category's label. The category
 * filter names the whole category ("Budget limit"), never "exceeded".
 */
export function refusalLabelOf(log) {
  const category = categoryOf(log);
  if (category === "budget" && log?.error_code === "budget_throttled")
    return "Budget throttled";
  if (category === "budget" && isBudgetBlock(log)) return "Budget exceeded";
  return categoryLabel(category);
}

/** Whether a Logs row is a request the gateway refused. */
export function isRefused(log) {
  return REFUSED_CATEGORIES.includes(categoryOf(log));
}

/** How a denied row reads as who refused it: "Denied by Run guard", or "Denied" alone when its layer is unknown. */
export function deniedRefusalLabel(log) {
  const layer = deniedLayerOf(log);
  return layer ? `Denied by ${layer}` : categoryLabel("denied");
}

/** A category's label, or "" when the value is not one of the four. */
export function categoryLabel(category) {
  return own(CATEGORY_LABELS, category) || "";
}
