import { describe, expect, it } from "vitest";

import {
  SdkApiV1EvaluatePipelineVerdictCreateBody,
  SdkApiV1EvaluatePipelineVerdictCreateResponse,
} from "src/generated/api-contracts/api.zod";

// POST /sdk/api/v1/evaluate-pipeline/verdict/ sends null for a missing baseline
// version and for each gate value it lacks. These bodies are the shapes the route
// returns (sdk/tests/test_eval_ci_cd_verdict.py builds the same ones against the
// server), so a contract that drops a null fails here.

const CANDIDATE = { version: "v2", id: "4f6d2c1e-8a3b-4c5d-9e7f-1a2b3c4d5e6f" };
const BASELINE = { version: "v1", id: "5a7e3d2f-9b4c-4d6e-8f0a-2b3c4d5e6f7a" };

const gate = (overrides: Record<string, unknown>) => ({
  eval_template: "Score",
  candidate: 90,
  baseline: null,
  delta: null,
  min: null,
  max_drop: null,
  passed: null,
  reason: "met",
  ...overrides,
});

const completed = (result: Record<string, unknown>) => ({
  status: true,
  result: {
    message: "Verdict computed.",
    status: "completed",
    candidate: CANDIDATE,
    ...result,
  },
});

describe("the evaluate-pipeline verdict contract accepts the nulls the route sends", () => {
  it("an inconclusive verdict without a baseline version", () => {
    const parsed = SdkApiV1EvaluatePipelineVerdictCreateResponse.parse(
      completed({
        verdict: "inconclusive",
        baseline: null,
        gates: [gate({ max_drop: 5, reason: "baseline_required" })],
      }),
    );

    expect(parsed.result.baseline).toBeNull();
    expect(parsed.result.gates?.[0]).toMatchObject({
      baseline: null,
      delta: null,
      min: null,
      passed: null,
    });
  });

  it("a gate whose candidate has no result", () => {
    const parsed = SdkApiV1EvaluatePipelineVerdictCreateResponse.parse(
      completed({
        verdict: "inconclusive",
        baseline: null,
        gates: [
          gate({
            candidate: null,
            min: 50,
            reason: "candidate_missing_result",
          }),
        ],
      }),
    );

    expect(parsed.result.gates?.[0]).toMatchObject({
      candidate: null,
      max_drop: null,
      passed: null,
    });
  });

  it("a decided verdict with a baseline keeps its values", () => {
    const parsed = SdkApiV1EvaluatePipelineVerdictCreateResponse.parse(
      completed({
        verdict: "fail",
        baseline: BASELINE,
        gates: [
          gate({
            candidate: 80,
            baseline: 90,
            delta: -10,
            max_drop: 5,
            passed: false,
            reason: "drop_exceeds_max",
          }),
        ],
      }),
    );

    expect(parsed.result.baseline).toEqual(BASELINE);
    expect(parsed.result.gates?.[0].passed).toBe(false);
  });

  it("a processing response has no verdict, versions or gates", () => {
    expect(
      SdkApiV1EvaluatePipelineVerdictCreateResponse.parse({
        status: true,
        result: {
          message:
            "Evaluations are being processed. Please try again in a few minutes.",
          status: "processing",
        },
      }).result.status,
    ).toBe("processing");
  });

  it("still refuses a wrong type or a null reason", () => {
    expect(() =>
      SdkApiV1EvaluatePipelineVerdictCreateResponse.parse(
        completed({ verdict: "pass", gates: [gate({ candidate: "90" })] }),
      ),
    ).toThrow();
    expect(() =>
      SdkApiV1EvaluatePipelineVerdictCreateResponse.parse(
        completed({ verdict: "inconclusive", gates: [gate({ reason: null })] }),
      ),
    ).toThrow();
  });

  it("a request may send baseline_version as null", () => {
    expect(
      SdkApiV1EvaluatePipelineVerdictCreateBody.parse({
        project_name: "checkout-agent",
        candidate_version: "v2",
        baseline_version: null,
        gates: [{ eval_template: "Score", min: 50 }],
      }).baseline_version,
    ).toBeNull();
  });
});
