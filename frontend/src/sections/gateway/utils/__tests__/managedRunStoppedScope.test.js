import { describe, expect, it } from "vitest";

import parity from "./fixtures/refusal-parity-cases.json";
import { CONTRACT_CASES } from "./managedRefusalContractCases";
import { classify, readManagedRefusal } from "../managedRefusals";

// The gateway keys a run by its budget scope, else its run id, and a runtime
// token fixes the scope, so only a new scope starts a run afresh. An Owner or
// Admin can also resume the stopped run (POST /agentcc/mcp/runs/<scope>/resume/),
// which clears the stop marker shared by the model and tool paths.
// The backend's MANAGED_RUN_STOPPED message is "This run was stopped. " + the
// same text, word for word, without the console's last sentence.
const LABEL = "Start a new run in a new run scope";
const HOW =
  "Send a new x-agentcc-budget-scope header if the run sends one, else a new x-agentcc-run-id header. An agent on an Agent runtime token needs a new token with a new budget scope, because the token fixes the scope. Or an Owner or Admin can resume this run in AI Gateway > Runs, in Connectors & MCP > Analytics & tool calls > Call log, or with POST /agentcc/mcp/runs/<run scope>/resume/. Resuming reopens the run with a fresh tool-call allowance; it doesn't clear the run's model or tool budgets.";
const BODY = `${LABEL}. ${HOW} The console will not retry automatically.`;

const stopped = (metadata = {}) => ({
  status_code: 402,
  body: {
    error: {
      code: "agent_run_stopped",
      type: "payment_required",
      message: "This run was stopped (tool_call_blocked:private-tool).",
      metadata,
    },
  },
});

describe("stopped managed agent run", () => {
  it("names the new run scope as the way to continue", () => {
    expect(readManagedRefusal(stopped())).toMatchObject({
      category: "agent_budget",
      title: "Agent run stopped",
      body: BODY,
      action: { label: LABEL },
    });
  });

  it("names only real ways forward and no value from the metadata", () => {
    const refusal = readManagedRefusal(
      stopped({ reason: "tool_call_blocked:private-tool", scope: "run:r-1" }),
    );
    expect(refusal.body).toBe(BODY);
    expect(refusal.body).not.toMatch(/private-tool|r-1/);
    expect(refusal.body).not.toMatch(
      /no resume action|address the stop|resolve the stop/i,
    );
    expect(refusal.action).not.toHaveProperty("href");
    expect(classify(402, "agent_run_stopped", {}).body).toBe(BODY);
  });

  it("keeps the contract case and the r7 parity row on the same label", () => {
    const pinned = CONTRACT_CASES.find(
      ({ status, code }) => status === 402 && code === "agent_run_stopped",
    );
    expect(pinned.action).toBe(LABEL);
    const row = parity.rows.find(
      (r) => r.httpStatus === 402 && r.errorCode === "agent_run_stopped",
    );
    expect(row.remedyShown).toBe(LABEL);
  });
});
