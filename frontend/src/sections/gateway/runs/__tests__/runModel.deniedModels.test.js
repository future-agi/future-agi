import { describe, expect, it } from "vitest";

import { summarizeRun } from "../runModel";

// A denied MCP tool call never reached a model, so a run's by-model
// breakdown leaves it out; the run still counts it among its calls.

const ANSWERED = {
  id: "a",
  request_id: "req-a",
  model: "gpt-4o-mini",
  provider: "openai",
  status_code: 200,
  is_error: false,
  latency_ms: 10,
  total_tokens: 14,
  agent_run_id: "run-1",
  started_at: "2026-11-20T10:00:00Z",
};

const DENIED = {
  id: "d",
  request_id: "mcp_evt_01",
  model: "",
  provider: "mcp",
  status_code: 0,
  is_error: true,
  error_code: "agent_run_stopped",
  error_category: "denied",
  latency_ms: 2,
  total_tokens: 0,
  agent_run_id: "run-1",
  started_at: "2026-11-20T10:00:01Z",
};

describe("a run's by-model breakdown", () => {
  it("leaves denied tool calls out", () => {
    const run = summarizeRun([DENIED, ANSWERED]);
    expect(run.byModels.map((m) => [m.key, m.requests])).toEqual([
      ["gpt-4o-mini", 1],
    ]);
    expect(run.byModels.map((m) => m.key)).not.toContain("Not set");
  });

  it("still counts denied tool calls among the run's calls", () => {
    const run = summarizeRun([DENIED, ANSWERED]);
    expect(run.calls.map((c) => c.id)).toEqual(["a", "d"]);
  });

  it("keeps a model-less call that was not denied under Not set", () => {
    const run = summarizeRun([{ ...ANSWERED, id: "b", model: "" }]);
    expect(run.byModels.map((m) => m.key)).toEqual(["Not set"]);
  });
});
