import { describe, expect, it } from "vitest";

import {
  DENIED_BY_LABELS,
  deniedLayerOf,
  denialReason,
  isDenied,
  refuserLabel,
} from "./enforcement";

// A denied MCP tool call reads in plain language: the reason comes from the
// denial's typed code first, then from the layer that refused it, else a
// general sentence. It is built from (error_code, denied_by) only, so the
// free-form denial message (which may carry anything the caller sent) is
// never shown.

const FAKE_SECRET = "sk-live-FAKE0000000000000000secret";

describe("the layer that refused a denied call", () => {
  it("names each of the five layers in words", () => {
    expect(DENIED_BY_LABELS).toEqual({
      policy: "Gateway policy",
      registry: "MCP registry",
      run_guard: "Run guard",
      budget: "Budget",
      rate_limit: "Rate limit",
    });
  });
});

describe("denialReason", () => {
  it.each([
    [
      "agent_run_stopped",
      "This agent run was stopped, so the call was refused. An Owner or Admin can resume this run in AI Gateway > Runs, in Connectors & MCP > Analytics & tool calls > Call log, or with POST /agentcc/mcp/runs/<run scope>/resume/. Resuming reopens the run with a fresh tool-call allowance; it doesn't clear the run's model or tool budgets. Or the agent can start a new run with a new budget scope (or, if it sends none, a new run id; an agent on an Agent runtime token needs a new token with a new budget scope, because the token fixes the scope).",
    ],
    [
      "agent_envelope_exceeded",
      "This agent run reached its tool-call limit, so the call was refused. To go on, the agent can start a new run with a new budget scope (or, if it sends none, a new run id; an agent on an Agent runtime token needs a new token with a new budget scope, because the token fixes the scope), as long as the limit is above zero. Or an Owner or Admin can raise the limit (routing.agents.envelopes.defaults.max_calls) in Gateway > Settings > Run guard, or through the org-config API. Once the gateway applies a limit above the number of calls it has counted for this run, this run can make calls again.",
    ],
    [
      "agent_run_paused",
      "This agent run reached its tool-call limit and is paused, so the call was refused. This refusal didn't create an approval, and the Approvals tab can't release the run. An Owner or Admin can resume this run in AI Gateway > Runs, in Connectors & MCP > Analytics & tool calls > Call log, or with POST /agentcc/mcp/runs/<run scope>/resume/. Resuming reopens the run with a fresh tool-call allowance; it doesn't clear the run's model or tool budgets. To go on, the agent can start a new run with a new budget scope (or, if it sends none, a new run id; an agent on an Agent runtime token needs a new token with a new budget scope, because the token fixes the scope), as long as the limit is above zero. Or an Owner or Admin can raise the limit (routing.agents.envelopes.defaults.max_calls) in Gateway > Settings > Run guard, or through the org-config API. Once the gateway applies a limit above the number of calls it has counted for this run, this run can make calls again.",
    ],
    [
      "policy_unavailable",
      "The gateway couldn't check its policy, so it refused the call.",
    ],
    ["tool_denied", "A gateway policy doesn't allow this tool."],
    ["approval_required", "This tool needs an approval first."],
    ["approval_mismatch", "This tool needs an approval first."],
    ["unknown_tool", "This tool isn't in the MCP registry for this key."],
    ["tool_not_found", "This tool isn't in the MCP registry for this key."],
    ["tool_quarantined", "This tool is quarantined in the MCP registry."],
    [
      "virtual_server_not_found",
      "This MCP server isn't in the registry for this key.",
    ],
    ["tool_budget_exhausted", "The tool budget for this period is used up."],
    ["tool_rate_limited", "This tool's rate limit was reached."],
    ["tool_call_blocked", "A guardrail blocked this call."],
    ["tool_result_blocked", "A guardrail blocked the result of this call."],
  ])("reads code %s as %j", (code, sentence) => {
    expect(denialReason({ error_code: code })).toBe(sentence);
  });

  it.each([
    ["policy", "A gateway policy refused this call."],
    ["registry", "The MCP registry refused this call."],
    ["run_guard", "The run guard refused this call."],
    ["budget", "Your budget refused this call."],
    ["rate_limit", "Your rate limit refused this call."],
  ])("falls back to layer %s when the code has no sentence", (layer, text) => {
    expect(
      denialReason({ error_code: "some_new_code", denied_by: layer }),
    ).toBe(text);
    expect(denialReason({ error_code: "", denied_by: layer })).toBe(text);
    expect(denialReason({ denied_by: layer })).toBe(text);
  });

  it("prefers the code's sentence over the layer's", () => {
    expect(
      denialReason({ error_code: "agent_run_stopped", denied_by: "run_guard" }),
    ).toBe(
      "This agent run was stopped, so the call was refused. An Owner or Admin can resume this run in AI Gateway > Runs, in Connectors & MCP > Analytics & tool calls > Call log, or with POST /agentcc/mcp/runs/<run scope>/resume/. Resuming reopens the run with a fresh tool-call allowance; it doesn't clear the run's model or tool budgets. Or the agent can start a new run with a new budget scope (or, if it sends none, a new run id; an agent on an Agent runtime token needs a new token with a new budget scope, because the token fixes the scope).",
    );
    expect(
      denialReason({ error_code: "tool_denied", denied_by: "registry" }),
    ).toBe("A gateway policy doesn't allow this tool.");
  });

  it("says the gateway refused the call when neither code nor layer is known", () => {
    const general = "The gateway refused this call.";
    expect(denialReason({})).toBe(general);
    expect(denialReason({ error_code: "", denied_by: "" })).toBe(general);
    expect(denialReason({ error_code: "auth_failed", denied_by: "auth" })).toBe(
      general,
    );
    expect(denialReason(undefined)).toBe(general);
    expect(denialReason(null)).toBe(general);
  });

  it("never echoes the free-form denial message", () => {
    const message = `upstream said: Authorization Bearer ${FAKE_SECRET}`;
    const cases = [
      { error_code: "agent_run_stopped", denied_by: "run_guard" },
      { error_code: "some_new_code", denied_by: "policy" },
      { error_code: "some_new_code" },
      {},
    ];
    cases.forEach((denial) => {
      const reason = denialReason({ ...denial, error_message: message });
      expect(typeof reason).toBe("string");
      expect(reason.length).toBeGreaterThan(0);
      expect(reason).not.toContain(FAKE_SECRET);
      expect(reason).not.toContain("upstream said");
    });
  });

  it("never echoes an unknown code or layer", () => {
    const reason = denialReason({
      error_code: FAKE_SECRET,
      denied_by: FAKE_SECRET,
    });
    expect(reason).toBe("The gateway refused this call.");
  });
});

