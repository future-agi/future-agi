import { describe, it, expect } from "vitest";

import { taskFromCallDetail } from "../runCalls";
import { isCallNotStarted } from "../../../sections/simulate/environments/workspace/runs/detail/trace/traceTable.constants";

// A trimmed `GET /simulate/v3/call-executions/{id}/` payload: the detail
// serializer's fields plus the `build_call_rows` fields the view merges in.
const CHAT_DETAIL = {
  id: "call-chat-1",
  status: "completed",
  scenario: "Refund request",
  source_scenario_key: "refund-late",
  trial_index: 2,
  harness_outcome_status: "passed",
  goal: "Get a refund",
  sub_goal_results: [{ name: "Verify order", passed: true }],
  persona: "Impatient Ian",
  persona_details: { name: "Impatient Ian", voice: null, age: 40, traits: [] },
  outcome: "failed",
  simulation_call_type: "text",
  provider: "hosted",
  duration_seconds: 42,
  turn_count: 6,
  total_tokens: 1200,
  avg_agent_latency: null,
  avg_latency_ms: 850,
  overall_score: 3.46,
  evaluations: [
    { id: "ev-1", name: "Politeness", score: 0.9, passed: true, reason: "ok" },
  ],
  eval_metrics: {
    "ev-2": { name: "Accuracy", value: "Failed", type: "pass_fail" },
  },
};

describe("taskFromCallDetail", () => {
  it("returns null without a payload", () => {
    expect(taskFromCallDetail(undefined)).toBeNull();
  });

  it("maps a chat call's detail to the drawer task the table would hand it", () => {
    const task = taskFromCallDetail(CHAT_DETAIL);

    expect(task).toMatchObject({
      id: "call-chat-1",
      simulationCallType: "text",
      status: "failed",
      executionStatus: "completed",
      scenario: "refund-late · Trial 2",
      sourceScenarioKey: "refund-late",
      persona: "Impatient Ian",
      goal: "Get a refund",
      subGoalResults: [{ name: "Verify order", passed: true }],
      provider: "hosted",
      durationMs: 42000,
      turns: 6,
      tokens: 1200,
      latencyMs: 850,
      csat: 3.5,
    });
  });

  it("prefers the human scenario title when liveViewEnabled is true", () => {
    const task = taskFromCallDetail(CHAT_DETAIL, { liveViewEnabled: true });

    expect(task).toMatchObject({
      scenario: "Refund request · Trial 2",
      sourceScenarioKey: "refund-late",
    });
  });

  it("keeps both live and stored eval verdicts", () => {
    const task = taskFromCallDetail(CHAT_DETAIL);

    expect(task.evalResults.map((result) => result.id)).toEqual([
      "ev-1",
      "ev-2",
    ]);
    expect(task.evalResults[0]).toMatchObject({
      name: "Politeness",
      passed: true,
    });
  });

  it("routes a voice call as voice", () => {
    const task = taskFromCallDetail({
      id: "call-voice-1",
      simulation_call_type: "voice",
      outcome: "passed",
      scenario: "Billing",
    });

    expect(task).toMatchObject({
      id: "call-voice-1",
      simulationCallType: "voice",
      status: "passed",
      scenario: "Billing",
    });
  });

  it("carries failure_code, failure_domain, and outcome_reason so credit-refused links read as not started", () => {
    const task = taskFromCallDetail({
      id: "call-refused-1",
      status: "failed",
      simulation_call_type: "text",
      outcome: "errored",
      scenario: "Billing",
      failure_code: "usage_exhausted",
      failure_domain: "platform_sync",
      outcome_reason: "Stopped before it started: credit limit reached.",
    });

    expect(task).toMatchObject({
      id: "call-refused-1",
      failureCode: "usage_exhausted",
      failureDomain: "platform_sync",
      outcomeReason: "Stopped before it started: credit limit reached.",
    });
    expect(isCallNotStarted(task)).toBe(true);
  });
});
