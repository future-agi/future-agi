import { describe, expect, it } from "vitest";

import {
  readRun,
  readRunSummary,
  runAgentLabel,
  runCost,
  timelineCalls,
} from "../runModel";

const TOTALS = {
  request_count: 3,
  error_count: 1,
  unpriced_request_count: 1,
  total_cost: "0.300000",
  total_tokens: 42,
  total_latency_ms: 320,
  first_request_at: "2026-10-20T09:32:41Z",
  last_request_at: "2026-10-20T09:32:43Z",
  duration_ms: 2300,
};
const RUN = {
  ...TOTALS,
  run_id: "run-1",
  agent_id: "support-agent",
  workflow: "triage",
  env: "prod",
  framework: "",
  parent_run_id: "run-0",
  root_run_id: "",
  steps: ["plan", "act"],
  models: ["gpt-4o"],
};

describe("a run from the API", () => {
  it("is read with its totals", () => {
    expect(readRun(RUN)).toEqual({
      runId: "run-1",
      agentId: "support-agent",
      workflow: "triage",
      env: "prod",
      framework: "",
      parentRunId: "run-0",
      rootRunId: "",
      steps: ["plan", "act"],
      models: ["gpt-4o"],
      requests: 3,
      errors: 1,
      unpriced: 1,
      cost: 0.3,
      tokens: 42,
      latencyMs: 320,
      startedAt: "2026-10-20T09:32:41Z",
      lastAt: "2026-10-20T09:32:43Z",
      durationMs: 2300,
    });
  });

  it("has an unknown cost, not a free one, when no call had a price", () => {
    const run = readRun({
      ...RUN,
      total_cost: null,
      unpriced_request_count: 3,
    });
    expect(runCost(run, { cell: true })).toMatchObject({
      text: "—",
      unknown: true,
    });
  });

  it("does not leak float noise into a run's cost", () => {
    expect(0.1 + 0.2).not.toBe(0.3);
    expect(
      runCost({ cost: 0.1 + 0.2, unpriced: 0, requests: 2 }),
    ).toMatchObject({
      text: "$0.30",
      unknown: false,
    });
  });

  it("reads a run with no agent, workflow or price without inventing one", () => {
    const run = readRun({
      ...RUN,
      agent_id: null,
      workflow: null,
      steps: [],
      models: [],
      request_count: 1,
      unpriced_request_count: 1,
      total_cost: null,
    });
    expect(run.workflow).toBeNull();
    expect(runAgentLabel(run)).toBe("");
    expect(runCost(run, { cell: true }).unknown).toBe(true);
  });

  it("names the group of the calls without a step or model", () => {
    const run = readRunSummary({
      ...RUN,
      by_step: [{ ...TOTALS, key: "" }],
      by_model: [{ ...TOTALS, key: "gpt-4o" }],
    });
    expect(run.bySteps[0]).toMatchObject({ key: "Not set", requests: 3 });
    expect(run.byModels[0]).toMatchObject({ key: "gpt-4o", latencyMs: 320 });
  });
});

describe("runAgentLabel", () => {
  it.each([
    ["support-agent", "support-agent"],
    ["a5ff75b3-f93d-4093-8897-66baf0048c39", "Unnamed agent"],
    ["", ""],
  ])("reads %j as %j", (agentId, label) => {
    expect(runAgentLabel({ agentId })).toBe(label);
  });
});

describe("timelineCalls", () => {
  it("places each call from the run's start, also on a later page", () => {
    const calls = timelineCalls(
      [
        { id: "a", started_at: "2026-10-20T09:32:42.500Z", latency_ms: 10 },
        { id: "b", started_at: null, latency_ms: null },
      ],
      "2026-10-20T09:32:41Z",
    );
    expect(calls.map((call) => [call.offsetMs, call.durationMs])).toEqual([
      [1500, 10],
      [null, null],
    ]);
  });
});
