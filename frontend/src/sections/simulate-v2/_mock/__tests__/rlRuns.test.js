import { describe, expect, it } from "vitest";
import { getEnvironment } from "../environments";
import {
  canScoreOnTest,
  closeCallPts,
  tooCloseToCall,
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
  RL_ROUNDS,
  UNTAGGED_ATTEMPTS,
  baselineOf,
  baselinePatch,
  passRulesOf,
  roundsOf,
  tryAttemptOf,
  tryPatch,
  triersOf,
  triesSummaryOf,
  tryCostOf,
  tryableOf,
  untaggedRunOf,
  varyCheckOf,
  varyTextOf,
  varyPatch,
  varyDoneOf,
  testResultsOf,
  testRunPatch,
  testingOf,
  TEST_RUN_MS,
  notScoredHotspotOf,
  tryRunningOf,
  TRY_MS,
} from "../rlRuns";
import {
  canLockSplit,
  isRlEnv,
  rlUnavailableReasonOf,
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
    const live = (now) =>
      runsOf(env, state, now).find((r) => r.id === "ckpt-12");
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
  it("tests agent runs and checkpoints with an address by themselves", () => {
    const runs = runsOf(env, state, LATER);
    const rows = testResultsOf(env, state, runs, LATER);
    const row = (name) => rows.find((r) => r.run.name === name);
    /* agent runs score themselves, compared within the same way */
    expect(row("support-agent@a41f").verdict).toBe("first");
    expect(row("support-agent@a41f").result.total).toBe(
      locked.splits.test.length,
    );
    expect(row("support-agent@b72c").result).not.toBeNull();
    expect(row("support-agent@b72c").prev.name).toBe("support-agent@a41f");
    /* checkpoints that sent model_address score themselves too */
    ["qwen-ckpt-11", "qwen-ckpt-12"].forEach((n) =>
      expect(row(n).result).not.toBeNull(),
    );
    /* one that sent no address waits for the button */
    expect(row("qwen-ckpt-10").verdict).toBe("pending");
    expect(row("qwen-ckpt-10").result).toBeNull();
    /* still training: no test yet; just finished: testing for a while */
    const live = testResultsOf(env, state, runsOf(env, state, NOW), NOW).find(
      (r) => r.run.name === "qwen-ckpt-12",
    );
    expect(live.verdict).toBe("training");
    const ended = runs.find((r) => r.name === "qwen-ckpt-12");
    const justAfter = Date.parse(ended.endedAt) + 1000;
    expect(
      testResultsOf(env, state, runs, justAfter).find(
        (r) => r.run.name === "qwen-ckpt-12",
      ).verdict,
    ).toBe("testing");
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
    const newest = runs.find((r) => r.name === "qwen-ckpt-10");
    const next = {
      ...state,
      ...testRunPatch(env, state, newest, LATER, {
        address: "https://models.example.com/v1",
      }),
    };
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
    expect(after.result).not.toBeNull();
    expect(after.endsAt).toBeNull();
  });

  it("scores no running run, and a model checkpoint only with an https address", () => {
    const runs = runsOf(env, state);
    const live = runs.find((r) => r.status === "Running");
    expect(canScoreOnTest(live)).toBe(false);
    expect(testRunPatch(env, state, live)).toBeNull();
    const model = runs.find((r) => r.way === "model" && r.status === "Done");
    expect(testRunPatch(env, state, model)).toBeNull();
    expect(
      testResultsOf(env, state, runs).find((r) => r.run.id === live.id).verdict,
    ).toBe("training");
  });

  it("ignores a test run recorded before the lock", () => {
    const runs = runsOf(env, state, LATER);
    const newest = runs.find((r) => r.name === "qwen-ckpt-10");
    const stale = {
      ...state,
      rlTestRuns: [
        {
          runId: newest.id,
          at: "2026-11-01T00:00:00.000Z",
          passed: 1,
          total: 4,
        },
      ],
    };
    expect(
      testResultsOf(env, stale, runs, LATER).find((r) => r.run.id === newest.id)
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
      rlKeys: [
        { ...key, id: "k2", createdAt: new Date(NOW).toISOString() },
        ...revoked.rlKeys,
      ],
    };
    expect(
      runsOf(env, again, NOW + 60000).find((r) => r.id === "ckpt-12").status,
    ).toBe("Cancelled");
  });
});

