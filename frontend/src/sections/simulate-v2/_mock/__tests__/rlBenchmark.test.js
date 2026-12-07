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

describe("an attempt's files", () => {
  it("a chat attempt has none; a browser attempt keeps a screenshot per step", async () => {
    const { attemptFilesOf } = await import("../rlBrowser");
    const attempt = {
      id: "a1",
      title: "Update the billing email",
      reward: 1,
      status: "Complete",
    };
    expect(
      attemptFilesOf(
        { id: "env-chat-banking", surface: "chat" },
        { id: "r1" },
        attempt,
      ),
    ).toEqual([]);
    const files = attemptFilesOf(
      { id: "env-browser", surface: "browser" },
      { id: "r1" },
      attempt,
    );
    expect(files.length).toBeGreaterThan(0);
    expect(
      files
        .filter((f) => f.kind === "Screenshot")
        .every((f) => /^step-\d\d-.+\.png$/.test(f.name)),
    ).toBe(true);
  });
});

describe("cost estimate", () => {
  it("counts train tasks only and follows the attempts the user sets", async () => {
    const { costEstimateOf, attemptsPatch } = await import("../rlRuns");
    const st = {
      lockedRelease: {
        version: "v1",
        at: "2026-12-01T10:00:00.000Z",
        splits: { train: ["a", "b", "c"], test: ["d"] },
      },
    };
    expect(costEstimateOf(st)).toMatchObject({
      tasks: 3,
      perTask: 20,
      each: 12,
      credits: 720,
    });
    expect(costEstimateOf({ ...st, ...attemptsPatch(5) }).credits).toBe(180);
    expect(attemptsPatch("x")).toBeNull();
    expect(attemptsPatch(0)).toBeNull();
  });
});
