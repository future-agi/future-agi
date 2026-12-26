import { paths } from "src/routes/paths";

// Deep links from a refusal to the gateway setting that made it. The tab is
// read from ?tab= on the Settings page; the other params name the control to
// highlight (see the Run guard and Deny rules tabs).

const withParams = (params) => {
  const query = new URLSearchParams();
  Object.entries(params).forEach(([key, value]) => {
    if (value !== undefined && value !== null && value !== "") {
      query.set(key, String(value));
    }
  });
  return `${paths.dashboard.gateway.settings}?${query.toString()}`;
};

/** The Run guard tab, with one limit highlighted (max_calls or on_breach). */
export function runGuardHref(limit = "max_calls") {
  return withParams({ tab: "run-guard", limit });
}

/** The Deny rules tab; absent params are left out. */
export function denyRulesHref({ rule, vs, list, item } = {}) {
  return withParams({ tab: "deny-rules", rule, vs, list, item });
}

/** The gateway config, at the storage mode of the request logs. */
export function logStorageHref() {
  return withParams({
    tab: "org-config",
    section: "security",
    focus: "log-storage",
  });
}

const RUN_GUARD_CODES = new Set([
  "agent_envelope_exceeded",
  "agent_run_paused",
]);

const textOf = (value) => (typeof value === "string" ? value : "");

// The rule a tool_denied message names, as "(access.rules[2])" or
// "(access.default)". Anything else it names (a key list, a header, a
// callback, a policy) is not on the Deny rules tab.
function ruleNamedBy(message) {
  const match = /\((access\.rules\[\d+\]|access\.default)\)/.exec(message);
  return match ? match[1] : null;
}

const MANAGED_MODEL_MESSAGE =
  /managed_models policy does not allow (\S+?)\.?\s*$/;

/**
 * The setting that refused a request, as { href, label }, or null when no
 * setting page names it. Reads a Logs row (metadata.denied_by) or an MCP
 * tool-call record (denied_by); the message is only parsed here, never shown.
 */
export function refusalSettingsLink(record) {
  if (!record || typeof record !== "object") return null;
  const code = textOf(record.error_code);
  const layer = textOf(record.denied_by) || textOf(record.metadata?.denied_by);
  const message = textOf(record.error_message);

  // runguard.go answers a stopped run (agent_run_stopped) and an unreadable
  // run state (policy_unavailable) as the run_guard layer too; only the
  // tool-call limit's own codes (or a run_guard row with no code) name it.
  if (RUN_GUARD_CODES.has(code) || (layer === "run_guard" && !code)) {
    return {
      href: runGuardHref("max_calls"),
      label: "Open the run guard limit",
    };
  }

  if (code === "model_not_permitted") {
    const model = MANAGED_MODEL_MESSAGE.exec(message)?.[1];
    return model
      ? {
          href: denyRulesHref({
            list: "managed_models.deny_models",
            item: model,
          }),
          label: "Open the managed model deny list",
        }
      : null;
  }

  if (code === "tool_denied" || (layer === "policy" && !code)) {
    if (!message) {
      return { href: denyRulesHref(), label: "Open the deny rules" };
    }
    const rule = ruleNamedBy(message);
    if (!rule) return null;
    return {
      href: denyRulesHref({
        rule,
        vs: rule.startsWith("access.rules")
          ? record.virtual_server_id
          : undefined,
      }),
      label: "Open the rule that denied it",
    };
  }
  return null;
}
