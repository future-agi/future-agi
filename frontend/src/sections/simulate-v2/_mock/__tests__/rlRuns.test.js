import { describe, expect, it } from "vitest";
import { getEnvironment } from "../environments";
import {
  compareScenarios,
  logInputsOf,
  passRateOf,
  previousRunOf,
  replayOf,
  testResultsOf,
  costEstimateOf,
  rewardTextOf,
  rlRunsOf,
} from "../rlRuns";
import { runLogOf, trialLogOf } from "../sandboxLogs";

const env = getEnvironment("env-chat-banking");
const scenarios = Array.from({ length: 10 }, (_, i) => ({
  id: `sc-${i}`,
  title: `Scenario ${i}`,
}));
const locked = {
  version: "v1",
  at: "2026-11-01T10:00:00.000Z",
  splits: {
    train: scenarios.slice(0, 8).map((s) => s.id),
    test: scenarios.slice(8).map((s) => s.id),
  },
};
const state = { scenarios, lockedRelease: locked };
const NOW = Date.parse("2026-12-01T10:00:00.000Z");
const runsOf = (e, st) => rlRunsOf(e, st, NOW);

describe("rlRunsOf", () => {
  it("has no runs until the environment is locked", () => {
    expect(runsOf(env, { scenarios })).toEqual([]);
  });

  it("is deterministic", () => {
    expect(runsOf(env, state)).toEqual(runsOf(env, state));
  });

  it("builds four runs from the train split only", () => {
    const runs = runsOf(env, state);
    expect(runs).toHaveLength(4);
    runs.forEach((r) =>
      r.attempts.forEach((a) =>
        expect(locked.splits.train).toContain(a.scenarioId),
      ),
    );
    expect(runs.some((r) => r.status === "Running")).toBe(true);
  });

  it("never counts a missing reward as 0", () => {
    runsOf(env, state).forEach((r) => {
      r.attempts.forEach((a) => {
        if (a.status === "Cancelled" || a.status === "Grading error")
          expect(a.reward).toBeNull();
        expect(rewardTextOf(a.reward)).toBe(
          a.reward == null ? "Not scored" : String(a.reward),
        );
      });
      expect(r.notScored).toBe(
        r.attempts.filter((a) => a.reward == null).length,
      );
      expect(r.scored + r.notScored).toBe(r.attempts.length);
    });
  });

  it("pass rate is passed over scored", () => {
    runsOf(env, state).forEach((r) => {
      const passed = r.attempts.filter((a) => a.reward === 1).length;
      const scored = r.attempts.filter((a) => a.reward != null).length;
      expect(r.passed).toBe(passed);
      expect(r.passRate).toBeCloseTo(passed / scored, 10);
      expect(passRateOf(r.attempts).rate).toBeCloseTo(passed / scored, 10);
    });
    expect(passRateOf([{ reward: null }]).rate).toBeNull();
  });

  it("charges 12 credits an attempt", () => {
    const [r] = runsOf(env, state);
    expect(r.credits).toBe(r.attempts.length * 12);
  });

  it("finds the previous run and compares scenarios", () => {
    const runs = runsOf(env, state);
    const prev = previousRunOf(runs, runs[0]);
    expect(prev.name).toBe("qwen-ckpt-11");
    expect(previousRunOf(runs, runs.at(-1))).toBeNull();
    const rows = compareScenarios(runs[0], prev);
    expect(rows).toHaveLength(8);
  });

  it("replays end on a result and name the failing tool call", () => {
    const [run] = runsOf(env, state);
    const failed = run.attempts.find((a) => a.reward === 0);
    const rp = replayOf(env, run, failed);
    expect(rp.steps.at(-1).who).toBe("result");
    expect(rp.steps.at(-1).text).toBe("Failed");
    expect(rp.steps.some((s) => s.failing)).toBe(true);
    expect(rp).toEqual(replayOf(env, run, failed));
  });

  it("feeds the run log with a log per attempt", () => {
    const [run] = runsOf(env, state);
    const { run: r, tasks } = logInputsOf(run, env);
    const log = runLogOf({ run: r, agent: null, tasks });
    expect(log).toBeTruthy();
    expect(trialLogOf(log, tasks[0].id, 0)).toBeTruthy();
  });
});

describe("replayOf marks the step the failure names", () => {
  it("the red step agrees with the Result row", () => {
    const runs = runsOf(env, state);
    runs.forEach((run) => {
      run.attempts
        .filter((a) => a.reward === 0)
        .forEach((a) => {
          const rp = replayOf(env, run, a);
          const steps = rp.steps.filter((s) => s.who !== "result");
          const f = String(a.failure || "");
          const red = steps.filter((s) => s.failing);
          expect(red.length).toBe(1);
          const order = f.match(/^(\S+) called before (\S+)$/);
          if (order) {
            expect(red[0].tool).toBe(order[1]);
            const at = steps.indexOf(red[0]);
            expect(steps.slice(0, at).some((s) => s.tool === order[2])).toBe(
              false,
            );
          }
          const args = f.match(/^Wrong arguments to (\S+)$/);
          if (args) expect(red[0].tool).toBe(args[1]);
          const twice = f.match(/^(\S+) called twice$/);
          if (twice)
            expect(
              steps.filter((s) => s.tool === twice[1]).length,
            ).toBeGreaterThanOrEqual(1);
        });
    });
  });
});

describe("test split and cost", () => {
  it("scores only finished runs, and compares each with the run before", () => {
    const runs = runsOf(env, state);
    const rows = testResultsOf(env, state, runs);
    rows.forEach(({ run, result, verdict, delta }) => {
      if (run.status !== "Done") {
        expect(result).toBeNull();
        expect(verdict).toBe("pending");
        return;
      }
      expect(result.total).toBe(locked.splits.test.length);
      expect(result.passed).toBeLessThanOrEqual(result.total);
      if (verdict === "better") expect(delta).toBeGreaterThan(0);
      if (verdict === "worse") expect(delta).toBeLessThan(0);
    });
    const ways = new Set(
      runs.filter((r) => r.status === "Done").map((r) => r.way),
    );
    expect(rows.filter((r) => r.verdict === "first").length).toBe(ways.size);
    rows
      .filter((r) => r.prev)
      .forEach((r) => expect(r.prev.way).toBe(r.run.way));
  });
  it("estimates a run's credits from the train split", () => {
    const c = costEstimateOf(state);
    expect(c.tasks).toBe(locked.splits.train.length);
    expect(c.credits).toBe(c.tasks * c.perTask * c.each);
  });
});
