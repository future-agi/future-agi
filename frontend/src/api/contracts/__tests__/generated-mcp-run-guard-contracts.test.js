import { describe, expect, it } from "vitest";

import {
  AgentccMcpRunsGuardReadResponse,
  AgentccMcpRunsResumeCreateResponse,
  AgentccMcpRunsStopCreateResponse,
} from "src/generated/api-contracts/api.zod";

// One run guard state as MCPRunGuardStateSerializer emits it for
// GET /agentcc/mcp/runs/{run_id}/guard/, POST .../stop/ and POST .../resume/.
const state = {
  org_id: "8f2c9e61-2b1c-4a5e-9d0f-6a4b7c1d2e3f",
  run_id: "run-42",
  stopped: false,
  stop_reason: "",
  calls: 3,
  max_calls: 10,
  on_breach: "pause",
  paused: false,
};

const operations = [
  ["GET guard", AgentccMcpRunsGuardReadResponse],
  ["POST stop", AgentccMcpRunsStopCreateResponse],
  ["POST resume", AgentccMcpRunsResumeCreateResponse],
];

describe("generated MCP run guard state contract", () => {
  it.each(operations)(
    "%s accepts a run with no tool-call limit (max_calls null)",
    (_name, schema) => {
      const result = schema.safeParse({ ...state, max_calls: null });
      expect(result.success).toBe(true);
      expect(result.data.max_calls).toBeNull();
    },
  );

  it.each(operations)(
    "%s accepts a numeric tool-call limit",
    (_name, schema) => {
      const result = schema.safeParse(state);
      expect(result.success).toBe(true);
      expect(result.data.max_calls).toBe(10);
    },
  );

  it.each(operations)(
    "%s rejects a string tool-call limit",
    (_name, schema) => {
      expect(schema.safeParse({ ...state, max_calls: "10" }).success).toBe(
        false,
      );
    },
  );

  it.each(operations)("%s still requires max_calls", (_name, schema) => {
    const { max_calls: _omitted, ...withoutLimit } = state;
    expect(schema.safeParse(withoutLimit).success).toBe(false);
  });
});