const grown2 = (st) => ({
  ...st,
  scenarios: [
    ...st.scenarios,
    { id: "sc-extra", title: "Extra", subActors: [] },
  ],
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
  it("is true for every environment except voice, as the backend allows", () => {
    [
      "chat",
      "browser",
      "computer",
      "coding",
      "cli",
      "email",
      "sim",
      "mcp",
      "api",
      "multi",
    ].forEach((surface) => expect(isRlEnv({ surface })).toBe(true));
    expect(isRlEnv({ template: { surface: "browser" } })).toBe(true);
    expect(isRlEnv({ surface: "voice" })).toBe(false);
    expect(isRlEnv({ template: { surface: "voice" } })).toBe(false);
    expect(isRlEnv({ type: "chat" })).toBe(true);
    expect(isRlEnv({ typeLabel: "Chat" })).toBe(true);
    [
      "chat_webhook",
      "api_agent",
      "mcp_agent",
      "coding_agent",
      "sim_agent",
      "browser_agent",
    ].forEach((agentType) => expect(isRlEnv({ agentType })).toBe(true));
    expect(isRlEnv({ agentType: "voice_platform" })).toBe(false);
    expect(isRlEnv({ type: "voice", typeLabel: "Voice" })).toBe(false);
    expect(isRlEnv(null)).toBe(false);
  });

  it("says why only for voice", () => {
    expect(rlUnavailableReasonOf({ surface: "multi" })).toBe(null);
    expect(rlUnavailableReasonOf({ surface: "mcp" })).toBe(null);
    expect(rlUnavailableReasonOf({ surface: "voice" })).toBe(
      "RL sessions run chat environments only; this environment is a voice environment.",
    );
  });
});

