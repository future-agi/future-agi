import { describe, it, expect } from "vitest";
import { runNameOf, successFrom } from "../leaderboardVersions";
import { shownTimeMs } from "../LeaderboardSummaryCells";

// An SDK / CLI ("Your code") run the matrix reads as having no Pass/fail
// evaluation: its own uploaded results are all the run has.
const numbersWithoutPassFail = (runId) => ({
  byRun: {
    [runId]: {
      rate: { noPassFail: true, rate: null, k: 0, n: 0 },
      recorded: {
        time: { ms: null, reason: "No time recorded for this run's tries" },
        perTask: { usd: null, reason: "No cost recorded" },
      },
    },
  },
});

const sdkRun = (extra = {}) => ({
  run_id: "r1",
  label: "#1",
  name: "nightly sdk check",
  experiment_name: null,
  task_kind: "external",
  status: "completed",
  success_rate: { passed: 2, total: 2 },
  latency_p50_ms: 2000,
  ...extra,
});

describe("a Your code run's row", () => {
  it("is named by the run's own name when it has no agent version or experiment", () => {
    expect(runNameOf(sdkRun())).toBe("nightly sdk check");
  });

  it("keeps an experiment name ahead of the run name, and is empty only with neither", () => {
    expect(runNameOf(sdkRun({ experiment_name: "Exp A" }))).toBe("Exp A");
    expect(runNameOf(sdkRun({ name: null }))).toBeNull();
    expect(runNameOf(sdkRun({ name: "   " }))).toBeNull();
  });

  it("shows the uploaded pass rate when the matrix has no Pass/fail evaluation for it", () => {
    const got = successFrom(numbersWithoutPassFail("r1"), sdkRun());
    expect(got).toMatchObject({ passed: 2, total: 2, rate: 1 });
  });

  it("still shows no figure for a run with no pass/fail evaluation and no uploaded rate", () => {
    expect(
      successFrom(numbersWithoutPassFail("r1"), sdkRun({ success_rate: null })),
    ).toBeNull();
  });

  it("shows the median time of the uploaded results when the matrix recorded none", () => {
    const context = { numbers: numbersWithoutPassFail("r1") };
    expect(shownTimeMs(sdkRun(), context)).toBe(2000);
  });

  it("prefers the matrix's recorded median time when it has one", () => {
    const numbers = numbersWithoutPassFail("r1");
    numbers.byRun.r1.recorded.time = { ms: 1200, reason: null };
    expect(shownTimeMs(sdkRun(), { numbers })).toBe(1200);
  });
});
