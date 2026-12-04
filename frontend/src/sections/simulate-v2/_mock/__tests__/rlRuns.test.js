import { describe, expect, it } from "vitest";
import { getEnvironment } from "../environments";
import {
  canScoreOnTest,
  comparableRunsOf,
  compareRuns,
  compareScenarios,
  variantOfScenarioId,
  costEstimateOf,
  keyCheckOf,
  logInputsOf,
  nextRunNameOf,
  passRateOf,
  previousRunOf,
  replayOf,
  rewardTextOf,
  rlRunningCountOf,
  rlRunsOf,
  testResultsOf,
  testRunPatch,
  testingOf,
  TEST_RUN_MS,
} from "../rlRuns";
import {
  canLockSplit,
  isRlEnv,
  lockPatch,
  nextSplitOf,
  revokeKeyPatch,
  splitOf,
  unlockPatch,
} from "../release";
import { rlWaysOf } from "../rlWays";
import { rlOrsExampleOf } from "../rlCode";
import { runLogOf, trialLogOf } from "../sandboxLogs";

const env = getEnvironment("env-chat-banking");
const scenarios = Array.from({ length: 12 }, (_, i) => ({
  id: `sc-${i}`,
  title: `Scenario ${i}`,
  subActors: [],
}));
const LOCK_AT = "2026-12-01T10:00:00.000Z";
const KEY_AT = "2026-12-01T10:05:00.000Z";
const locked = {
  version: "v1",
  at: LOCK_AT,
  splits: {
    train: scenarios.slice(0, 8).map((s) => s.id),
    test: scenarios.slice(8).map((s) => s.id),
  },
};
const key = { id: "k1", masked: "fi_rl_••••1234", createdAt: KEY_AT };
const state = { scenarios, lockedRelease: locked, rlKeys: [key] };
/* Long enough after the key for every run to have started, within the live run's two hours. */
const NOW = Date.parse(KEY_AT) + 40 * 60000;
const LATER = Date.parse(KEY_AT) + 3 * 3600000;
const runsOf = (e, st, now = NOW) => rlRunsOf(e, st, now);