describe("ways in", () => {
  it("enables hosting your agent only with an agent we host from source", () => {
    const wayOf = (st, id) => rlWaysOf(env, st).find((w) => w.id === id);
    expect(wayOf(state, "train_my_model").label).toBe(
      "Future AGI runs my agent, I host the model",
    );
    expect(wayOf(state, "train_my_model")).toMatchObject({
      enabled: false,
      reason: "Needs an agent we host from source",
    });
    const platform = {
      ...state,
      agent: {
        sourceKind: "platform",
        values: { provider: "vapi", agentId: "a1" },
      },
    };
    expect(wayOf(platform, "train_my_model").enabled).toBe(false);
    const repo = {
      ...state,
      agent: {
        sourceKind: "repo",
        values: { repoUrl: "https://github.com/acme/agent" },
      },
    };
    expect(wayOf(repo, "train_my_model").enabled).toBe(true);
    expect(wayOf(state, "whole_agent").enabled).toBe(true);
    expect(wayOf(state, "whole_agent").label).toBe("My agent runs on my side");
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

describe("try a task", () => {
  const unlocked = { scenarios, rlKeys: [] };
  it("plays train tasks only, locked or not", () => {
    const train = new Set(locked.splits.train);
    tryableOf(state).forEach((t) => expect(train.has(t.id)).toBe(true));
    expect(tryableOf(state)).toHaveLength(8);
    /* before the lock: the tasks the seeded split puts in train */
    const seeded = new Set(nextSplitOf(unlocked).train);
    expect(tryableOf(unlocked).length).toBeGreaterThan(0);
    tryableOf(unlocked).forEach((t) => expect(seeded.has(t.id)).toBe(true));
    const testId = locked.splits.test[0];
    expect(
      tryPatch(env, state, testId, { kind: "stock", model: "gpt-4.1-mini" }),
    ).toBeNull();
    const seededTest = nextSplitOf(unlocked).test[0];
    expect(tryPatch(env, unlocked, seededTest, { kind: "agent" })).toBeNull();
  });

  it("stores a deterministic try and summarises the tries", () => {
    const who = { kind: "stock", model: "gpt-4.1-mini" };
    const id = locked.splits.train[0];
    const p = tryPatch(env, state, id, who, 1000);
    expect(p.rlTries).toHaveLength(1);
    expect(p.rlTries[0]).toMatchObject({ scenarioId: id, who });
    expect([0, 1]).toContain(p.rlTries[0].reward);
    expect(tryPatch(env, state, id, who, 2000).rlTries[0].reward).toBe(
      p.rlTries[0].reward,
    );
    const next = { ...state, ...p };
    const second = tryPatch(env, next, locked.splits.train[1], who, 3000);
    expect(second.rlTries).toHaveLength(2);
    expect(second.rlTries[1].id).toBe(p.rlTries[0].id);
    const text = triesSummaryOf({ ...next, ...second });
    expect(text).toMatch(/^2 tries · last: (Passed|Failed)$/);
    expect(triesSummaryOf(state)).toBeNull();
  });

  it("offers the environment's agent only when it has one, and needs an https address", () => {
    expect(triersOf(env, state).map((w) => w.kind)).toEqual([
      "stock",
      "stock",
      "address",
    ]);
    const withAgent = {
      ...state,
      agent: {
        sourceKind: "platform",
        values: { provider: "vapi", agentId: "a1" },
      },
    };
    expect(triersOf(env, withAgent)[0].label).toMatch(
      /^This environment's agent: /,
    );
    expect(triersOf(env, state).some((w) => /GPT-4.1 mini/.test(w.label))).toBe(
      true,
    );
    const id = locked.splits.train[0];
    expect(
      tryPatch(env, state, id, {
        kind: "address",
        address: "http://x.example.com",
      }),
    ).toBeNull();
    expect(
      tryPatch(env, state, id, {
        kind: "address",
        address: "https://m.example.com/v1",
      }).rlTries[0].who.kind,
    ).toBe("address");
    expect(tryCostOf({ kind: "agent" })).toBe("≈ 12 credits");
    expect(tryCostOf({ kind: "address" })).toBe(
      "≈ 12 credits · your model server's cost is yours",
    );
  });

  it("opens as an attempt with a replay and a grade", () => {
    const id = locked.splits.train[0];
    let st = state;
    for (let i = 0; i < 4; i += 1) {
      st = {
        ...st,
        ...tryPatch(
          env,
          st,
          locked.splits.train[i],
          { kind: "stock", model: "gpt-4.1-mini" },
          100 + i,
        ),
      };
    }
    expect(id).toBeTruthy();
    st.rlTries.forEach((t) => {
      const { run, attempt } = tryAttemptOf(env, st, t);
      expect(attempt.kind).toBe("try");
      expect(attempt.credits).toBe(12);
      const rp = replayOf(env, run, attempt);
      expect(rp.steps.at(-1).who).toBe("result");
      expect(rp.reward).toBe(t.reward);
    });
  });
});

describe("rounds and untagged attempts", () => {
  it("tags every attempt with a round, and the series follows the rounds", () => {
    const runs = runsOf(env, state, LATER);
    runs.forEach((r) => {
      r.attempts.forEach((a) => {
        expect(a.round).toBeGreaterThanOrEqual(1);
        expect(a.round).toBeLessThanOrEqual(RL_ROUNDS);
      });
      expect(r.rounds.length).toBeLessThanOrEqual(RL_ROUNDS);
      expect(r.series).toEqual(r.rounds.map((x) => x.rate));
      expect(r.rounds).toEqual(roundsOf(r.attempts));
      /* rounds only go up through the run */
      const seq = r.attempts.map((a) => a.round);
      expect([...seq].sort((a, b) => a - b)).toEqual(seq);
    });
    const done = runs.find((r) => r.id === "agent");
    expect(done.rounds.at(-1).round).toBe(RL_ROUNDS);
    expect(done.rounds[0].rate).toBeLessThan(done.rounds.at(-1).rate);
  });

  it("has an untagged batch with no curve, no way and no round", () => {
    const u = untaggedRunOf(env, state, NOW);
    expect(u.untagged).toBe(true);
    expect(u.name).toBe("Untagged attempts");
    expect(u.attemptCount).toBe(UNTAGGED_ATTEMPTS);
    expect(u.series).toEqual([]);
    expect(u.rounds).toEqual([]);
    expect(u.way).toBeNull();
    u.attempts.forEach((a) => expect(a.round).toBeNull());
    expect(roundsOf(u.attempts)).toEqual([]);
    /* never one of the training runs, so never compared */
    expect(runsOf(env, state, NOW).map((r) => r.id)).not.toContain("untagged");
    expect(untaggedRunOf(env, { ...state, rlKeys: [] }, NOW)).toBeNull();
    expect(untaggedRunOf(env, { scenarios }, NOW)).toBeNull();
  });
});

describe("model checkpoints through their address", () => {
  const runs = runsOf(env, state, LATER);
  const ckpt = (n) => runs.find((r) => r.name === `qwen-ckpt-${n}`);
  const ADDRESS = "https://my-model.example.com/v1";

  it("needs an https address", () => {
    expect(testRunPatch(env, state, ckpt(11), NOW)).toBeNull();
    expect(
      testRunPatch(env, state, ckpt(11), NOW, {
        address: "http://m.example.com",
      }),
    ).toBeNull();
    expect(
      testRunPatch(env, state, ckpt(12), LATER, { address: ADDRESS }),
    ).not.toBeNull();
  });

  it("scores this and the earlier checkpoint, then compares same-way", () => {
    const p = testRunPatch(env, state, ckpt(11), LATER, { address: ADDRESS });
    expect(p.rlTestRuns.map((t) => t.runId).sort()).toEqual(
      [ckpt(10).id, ckpt(11).id].sort(),
    );
    p.rlTestRuns.forEach((t) => {
      expect(t.address).toBe(ADDRESS);
      expect(t.total).toBe(locked.splits.test.length);
    });
    const next = { ...state, ...p };
    const rows = testResultsOf(env, next, runs, LATER + TEST_RUN_MS + 1);
    const row = (n) => rows.find((r) => r.run.id === ckpt(n).id);
    expect(row(10).verdict).toBe("first");
    expect(["better", "worse", "same"]).toContain(row(11).verdict);
    expect(row(11).prev.name).toBe("qwen-ckpt-10");
    /* an agent run is never the comparison for a model */
    expect(row(11).prev.way).toBe("model");
    /* the agent rows keep their own history */
    expect(rows.find((r) => r.run.name === "support-agent@a41f").verdict).toBe(
      "first",
    );
    /* deterministic, a little below the train pass rate */
    expect(
      testRunPatch(env, state, ckpt(11), LATER, { address: ADDRESS }),
    ).toEqual(p);
    const mine = p.rlTestRuns.find((t) => t.runId === ckpt(11).id);
    expect(mine.passed / mine.total).toBeLessThanOrEqual(
      ckpt(11).passRate + 0.5 / mine.total,
    );
    expect(testingOf(next, LATER + 1000)[ckpt(11).id]).toBe(
      LATER + TEST_RUN_MS,
    );
  });

  it("scores only the earlier checkpoint that has no score yet", () => {
    const first = testRunPatch(env, state, ckpt(11), LATER, {
      address: ADDRESS,
    });
    const next = { ...state, ...first };
    /* ckpt-10 already has a score: only the new one is added */
    const again = testRunPatch(env, next, ckpt(11), LATER + 60000, {
      address: ADDRESS,
    });
    expect(
      again.rlTestRuns.filter((t) => t.runId === ckpt(10).id),
    ).toHaveLength(1);
  });
});

describe("before training", () => {
  it("records the starting score and compares the first trained version to it", () => {
    const runs = runsOf(env, state, LATER);
    expect(baselineOf(state)).toBeNull();
    const p = baselinePatch(env, state, NOW);
    expect(p.rlBaseline.total).toBe(locked.splits.test.length);
    expect(p.rlBaseline.passed).toBeLessThanOrEqual(p.rlBaseline.total);
    expect(baselinePatch(env, state, NOW + 5).rlBaseline.passed).toBe(
      p.rlBaseline.passed,
    );
    const next = { ...state, ...p };
    expect(baselineOf(next).rate).toBe(
      p.rlBaseline.passed / p.rlBaseline.total,
    );
    const rows = testResultsOf(env, next, runs, LATER);
    const first = rows.find((r) => r.run.name === "support-agent@a41f");
    expect(first.verdict).not.toBe("first");
    expect(first.prev).toMatchObject({
      name: "Starting point",
      baseline: true,
    });
    expect(first.delta).toBe(
      Math.round((first.result.rate - baselineOf(next).rate) * 100),
    );
    /* without it, the first score is just the first */
    expect(
      testResultsOf(env, state, runs, LATER).find(
        (r) => r.run.name === "support-agent@a41f",
      ).verdict,
    ).toBe("first");
    /* a baseline from before the lock does not count */
    expect(
      baselineOf({
        ...state,
        rlBaseline: { ...p.rlBaseline, at: "2026-11-01T00:00:00.000Z" },
      }),
    ).toBeNull();
  });

  it("checks that grades vary: deterministic, three tasks of the train split", () => {
    const check = varyCheckOf(env, state);
    expect(check).toEqual(varyCheckOf(env, state));
    expect(check.tasks).toHaveLength(3);
    check.tasks.forEach((t) => {
      expect(locked.splits.train).toContain(t.id);
      expect(t.passes).toHaveLength(3);
    });
    expect(check.varies + check.constant).toBe(3);
    const text = varyTextOf(check);
    expect(text.line).toBe(`Varies on ${check.varies} of 3 tasks`);
    expect(text.ok).toBe(check.constant === 0);
    /* every environment gives a stable answer; some warn */
    const warned = Array.from({ length: 40 }, (_, i) =>
      varyTextOf(varyCheckOf({ id: `env-x-${i}` }, state)),
    );
    expect(warned.some((w) => w.warning)).toBe(true);
    expect(warned.some((w) => w.ok)).toBe(true);
    warned
      .filter((w) => w.warning)
      .forEach((w) =>
        expect(w.warning).toMatch(
          /always (fails?|pass(es)?).* — nothing to learn from (it|them)$/,
        ),
      );
    expect(varyDoneOf(state)).toBe(false);
    expect(
      varyDoneOf({ ...state, ...varyPatch(Date.parse(LOCK_AT) + 1000) }),
    ).toBe(true);
    expect(
      varyDoneOf({ ...state, ...varyPatch(Date.parse(LOCK_AT) - 1000) }),
    ).toBe(false);
  });

  it("names a task that always fails with the exact warning", () => {
    const hit = Array.from({ length: 200 }, (_, i) => ({ id: `env-y-${i}` }))
      .map((e) => varyCheckOf(e, state))
      .find(
        (c) =>
          c.tasks.filter((t) => t.state === "always-fails").length === 1 &&
          c.tasks.every((t) => t.state !== "always-passes"),
      );
    expect(varyTextOf(hit).warning).toBe(
      "1 task always fails — nothing to learn from it",
    );
  });
});

describe("after training", () => {
  const runs = runsOf(env, state, LATER);
  const newest = runs.find((r) => r.name === "support-agent@b72c");
  const prev = runs.find((r) => r.name === "support-agent@a41f");

  it("warns when practice rose but the test score did not", () => {
    expect(newest.passRate).toBeGreaterThan(prev.passRate);
    const rowOf = (test, st) =>
      testResultsOf(env, st, runs, LATER).find((r) => r.run.id === newest.id);
    const withTest = (passed) => ({
      ...state,
      rlTestRuns: [
        {
          runId: newest.id,
          at: "2026-12-01T11:00:00.000Z",
          endsAt: "2026-12-01T11:00:25.000Z",
          passed,
          total: locked.splits.test.length,
        },
      ],
    });
    const before = testResultsOf(env, state, runs, LATER).find(
      (r) => r.run.id === prev.id,
    );
    const total = before.result.total;
    /* test went down */
    const down = rowOf(null, withTest(Math.max(0, before.result.passed - 1)));
    expect(down.delta).toBeLessThanOrEqual(0);
    expect(down.shortcut).toBe(true);
    /* the same score counts too: delta <= 0 */
    expect(rowOf(null, withTest(before.result.passed)).shortcut).toBe(true);
    /* test went up: no warning */
    const up = rowOf(null, withTest(Math.min(total, before.result.passed + 2)));
    expect(up.delta).toBeGreaterThan(0);
    expect(up.shortcut).toBe(false);
    /* nothing scored, nothing to say */
    expect(rowOf(null, state).shortcut).toBe(false);
    /* the first run of a way has no earlier run to rise over */
    expect(
      testResultsOf(env, state, runs, LATER).find((r) => r.run.id === prev.id)
        .shortcut,
    ).toBe(false);
  });

  it("gives each pass rule a pass rate that adds up", () => {
    runs.forEach((run) => {
      const rules = passRulesOf(env, state, run, previousRunOf(runs, run));
      expect(rules.length).toBeGreaterThan(0);
      const scored = run.attempts.filter((a) => a.reward != null);
      /* a rule is checked on every scored attempt of a scenario that has it */
      rules.forEach((r) => {
        expect(r.checked).toBeGreaterThan(0);
        expect(r.checked).toBeLessThanOrEqual(scored.length);
        expect(r.passed).toBeLessThanOrEqual(r.checked);
        expect(r.rate).toBeCloseTo(r.passed / r.checked, 10);
      });
      /* every failed attempt fails exactly one rule */
      const failedAttempts = run.attempts.filter((a) => a.reward === 0);
      const failedByRules = rules.reduce(
        (n, r) => n + (r.checked - r.passed),
        0,
      );
      expect(failedByRules).toBe(failedAttempts.length);
      failedAttempts.forEach((a) => {
        expect(a.ruleId).toBeTruthy();
        expect(rules.map((r) => r.id)).toContain(a.ruleId);
      });
      /* lowest pass rate first */
      const rates = rules.map((r) => r.rate);
      expect([...rates].sort((a, b) => a - b)).toEqual(rates);
    });
    const withPrev = passRulesOf(env, state, newest, prev);
    withPrev.forEach((r) => {
      if (r.prevRate != null)
        expect(r.delta).toBe(Math.round((r.rate - r.prevRate) * 100));
    });
  });

  it("replays a failed attempt's 'Not met' with the failed rule's text", () => {
    runs.forEach((run) => {
      const rules = passRulesOf(env, state, run);
      run.attempts
        .filter((a) => a.reward === 0)
        .slice(0, 25)
        .forEach((a) => {
          const rp = replayOf(env, run, a);
          expect(rp.failedCheck).toBe(
            rules.find((r) => r.id === a.ruleId).text,
          );
          expect(rp.steps.at(-1).failedCheck).toBe(rp.failedCheck);
        });
    });
  });
});

describe("run and round in the code", () => {
  it("tags attempts with run and round headers", () => {
    const code = rlOrsExampleOf(env);
    expect(code).toContain("X-Training-Run");
    expect(code).toContain("X-Training-Step");
  });
});

describe("too close to call", () => {
  it("is a change smaller than one test scenario, never less than 5 points", () => {
    expect(closeCallPts(4)).toBe(25);
    expect(closeCallPts(50)).toBe(5);
    expect(tooCloseToCall(13, 4)).toBe(true);
    expect(tooCloseToCall(-13, 4)).toBe(true);
    expect(tooCloseToCall(25, 4)).toBe(false);
    expect(tooCloseToCall(4, 50)).toBe(true);
    expect(tooCloseToCall(5, 50)).toBe(false);
    /* One scenario of 9 = 11.1 pts; whole-number rates give 11. */
    expect(tooCloseToCall(11, 9)).toBe(false);
    expect(tooCloseToCall(-11, 9)).toBe(false);
    expect(tooCloseToCall(6, 9)).toBe(true);
    expect(tooCloseToCall(0, 4)).toBe(false);
    expect(tooCloseToCall(null, 4)).toBe(false);
  });

  it("is the verdict on a scored run whose change is under one test scenario", () => {
    const runs = runsOf(env, state, LATER);
    const newest = runs.find((r) => r.name === "support-agent@b72c");
    const rows = (st) =>
      testResultsOf(env, st, runsOf(env, st, LATER)).find(
        (r) => r.run.id === newest.id,
      );
    const next = { ...state, ...testRunPatch(env, state, newest, NOW + 1000) };
    const row = rows(next);
    const total = row.result.total;
    expect(row.verdict).toBe(
      row.delta === 0
        ? "same"
        : tooCloseToCall(row.delta, total)
          ? "close"
          : row.delta > 0
            ? "better"
            : "worse",
    );
  });
});

describe("earlier locks keep their scores", () => {
  it("shows a lock's runs after unlock, the live run stopped", async () => {
    const { earlierLockRunsOf } = await import("../rlEarlierLocks");
    const unlocked = { ...state, ...unlockPatch(state, NOW) };
    expect(runsOf(env, unlocked)).toEqual([]);
    const [lock] = earlierLockRunsOf(env, unlocked);
    expect(lock.version).toBe("v1");
    expect(lock.runs.length).toBe(runsOf(env, state).length);
    const live = lock.runs.find((r) => r.id === "ckpt-12");
    expect(live.status).toBe("Cancelled");
    expect(lock.runs.filter((r) => r.status === "Running")).toEqual([]);
  });
});

describe("one task causes most Not scored", () => {
  it("flags the run whose grader kept failing on one task, and only that run", () => {
    const runs = runsOf(env, state, LATER);
    const flagged = runs.filter((r) => notScoredHotspotOf(r));
    expect(flagged.map((r) => r.id)).toEqual(["ckpt-10"]);
    const h = notScoredHotspotOf(flagged[0]);
    expect(h.title).toBe("Scenario 2");
    expect(h.notScored / h.of).toBeGreaterThanOrEqual(0.25);
  });
  it("says nothing when Not scored is rare", () => {
    expect(notScoredHotspotOf({ perScenario: [], notScored: 0 })).toBe(null);
  });
});

describe("a try plays before it grades", () => {
  const who = { kind: "stock", model: "gpt-4.1-mini" };
  const id = locked.splits.train[0];
  it("runs for a few seconds, then shows its grade", () => {
    const t = tryPatch(env, state, id, who, 1000).rlTries[0];
    expect(tryRunningOf(t, 1000 + TRY_MS - 1)).toBe(true);
    expect(tryRunningOf(t, 1000 + TRY_MS)).toBe(false);
    expect(
      triesSummaryOf({
        ...state,
        rlTries: [{ ...t, doneAt: new Date(Date.now() + 60000).toISOString() }],
      }),
    ).toBe("1 try · one running");
  });
  it("can pass one time and fail the next on the same task", () => {
    let st = state;
    for (let i = 0; i < 12; i += 1)
      st = { ...st, ...tryPatch(env, st, id, who, 1000 + i) };
    const results = new Set(st.rlTries.map((t) => t.reward));
    expect(results.size).toBe(2);
  });
  it("opens with a request, never the scenario title read aloud", () => {
    const t = tryPatch(env, state, id, who, 1000).rlTries[0];
    const run = { id: "try:x" };
    const steps = replayOf(env, run, {
      id: t.id,
      title: "Confirm the booking reference",
      reward: 0,
      failure: "Asked for details it already had",
    }).steps;
    expect(steps[0].who).toBe("customer");
    expect(steps[0].text).not.toMatch(/I need help with this:/);
    expect(steps.map((x) => x.text).join(" ")).not.toMatch(
      /account number and date of birth/,
    );
  });
});
