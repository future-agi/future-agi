import { describe, expect, it } from "vitest";

import { statusOf } from "../logStatus";

// A denied MCP tool call is projected into the Logs as a row with no HTTP
// status (status_code 0) and error_category "denied". It reads "Denied" in
// the error tone. A row without error_category (every row logged before the
// category was recorded) reads exactly as before.

const DENIED = {
  request_id: "mcp_evt_01",
  model: "",
  provider: "mcp",
  status_code: 0,
  is_error: true,
  error_code: "agent_run_stopped",
  error_source: "gateway",
  error_category: "denied",
  error_message: "",
  metadata: { mcp_tool: "support-tools__lookup_order", denied_by: "run_guard" },
};

describe("statusOf for a denied tool call", () => {
  it("reads Denied in the error tone", () => {
    const status = statusOf(DENIED);
    expect(status.label).toBe("Denied");
    expect(status.tone).toBe("error");
    expect(status.denied).toBe(true);
  });

  it("reads Denied for the minimal denied row too", () => {
    expect(statusOf({ error_category: "denied", status_code: 0 })).toEqual(
      expect.objectContaining({ label: "Denied", tone: "error", denied: true }),
    );
  });

  it("is not a guardrail block", () => {
    const status = statusOf(DENIED);
    expect(status.blocked).toBe(false);
    expect(status.withheld).toBe(false);
  });
});

describe("statusOf for rows without a category", () => {
  it("keeps a 429 as the warning it was", () => {
    const status = statusOf({ status_code: 429, is_error: true });
    expect(status.label).toBe("429");
    expect(status.tone).toBe("warning");
    expect(status.denied).toBeFalsy();
  });

  it("keeps a 200, a 500 and a guardrail 403 as before", () => {
    expect(statusOf({ status_code: 200 })).toEqual(
      expect.objectContaining({ label: "200", tone: "healthy" }),
    );
    expect(statusOf({ status_code: 500, is_error: true })).toEqual(
      expect.objectContaining({ label: "500", tone: "error" }),
    );
    expect(statusOf({ status_code: 403, guardrail_triggered: true })).toEqual(
      expect.objectContaining({ label: "403", tone: "error", blocked: true }),
    );
    expect(statusOf({ status_code: 200 }).denied).toBeFalsy();
  });

  it("does not read a 403 refusal without the category as Denied", () => {
    const status = statusOf({
      status_code: 403,
      is_error: true,
      error_code: "decision_refused",
      error_source: "gateway",
    });
    expect(status.label).toBe("403");
    expect(status.tone).toBe("warning");
    expect(status.denied).toBeFalsy();
  });
});