describe("isDenied", () => {
  it("is true only for a row the gateway logged as denied", () => {
    expect(isDenied({ error_category: "denied" })).toBe(true);
    expect(isDenied({ error_category: "budget" })).toBe(false);
    expect(isDenied({ error_category: "rate_limit" })).toBe(false);
    expect(isDenied({ error_category: null, status_code: 403 })).toBe(false);
    expect(isDenied({ status_code: 429, is_error: true })).toBe(false);
    expect(isDenied({})).toBe(false);
    expect(Boolean(isDenied(undefined))).toBe(false);
    expect(Boolean(isDenied(null))).toBe(false);
  });
});

describe("refuserLabel", () => {
  it("names a guardrail for both guardrail codes, whatever layer was recorded", () => {
    for (const code of ["tool_call_blocked", "tool_result_blocked"]) {
      expect(refuserLabel(code, "policy")).toBe("Guardrail");
      expect(refuserLabel(code, undefined)).toBe("Guardrail");
    }
  });

  it("keeps the recorded layer for a call an access rule refused", () => {
    expect(refuserLabel("tool_denied", "policy")).toBe("Gateway policy");
    expect(refuserLabel("tool_rate_limited", "rate_limit")).toBe("Rate limit");
  });

  it("is empty when the call names neither a guardrail code nor a known layer", () => {
    expect(refuserLabel("tool_denied", "something_else")).toBe("");
    expect(refuserLabel(undefined, undefined)).toBe("");
  });

  it("gives the Logs page the same words as the Call log", () => {
    for (const [code, by] of [
      ["tool_call_blocked", "policy"],
      ["tool_result_blocked", "policy"],
      ["tool_denied", "policy"],
    ]) {
      expect(deniedLayerOf({ error_code: code, metadata: { denied_by: by } })).toBe(
        refuserLabel(code, by),
      );
    }
  });
});
