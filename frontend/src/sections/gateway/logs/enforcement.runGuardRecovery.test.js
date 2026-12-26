import { describe, expect, it } from "vitest";

import { endpoints } from "src/utils/axios";

import { denialReason } from "./enforcement";

// A run guard refusal names only recovery paths that exist. Approving
// requests in MCP tools > Approvals does not release a paused run. What exists: an Owner or Admin
// resuming a stopped or paused run (Connectors & MCP > Analytics & tool calls > Call log, or POST
// /agentcc/mcp/runs/<run scope>/resume/), which reopens it with a fresh
// tool-call allowance and leaves its model and tool budgets as they are; the
// agent starting a new run; and an Owner or Admin raising the envelope's
// max_calls in Gateway > Settings > Run guard, which saves it through the
// org-config API (POST /agentcc/gateways/<id>/update-config/).

const STOPPED =
  "This agent run was stopped, so the call was refused. An Owner or Admin can resume this run in AI Gateway > Runs, in Connectors & MCP > Analytics & tool calls > Call log, or with POST /agentcc/mcp/runs/<run scope>/resume/. Resuming reopens the run with a fresh tool-call allowance; it doesn't clear the run's model or tool budgets. Or the agent can start a new run with a new budget scope (or, if it sends none, a new run id; an agent on an Agent runtime token needs a new token with a new budget scope, because the token fixes the scope).";
const EXCEEDED =
  "This agent run reached its tool-call limit, so the call was refused. To go on, the agent can start a new run with a new budget scope (or, if it sends none, a new run id; an agent on an Agent runtime token needs a new token with a new budget scope, because the token fixes the scope), as long as the limit is above zero. Or an Owner or Admin can raise the limit (routing.agents.envelopes.defaults.max_calls) in Gateway > Settings > Run guard, or through the org-config API. Once the gateway applies a limit above the number of calls it has counted for this run, this run can make calls again.";
const PAUSED =
  "This agent run reached its tool-call limit and is paused, so the call was refused. This refusal didn't create an approval, and the Approvals tab can't release the run. An Owner or Admin can resume this run in AI Gateway > Runs, in Connectors & MCP > Analytics & tool calls > Call log, or with POST /agentcc/mcp/runs/<run scope>/resume/. Resuming reopens the run with a fresh tool-call allowance; it doesn't clear the run's model or tool budgets. To go on, the agent can start a new run with a new budget scope (or, if it sends none, a new run id; an agent on an Agent runtime token needs a new token with a new budget scope, because the token fixes the scope), as long as the limit is above zero. Or an Owner or Admin can raise the limit (routing.agents.envelopes.defaults.max_calls) in Gateway > Settings > Run guard, or through the org-config API. Once the gateway applies a limit above the number of calls it has counted for this run, this run can make calls again.";

const MISSING_PATHS = [
  /until someone approves/i,
  /approve it/i,
  /approve .* in Approvals/i,
  /Nothing is waiting for approval/i,
  /Resume button/i,
  /no resume action/i,
  /let the run continue/i,
];

describe("run guard refusal reasons", () => {
  it.each([
    ["agent_run_stopped", STOPPED],
    ["agent_envelope_exceeded", EXCEEDED],
    ["agent_run_paused", PAUSED],
  ])("reads %s as a reason with a real way forward", (code, sentence) => {
    const reason = denialReason({ error_code: code, denied_by: "run_guard" });
    expect(reason).toBe(sentence);
    MISSING_PATHS.forEach((gone) => expect(reason).not.toMatch(gone));
  });

  it("no longer promises an approval for a paused run", () => {
    const reason = denialReason({ error_code: "agent_run_paused" });
    expect(reason).not.toBe(
      "This agent run is paused until someone approves it.",
    );
    expect(reason).toContain("This refusal didn't create an approval");
    expect(reason).toContain("the Approvals tab can't release the run");
  });

  it("names resume, with its route and what it does not clear, for a stopped or paused run only", () => {
    ["agent_run_stopped", "agent_run_paused"].forEach((code) => {
      const reason = denialReason({ error_code: code });
      expect(reason).toContain(
        "An Owner or Admin can resume this run in AI Gateway > Runs, in Connectors & MCP > Analytics & tool calls > Call log, or with POST /agentcc/mcp/runs/<run scope>/resume/.",
      );
      expect(reason).toContain("a fresh tool-call allowance");
      expect(reason).toContain(
        "it doesn't clear the run's model or tool budgets",
      );
    });
    expect(denialReason({ error_code: "agent_envelope_exceeded" })).not.toMatch(
      /resume/i,
    );
  });

  it("asks for a new budget scope, not only a new run id", () => {
    [
      "agent_run_stopped",
      "agent_envelope_exceeded",
      "agent_run_paused",
    ].forEach((code) =>
      expect(denialReason({ error_code: code })).toContain(
        "a new run with a new budget scope (or, if it sends none, a new run id; an agent on an Agent runtime token needs a new token with a new budget scope",
      ),
    );
  });

  it("names the limit, not a count of calls made, and offers a new run only above zero", () => {
    ["agent_envelope_exceeded", "agent_run_paused"].forEach((code) => {
      const reason = denialReason({ error_code: code });
      expect(reason).toContain("reached its tool-call limit");
      expect(reason).not.toMatch(/made all the tool calls/);
      expect(reason).toContain("as long as the limit is above zero");
    });
  });

  it("names the Console place for the limit and the org-config API, which the Console's API client really has", () => {
    ["agent_run_paused", "agent_envelope_exceeded"].forEach((code) => {
      const reason = denialReason({ error_code: code });
      expect(reason).toContain("in Gateway > Settings > Run guard");
      expect(reason).toContain("org-config API");
      expect(reason).not.toContain("the Console has no field");
    });
    expect(endpoints.gateway.orgConfig.create).toMatch(
      /\/agentcc\/org-configs\/$/,
    );
  });
});
