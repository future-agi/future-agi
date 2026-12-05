import { describe, expect, it } from "vitest";
import { isRlEnv, rlUnavailableReasonOf } from "../release";
import { BENCH_TEST_ONLY, benchGraderOf } from "../rlBenchmark";

const env = (templateId) => ({
  id: `${templateId}-x1`,
  templateId,
  surface: "chat",
});

describe("RL on imported benchmarks", () => {
  it("a test-only benchmark has no RL training and says why", () => {
    const airline = env("env-bench-tau-airline");
    expect(benchGraderOf(airline)?.testOnly).toBe(true);
    expect(isRlEnv(airline)).toBe(false);
    expect(rlUnavailableReasonOf(airline)).toBe(BENCH_TEST_ONLY);
  });
  it("a benchmark with a train split trains, graded by its own grader", () => {
    const retail = env("env-bench-tau-retail");
    expect(benchGraderOf(retail)).toMatchObject({
      name: "τ-bench",
      testOnly: false,
    });
    expect(isRlEnv(retail)).toBe(true);
    expect(rlUnavailableReasonOf(retail)).toBe(null);
  });
  it("an environment of our own is not a benchmark", () => {
    expect(benchGraderOf({ id: "env-chat-banking", surface: "chat" })).toBe(
      null,
    );
    expect(isRlEnv({ id: "env-chat-banking", surface: "chat" })).toBe(true);
  });
});