describe("rlRunsOf", () => {
  it("has no runs until the environment is locked", () => {
    expect(runsOf(env, { scenarios, rlKeys: [key] })).toEqual([]);
  });

  it("has no runs until a key exists", () => {
    expect(runsOf(env, { ...state, rlKeys: [] })).toEqual([]);
    expect(rlRunningCountOf({ ...state, rlKeys: [] }, NOW)).toBe(0);
    expect(runsOf(env, state).length).toBeGreaterThan(0);
  });

  it("starts every run after the lock and after the key", () => {
    const runs = runsOf(env, state);
    runs.forEach((r) => {
      expect(Date.parse(r.startedAt)).toBeGreaterThan(Date.parse(LOCK_AT));
      expect(Date.parse(r.startedAt)).toBeGreaterThan(Date.parse(KEY_AT));
      expect(Date.parse(r.startedAt)).toBeLessThanOrEqual(NOW);
    });
  });

  it("shows a run only once it has started", () => {
    const early = Date.parse(KEY_AT) + 6 * 1000;
    expect(runsOf(env, state, early).length).toBeLessThan(
      runsOf(env, state).length,
    );
  });

  it("keeps the live run Running for two hours, then Done with every attempt", () => {
    const live = (now) => runsOf(env, state, now).find((r) => r.id === "ckpt-12");
    expect(live(NOW).status).toBe("Running");
    expect(rlRunningCountOf(state, NOW)).toBe(1);
    const done = live(LATER);
    expect(done.status).toBe("Done");
    expect(done.attemptCount).toBe(locked.splits.train.length * 20);
    expect(rlRunningCountOf(state, LATER)).toBe(0);
    expect(live(NOW).attemptCount).toBeLessThan(done.attemptCount);
    /* the attempts it had stay the same */
    expect(done.attempts.slice(0, live(NOW).attemptCount)).toEqual(
      live(NOW).attempts,
    );
  });

  it("counts the running runs by the same rule as the list", () => {
    [NOW, LATER].forEach((now) =>
      expect(rlRunningCountOf(state, now)).toBe(
        runsOf(env, state, now).filter((r) => r.status === "Running").length,
      ),
    );
  });

  it("is deterministic", () => {
    expect(runsOf(env, state)).toEqual(runsOf(env, state));
  });

  it("builds five runs from the train split only", () => {
    const runs = runsOf(env, state);
    expect(runs).toHaveLength(5);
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

  it("charges 12 credits an attempt, and nothing for a cancelled one", () => {
    const [r] = runsOf(env, state);
    const cancelled = r.attempts.filter((a) => a.status === "Cancelled");
    expect(cancelled.length).toBeGreaterThan(0);
    cancelled.forEach((a) => expect(a.credits).toBe(0));
    r.attempts
      .filter((a) => a.status !== "Cancelled")
      .forEach((a) => expect(a.credits).toBe(12));
    expect(r.credits).toBe((r.attempts.length - cancelled.length) * 12);
    /* a grading error is still charged */
    const errors = r.attempts.filter((a) => a.status === "Grading error");
    errors.forEach((a) => expect(a.credits).toBe(12));
  });

  it("compares a run only with an earlier run of the same way in", () => {
    const runs = runsOf(env, state);
    const byName = (n) => runs.find((r) => r.name === n);
    expect(previousRunOf(runs, byName("qwen-ckpt-12")).name).toBe(
      "qwen-ckpt-11",
    );
    expect(previousRunOf(runs, byName("support-agent@b72c")).name).toBe(
      "support-agent@a41f",
    );
    /* the first of each way has nothing to compare with */
    expect(previousRunOf(runs, byName("support-agent@a41f"))).toBeNull();
    expect(previousRunOf(runs, byName("qwen-ckpt-10"))).toBeNull();
    runs.forEach((r) => {
      const prev = previousRunOf(runs, r);
      if (prev) expect(prev.way).toBe(r.way);
      comparableRunsOf(runs, r).forEach((o) => expect(o.way).toBe(r.way));
    });
    expect(comparableRunsOf(runs, byName("support-agent@a41f"))).toHaveLength(
      1,
    );
    const rows = compareScenarios(runs[0], previousRunOf(runs, runs[0]));
    expect(rows).toHaveLength(8);
  });

  it("suggests a run name nothing has used", () => {
    const runs = runsOf(env, state);
    ["agent", "model"].forEach((way) =>
      expect(runs.map((r) => r.name)).not.toContain(nextRunNameOf(runs, way)),
    );
    expect(nextRunNameOf(runs, "model")).toBe("qwen-ckpt-13");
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

describe("compare runs", () => {
  it("reads earlier → later whatever order the runs are picked in", () => {
    const runs = runsOf(env, state, LATER);
    const later = runs[0];
    const earlier = previousRunOf(runs, later);
    const one = compareRuns(later, earlier);
    const two = compareRuns(earlier, later);
    expect(one.from.id).toBe(earlier.id);
    expect(one.to.id).toBe(later.id);
    expect(two.from.id).toBe(earlier.id);
    expect(one.delta).toBe(two.delta);
    /* every scenario is better, worse or about the same, worst first */
    expect(one.better + one.worse + one.same).toBe(
      one.rows.filter((r) => r.change !== "none").length,
    );
    const deltas = one.rows.map((r) => r.delta).filter((d) => d != null);
    expect(deltas).toEqual([...deltas].sort((x, y) => x - y));
  });

  it("names a scenario's variant from its id", () => {
    expect(variantOfScenarioId("env-chat-banking-core-0-off-topic")).toBe(
      "off topic",
    );
    expect(variantOfScenarioId("env-x-core-3-rushed")).toBe("rushed");
    expect(variantOfScenarioId("plain")).toBeNull();
  });
});

describe("test split and cost", () => {
  it("scores only what a test run recorded, always against the same way", () => {
    const runs = runsOf(env, state, LATER);
    const rows = testResultsOf(env, state, runs);
    const row = (name) => rows.find((r) => r.run.name === name);
    /* the earlier finished agent run is seeded; the newer one is not scored yet */
    expect(row("support-agent@a41f").verdict).toBe("first");
    expect(row("support-agent@a41f").result.total).toBe(
      locked.splits.test.length,
    );
    expect(row("support-agent@b72c").verdict).toBe("pending");
    expect(row("support-agent@b72c").result).toBeNull();
    /* a model checkpoint has no way to be scored on test */
    ["qwen-ckpt-10", "qwen-ckpt-11", "qwen-ckpt-12"].forEach((n) => {
      expect(row(n).verdict).toBe("unscored");
      expect(row(n).result).toBeNull();
    });
  });

  it("records a test run for a finished agent run and compares it", () => {
    const runs = runsOf(env, state, LATER);
    const newest = runs.find((r) => r.name === "support-agent@b72c");
    expect(canScoreOnTest(newest)).toBe(true);
    const patch = testRunPatch(env, state, newest, NOW + 1000);
    expect(patch.rlTestRuns).toHaveLength(1);
    expect(patch.rlTestRuns[0].runId).toBe(newest.id);
    const next = { ...state, ...patch };
    const row = testResultsOf(env, next, runsOf(env, next, LATER)).find(
      (r) => r.run.id === newest.id,
    );
    expect(row.result.total).toBe(locked.splits.test.length);
    expect(row.prev.name).toBe("support-agent@a41f");
    expect(["better", "worse", "same"]).toContain(row.verdict);
    if (row.verdict === "better") expect(row.delta).toBeGreaterThan(0);
    if (row.verdict === "worse") expect(row.delta).toBeLessThan(0);
    /* deterministic, and a little below the train pass rate */
    expect(testRunPatch(env, state, newest, NOW + 5).rlTestRuns[0].passed).toBe(
      patch.rlTestRuns[0].passed,
    );
    const t = patch.rlTestRuns[0];
    expect(t.passed / t.total).toBeLessThanOrEqual(
      newest.passRate + 0.5 / t.total,
    );
  });

  it("shows a started test run as testing until it ends, then scores it", () => {
    const runs = runsOf(env, state, LATER);
    const newest = runs.find((r) => r.name === "support-agent@b72c");
    const next = { ...state, ...testRunPatch(env, state, newest, LATER) };
    expect(testingOf(next, LATER + 1000)[newest.id]).toBe(LATER + TEST_RUN_MS);
    const during = testResultsOf(env, next, runs, LATER + 1000).find(
      (r) => r.run.id === newest.id,
    );
    expect(during.verdict).toBe("testing");
    expect(during.result).toBeNull();
    expect(during.endsAt).toBe(LATER + TEST_RUN_MS);
    const after = testResultsOf(env, next, runs, LATER + TEST_RUN_MS + 1).find(
      (r) => r.run.id === newest.id,
    );
    expect(["better", "worse", "same"]).toContain(after.verdict);
    expect(after.endsAt).toBeNull();
  });

  it("scores neither a running run nor a model checkpoint", () => {
    const runs = runsOf(env, state);
    const live = runs.find((r) => r.status === "Running");
    expect(canScoreOnTest(live)).toBe(false);
    expect(testRunPatch(env, state, live)).toBeNull();
    const model = runs.find((r) => r.way === "model" && r.status === "Done");
    expect(testRunPatch(env, state, model)).toBeNull();
    expect(testResultsOf(env, state, runs).find((r) => r.run.id === live.id).verdict).toBe(
      "training",
    );
  });

  it("ignores a test run recorded before the lock", () => {
    const runs = runsOf(env, state, LATER);
    const newest = runs.find((r) => r.name === "support-agent@b72c");
    const stale = {
      ...state,
      rlTestRuns: [
        { runId: newest.id, at: "2026-11-01T00:00:00.000Z", passed: 1, total: 4 },
      ],
    };
    expect(
      testResultsOf(env, stale, runs).find((r) => r.run.id === newest.id)
        .verdict,
    ).toBe("pending");
  });

  it("estimates a run's credits from the train split", () => {
    const c = costEstimateOf(state);
    expect(c.tasks).toBe(locked.splits.train.length);
    expect(c.credits).toBe(c.tasks * c.perTask * c.each);
  });
});

describe("keys", () => {
  it("fails the check for a missing or revoked key", () => {
    expect(keyCheckOf({ ...state, rlKeys: [] }).ok).toBe(false);
    expect(keyCheckOf(state).ok).toBe(true);
    const revoked = { ...state, ...revokeKeyPatch(state, "k1", NOW) };
    expect(keyCheckOf(revoked)).toEqual({ ok: false, reason: "revoked" });
  });

  it("cancels the running run when the key is revoked", () => {
    const revoked = { ...state, ...revokeKeyPatch(state, "k1", NOW) };
    const live = runsOf(env, revoked, NOW + 60000).find(
      (r) => r.id === "ckpt-12",
    );
    expect(live.status).toBe("Cancelled");
    expect(rlRunningCountOf(revoked, NOW + 60000)).toBe(0);
    /* it stays cancelled, even with a new key */
    const again = {
      ...revoked,
      rlKeys: [{ ...key, id: "k2", createdAt: new Date(NOW).toISOString() }, ...revoked.rlKeys],
    };
    expect(
      runsOf(env, again, NOW + 60000).find((r) => r.id === "ckpt-12").status,
    ).toBe("Cancelled");
  });
});

const grown2 = (st) => ({
  ...st,
  scenarios: [...st.scenarios, { id: "sc-extra", title: "Extra", subActors: [] }],
});

describe("lock lifecycle", () => {
  it("unlocks, keeps the keys, stops running attempts and remembers the lock", () => {
    const patch = unlockPatch(state, NOW);
    expect(patch.lockedRelease).toBeNull();
    expect(patch.rlLockHistory).toHaveLength(1);
    expect(patch.rlLockHistory[0]).toMatchObject({
      version: "v1",
      at: LOCK_AT,
      splits: locked.splits,
    });
    expect(patch.rlKeys).toBeUndefined();
    const next = { ...state, ...patch };
    expect(rlRunningCountOf(next, NOW + 1000)).toBe(0);
    expect(runsOf(env, next)).toEqual([]);
  });

  it("keeps each scenario's split when it is locked again", () => {
    /* move two scenarios against the seeded split, lock, unlock, add one, lock again */
    const moved = {
      ...state,
      lockedRelease: null,
      rlSplitMoves: { "sc-0": "test", "sc-11": "train" },
    };
    const first = lockPatch(env, moved, NOW);
    const lockedOnce = { ...moved, ...first };
    expect(first.lockedRelease.splits.test).toContain("sc-0");
    expect(first.lockedRelease.splits.train).toContain("sc-11");
    const off = { ...lockedOnce, ...unlockPatch(lockedOnce, NOW + 1000) };
    const grown = {
      ...off,
      rlSplitMoves: {},
      scenarios: [...scenarios, { id: "sc-new", title: "New", subActors: [] }],
    };
    const next = nextSplitOf(grown);
    expect(next.test).toContain("sc-0");
    expect(next.train).toContain("sc-11");
    first.lockedRelease.splits.train.forEach((id) =>
      expect(next.train).toContain(id),
    );
    expect(next.of("sc-new")).toBeTruthy();
    /* locking over a lock in force keeps its splits too, and stops its runs */
    const over = lockPatch(env, grown2(lockedOnce), NOW + 2000);
    expect(over.rlLockHistory).toHaveLength(1);
    expect(over.rlCancelledAt).toBeTruthy();
    expect(over.lockedRelease.splits.test).toContain("sc-0");
  });

  it("needs both splits to lock", () => {
    expect(canLockSplit({ scenarios })).toBe(true);
    expect(canLockSplit({ scenarios: scenarios.slice(0, 1) })).toBe(false);
    expect(canLockSplit({ scenarios: [] })).toBe(false);
    expect(splitOf({ scenarios }).train.length).toBeGreaterThan(0);
  });
});

describe("isRlEnv", () => {
  it("is true for chat and browser environments only", () => {
    expect(isRlEnv({ surface: "chat" })).toBe(true);
    expect(isRlEnv({ surface: "browser" })).toBe(true);
    expect(isRlEnv({ template: { surface: "browser" } })).toBe(true);
    ["voice", "computer", "coding", "cli", "email", "sim", "mcp", "api", "multi"].forEach(
      (surface) => expect(isRlEnv({ surface })).toBe(false),
    );
    expect(isRlEnv({ type: "chat" })).toBe(true);
    expect(isRlEnv({ typeLabel: "Chat" })).toBe(true);
    ["chat_webhook", "api_agent", "mcp_agent"].forEach((agentType) =>
      expect(isRlEnv({ agentType })).toBe(true),
    );
    ["voice_platform", "coding_agent", "sim_agent"].forEach(
      (agentType) => expect(isRlEnv({ agentType })).toBe(false),
    );
    ["voice", "coding", "computer"].forEach((type) =>
      expect(isRlEnv({ type, typeLabel: type })).toBe(false),
    );
    expect(isRlEnv({ agentType: "browser_agent" })).toBe(true);
    expect(isRlEnv(null)).toBe(false);
  });
});

describe("ways in", () => {
  it("enables hosting your agent only with an agent we host from source", () => {
    const wayOf = (st, id) => rlWaysOf(env, st).find((w) => w.id === id);
    expect(wayOf(state, "train_my_model").label).toBe(
      "We host your agent, it calls your model",
    );
    expect(wayOf(state, "train_my_model")).toMatchObject({
      enabled: false,
      reason: "Needs an agent we host from source",
    });
    const platform = {
      ...state,
      agent: { sourceKind: "platform", values: { provider: "vapi", agentId: "a1" } },
    };
    expect(wayOf(platform, "train_my_model").enabled).toBe(false);
    const repo = {
      ...state,
      agent: { sourceKind: "repo", values: { repoUrl: "https://github.com/acme/agent" } },
    };
    expect(wayOf(repo, "train_my_model").enabled).toBe(true);
    expect(wayOf(state, "whole_agent").enabled).toBe(true);
  });
});

describe("one code story", () => {
  it("uses the RL endpoint and the key headers, and no invented SDK", () => {
    const code = rlOrsExampleOf(env, "anthropic");
    expect(code).toContain("https://api.futureagi.com/simulate/api/rl/v1");
    expect(code).toContain("X-API-Key");
    expect(code).toContain("X-Secret-Key");
    expect(code).toContain("format=anthropic");
    expect(code).not.toMatch(/futureagi import|client\.rl/);
  });
});
