import { describe, it, expect } from "vitest";

import {
  addCasesMessage,
  heldBackNote,
  testSplitKeys,
  countsLine,
  excludedWithoutSubGoalNote,
  reviewSentence,
  budgetSteps,
  minuteSteps,
  isBelowScenariosMin,
  launchBlockNotice,
  launchError,
  scenariosSummaryLine,
  variationsNote,
  variationsPerCaseFor,
  blockerOf,
  costLimitOf,
  isTraced,
  seesModels,
  seenModelsOf,
  tracesUnreadable,
  marginSteps,
  mustPassSummaryLine,
} from "../launchFormView";
import { heldBackOf } from "../epochBlockers";

const LIMITS = {
  budget_credits_max: 50000,
  max_minutes_max: 1440,
  scenarios_min: 1,
  cases_min: 1,
  variations_per_case: 3,
  scenarios_max: 200,
};
const FLOOR = {
  ...LIMITS,
  scenarios_min: 3,
  cases_min: 12,
  variations_per_case_max: 6,
  verified_cases_min: 6,
};
const SURFACES = [
  { id: "prompt", label: "Instructions" },
  { id: "tools", label: "Tools" },
  { id: "settings", label: "Settings" },
];

describe("held back", () => {
  it("counts what is fixed, held back and must-pass, as the server holds back", () => {
    expect(countsLine(12, 9, LIMITS, { keys: ["a", "b", "c", "d"] })).toBe(
      "12 failing: 8 to fix, 4 held back to prove it · 9 must-pass",
    );
    // The server held back fewer than a third: its count, not a guess.
    expect(countsLine(12, 9, LIMITS, { keys: ["a", "b", "c"] })).toBe(
      "12 failing: 9 to fix, 3 held back to prove it · 9 must-pass",
    );
    expect(countsLine(3, 1, LIMITS, { keys: [] })).toBe(
      "3 failing to fix · 1 must-pass",
    );
    expect(countsLine(12, 1, LIMITS, { pending: "edited" })).toBe(
      "12 failing to fix · 1 must-pass",
    );
  });
});

// A run of lock 2026.11.1: two failing cases in its test split, one
// in train. The server held back the suggested targets' test-split cases.
const LOCKED = {
  held_back_from: "locked_version",
  locked_version_label: "2026.11.1",
  held_back_scenario_keys: ["a", "b"],
  suggested: { target_scenario_keys: ["a", "b", "c"] },
  limits: FLOOR,
  scenarios: [
    { key: "a", split: "test" },
    { key: "b", split: "test" },
    { key: "c", split: "train" },
    { key: "d", split: null },
  ],
};

describe("held back on a locked version", () => {
  it("holds back the picked cases of the test split, however few", () => {
    expect(testSplitKeys(LOCKED)).toEqual(["a", "b"]);
    expect(heldBackOf(LOCKED, ["a", "b", "c"])).toEqual({ keys: ["a", "b"] });
    expect(countsLine(2, 0, LIMITS, heldBackOf(LOCKED, ["a", "c"]))).toBe(
      "2 failing: 1 to fix, 1 held back to prove it · 0 must-pass",
    );
  });

  it("holds back only test-split cases, whatever the pick", () => {
    // An edited pick, below cases_min: the test split still says which.
    expect(heldBackOf(LOCKED, ["a", "c"])).toEqual({ keys: ["a"] });
    expect(heldBackOf(LOCKED, ["c"])).toEqual({ keys: [] });
    // A server answer outside the test split is never shown as held back.
    expect(
      heldBackOf({ ...LOCKED, held_back_scenario_keys: ["a", "c"] }, [
        "a",
        "b",
        "c",
      ]),
    ).toEqual({ keys: ["a", "b"] });
  });

  it("samples off a locked version", () => {
    const sampled = {
      held_back_from: "sample",
      locked_version_label: null,
      held_back_scenario_keys: ["c"],
      suggested: { target_scenario_keys: ["a", "b", "c"] },
      limits: LIMITS,
      scenarios: LOCKED.scenarios,
    };
    expect(heldBackOf(sampled, ["a", "b", "c"])).toEqual({ keys: ["c"] });
    expect(heldBackNote(sampled)).toBeNull();
  });

  it("names the lock whose test split is held back", () => {
    expect(heldBackNote(LOCKED)).toMatch(/lock 2026\.11\.1/);
  });

  it("refuses a pick that is all test split, as the launch does", () => {
    const check = (targets) =>
      launchError({
        targets,
        protectedKeys: [],
        surfaces: ["prompt"],
        limits: LIMITS,
        testKeys: testSplitKeys(LOCKED),
      });
    expect(check(["a", "b"])).toMatch(/in the test split/);
    expect(check(["a"])).toMatch(/in the test split/);
    expect(check(["a", "c"])).toBeNull();
  });
});

describe("variations", () => {
  it("writes variations first below the floor, instead of refusing", () => {
    expect(variationsPerCaseFor(0, FLOOR)).toBe(0);
    expect(variationsPerCaseFor(3, FLOOR)).toBe(6);
    expect(variationsPerCaseFor(4, FLOOR)).toBe(5);
    expect(variationsPerCaseFor(5, FLOOR)).toBe(4);
    expect(variationsPerCaseFor(6, FLOOR)).toBe(3);
    expect(variationsPerCaseFor(11, FLOOR)).toBe(3);
    expect(variationsPerCaseFor(12, FLOOR)).toBe(0);
    expect(countsLine(3, 1, FLOOR)).toBe(
      "3 failing, and up to 18 variations of them · 1 must-pass",
    );
    expect(countsLine(4, 1, FLOOR)).toBe(
      "4 failing, and up to 20 variations of them · 1 must-pass",
    );
    expect(countsLine(5, 1, FLOOR)).toBe(
      "5 failing, and up to 20 variations of them · 1 must-pass",
    );
    expect(countsLine(6, 1, FLOOR)).toBe(
      "6 failing, and up to 18 variations of them · 1 must-pass",
    );
    expect(variationsNote(7, FLOOR)).toBe(
      "An epoch requires at least 12 total failing scenarios (originals plus variations that fail) to search for a fix. It writes up to 21 variations (3 each) first, spending builder credits and time. At least 5 of 21 variations must also fail or the epoch stops without proposing candidates.",
    );
    expect(variationsNote(2, FLOOR)).toBeNull();
    expect(variationsNote(12, FLOOR)).toBeNull();
    expect(
      launchError({
        targets: ["a", "b", "c", "d", "e"],
        protectedKeys: [],
        surfaces: ["prompt"],
        limits: FLOOR,
      }),
    ).toBeNull();
  });

  it("shows exact variation fail math across 3 to 11 cases and separates the 6-case verification floor", () => {
    expect(variationsNote(3, FLOOR, "archive")).toBe(
      "An epoch requires at least 12 total failing scenarios (originals plus variations that fail) to search for a fix. It writes up to 18 variations (6 each) first, spending builder credits and time. At least 9 of 18 variations must also fail or the epoch stops without proposing candidates. With fewer than 6 starting failing cases it ends with Limited validation at best, even if it reaches 12.",
    );
    expect(variationsNote(4, FLOOR, "archive")).toBe(
      "An epoch requires at least 12 total failing scenarios (originals plus variations that fail) to search for a fix. It writes up to 20 variations (5 each) first, spending builder credits and time. At least 8 of 20 variations must also fail or the epoch stops without proposing candidates. With fewer than 6 starting failing cases it ends with Limited validation at best, even if it reaches 12.",
    );
    expect(variationsNote(5, FLOOR, "archive")).toBe(
      "An epoch requires at least 12 total failing scenarios (originals plus variations that fail) to search for a fix. It writes up to 20 variations (4 each) first, spending builder credits and time. At least 7 of 20 variations must also fail or the epoch stops without proposing candidates. With fewer than 6 starting failing cases it ends with Limited validation at best, even if it reaches 12.",
    );
    expect(variationsNote(6, FLOOR, "github")).toBe(
      "An epoch requires at least 12 total failing scenarios (originals plus variations that fail) to search for a fix. It writes up to 18 variations (3 each) first, spending builder credits and time. At least 6 of 18 variations must also fail or the epoch stops without proposing candidates.",
    );
    expect(variationsNote(11, FLOOR, "github")).toBe(
      "An epoch requires at least 12 total failing scenarios (originals plus variations that fail) to search for a fix. It writes up to 33 variations (3 each) first, spending builder credits and time. At least 1 of 33 variations must also fail or the epoch stops without proposing candidates.",
    );
    // Older backend without variations_per_case_max falls back to fixed variations_per_case.
    const { variations_per_case_max: _ignored, ...legacyFloor } = FLOOR;
    expect(variationsPerCaseFor(5, legacyFloor)).toBe(3);
    expect(countsLine(5, 1, legacyFloor)).toBe(
      "5 failing, and up to 15 variations of them · 1 must-pass",
    );
    // Nothing held back ends weaker still: Proven on the targets only.
    const tail =
      "With fewer than 6 starting failing cases it ends with Limited validation at best";
    expect(variationsNote(5, FLOOR, "archive")).toMatch(
      new RegExp(`${tail}, even if it reaches 12\\.$`),
    );
    expect(variationsNote(5, FLOOR, "github")).toMatch(
      new RegExp(
        `${tail} and opens a draft pull request, even if it reaches 12\\.$`,
      ),
    );
    expect(variationsNote(6, FLOOR, "github")).not.toMatch(
      /Limited validation/,
    );
  });

  it("blocks Start for the variations only when the pick needs them", () => {
    const options = {
      blocked: null,
      variations_blocked: {
        code: "fix_draft_open",
        message: "Save first",
      },
      limits: FLOOR,
    };
    expect(blockerOf(options, 5)).toEqual(options.variations_blocked);
    expect(blockerOf(options, 12)).toBeNull();
    const busy = { code: "environment_updating", message: "Busy" };
    expect(blockerOf({ ...options, blocked: busy }, 5)).toBe(busy);
  });
});

describe("held back on the form", () => {
  const options = (keys, suggested, casesMin = 12) => ({
    held_back_scenario_keys: keys,
    suggested: { target_scenario_keys: suggested },
    limits: { cases_min: casesMin },
  });
  const twelve = Array.from({ length: 12 }, (_, i) => `c${i}`);

  it("shows the server's cases for the suggested targets", () => {
    expect(heldBackOf(options(["c1"], twelve), twelve)).toEqual({
      keys: ["c1"],
    });
  });

  it("says the launch picks them from targets the person changed", () => {
    const thirteen = [...twelve, "c12"];
    expect(heldBackOf(options(["c1"], thirteen), twelve)).toEqual({
      pending: "edited",
    });
  });

  it("says they come with the variations below the floor, however the targets were set", () => {
    expect(
      heldBackOf(options(null, twelve.slice(0, 5)), twelve.slice(0, 5)),
    ).toEqual({
      pending: "variations",
    });
    // Unticked down below the floor: variations first, not a promise of held-back cases.
    expect(heldBackOf(options(["c1"], twelve), twelve.slice(0, 10))).toEqual({
      pending: "variations",
    });
  });
});

describe("review sentence", () => {
  it("reads the request back in one sentence", () => {
    expect(
      reviewSentence({
        targets: 1,
        protectedCount: 9,
        surfaces: ["prompt"],
        all: SURFACES,
        budget: 1500,
        minutes: 150,
      }),
    ).toBe(
      "Fix 1 failing case without breaking 9 must-pass cases, changing instructions only, up to 1,500 credits or 2 h 30 min.",
    );
    expect(
      reviewSentence({
        targets: 8,
        protectedCount: 1,
        surfaces: ["prompt", "tools", "settings"],
        all: SURFACES,
        budget: 25000,
        minutes: 60,
      }),
    ).toBe(
      "Fix 8 failing cases without breaking 1 must-pass case, changing instructions, tools and settings only, up to 25,000 credits or 1 h.",
    );
    expect(
      reviewSentence({
        targets: 2,
        protectedCount: 1,
        surfaces: [],
        all: SURFACES,
        budget: 1500,
        minutes: 60,
      }),
    ).toBe(
      "Fix 2 failing cases without breaking 1 must-pass case, with no editable surfaces enabled, up to 1,500 credits or 1 h.",
    );
  });
});

describe("budget and time choices", () => {
  it("stay within the limits and include the default", () => {
    expect(budgetSteps(1500, { ...LIMITS, budget_credits_max: 5000 })).toEqual([
      500, 1000, 1500, 2500, 5000,
    ]);
    expect(budgetSteps(1800, LIMITS)).toContain(1800);
    expect(Math.max(...budgetSteps(1500, LIMITS))).toBe(50000);
    expect(minuteSteps(150, { ...LIMITS, max_minutes_max: 120 })).toEqual([
      15, 30, 60, 120,
    ]);
    expect(Math.max(...minuteSteps(150, LIMITS))).toBe(1440);
  });
});

describe("launch checks", () => {
  const ok = {
    targets: ["a"],
    protectedKeys: ["b"],
    surfaces: ["prompt"],
    limits: LIMITS,
  };
  it.each([
    [ok, null],
    [{ ...ok, targets: [] }, "Pick at least one failing case to fix."],
    [
      { ...ok, limits: FLOOR },
      "Needs at least 3 failing cases to start an epoch.",
    ],
    [
      {
        ...ok,
        limits: { ...FLOOR, variations_per_case_max: undefined },
      },
      "Needs at least 3 failing cases: with 3 variations of each, they can reach the 12 an epoch needs.",
    ],
    [
      { ...ok, targets: Array.from({ length: 201 }, (_, i) => `t${i}`) },
      "Pick at most 200 cases to fix.",
    ],
    [
      { ...ok, protectedKeys: ["a"] },
      "A case can't be both a target and must-pass.",
    ],
    [{ ...ok, surfaces: [] }, "Pick at least one part it may change."],
    [{ ...ok, seenModels: ["m1"], models: ["m1"] }, null],
    [{ ...ok, seenModels: ["m1"], models: [] }, "Allow at least one model."],
    [
      { ...ok, seenModels: ["m1", "vertex_ai/m2"], models: ["m1"] },
      "Allow every model this run called: vertex_ai/m2.",
    ],
    [{ ...ok, seenModels: ["m1", "vertex_ai/m2"], models: ["m1", "M2"] }, null],
    // A fix that sees no model needs none allowed.
    [{ ...ok, seenModels: [], models: [] }, null],
    [{ ...ok, costLimit: "0.05" }, null],
    [
      { ...ok, costLimit: "0" },
      "The cost limit must be a number of dollars above 0.",
    ],
    [
      { ...ok, costLimit: "five" },
      "The cost limit must be a number of dollars above 0.",
    ],
  ])("passes a valid pick and refuses the rest %#", (input, message) => {
    expect(launchError(input)).toBe(message);
  });

  it("asks the builder for more cases only when the run has too few to fix", () => {
    const scenario = (key, failing = []) => ({
      key,
      failing_sub_goals: failing,
    });
    const run = (...scenarios) => ({ scenarios, limits: FLOOR });
    expect(
      addCasesMessage(
        run(
          scenario("refund", ["escalated", "policy_cited"]),
          scenario("eta", ["eta_quoted"]),
          scenario("ok"),
        ),
      ),
    ).toBe(
      "Add 3 more cases like each of these, which fail in this run, checking the same sub-goals: refund (escalated, policy_cited); eta (eta_quoted). Improving the agent needs at least 3 failing cases.",
    );
    // Enough to pick from, or nothing to model new cases on.
    const failing = ["escalated"];
    expect(
      addCasesMessage(
        run(
          scenario("a", failing),
          scenario("b", failing),
          scenario("c", failing),
        ),
      ),
    ).toBeNull();
    expect(addCasesMessage(run(scenario("ok")))).toBeNull();
  });
});

describe("constraints", () => {
  it("reads an empty cost limit as none", () => {
    expect(costLimitOf("")).toBeNull();
    expect(costLimitOf("  ")).toBeNull();
    expect(costLimitOf(" 0.02 ")).toBe(0.02);
    expect(costLimitOf("-1")).toBeNaN();
  });

  it("offers the margins with the default among them", () => {
    expect(marginSteps(25)).toEqual([0, 10, 25, 50, 100]);
    expect(marginSteps(40)).toEqual([0, 10, 25, 40, 50, 100]);
    // No increase is a choice of its own, offered once even when it is the value.
    expect(marginSteps(0)).toEqual([0, 10, 25, 50, 100]);
  });

  it("tells an unreadable run's traces from an untraced agent", () => {
    expect(
      tracesUnreadable({ blocked: { code: "fix_traces_unreadable" } }),
    ).toBe(true);
    expect(tracesUnreadable({ blocked: { code: "fix_run_active" } })).toBe(
      false,
    );
    expect(tracesUnreadable({ blocked: null })).toBe(false);
  });

  it("calls an agent traced when its spans named a model or measured its cost", () => {
    const options = (allowed_models, agent_cost_metered) => ({
      defaults: { allowed_models, agent_cost_metered },
    });
    expect(isTraced(options([], false))).toBe(false);
    expect(isTraced(options([], true))).toBe(true);
    expect(isTraced(options(["m1"], false))).toBe(true);
    expect(seesModels(options([], true))).toBe(false);
    expect(seesModels(options(["m1"], false))).toBe(true);
  });

  it("reads options that don't list the models as a run that saw none, without throwing", () => {
    expect(seesModels({ defaults: {} })).toBe(false);
    expect(seesModels({})).toBe(false);
    expect(seenModelsOf({ defaults: {} })).toEqual([]);
    expect(seenModelsOf({ defaults: { allowed_models: ["m1"] } })).toEqual([
      "m1",
    ]);
  });

  it("says only the minimum when the options leave out how variations fill the gap", () => {
    const older = { scenarios_min: 12, scenarios_max: 200 };
    const input = {
      targets: ["a"],
      protectedKeys: [],
      surfaces: ["prompt"],
      limits: older,
    };
    expect(launchError(input)).toBe("Needs at least 12 failing cases.");
    expect(variationsNote(1, older)).toBeNull();
    expect(countsLine(1, 9, older)).toBe("1 failing to fix · 9 must-pass");
  });

  it("formats mustPassSummaryLine with total and re-run counts (X4)", () => {
    expect(mustPassSummaryLine({ total: 9, rerun_with_candidate: 5 }, 5)).toBe(
      "Must-pass 9 · 5 re-run with each candidate",
    );
    expect(mustPassSummaryLine({ total: 4, rerun_with_candidate: 4 }, 6)).toBe(
      "Must-pass 6 · 6 re-run with each candidate",
    );
    expect(mustPassSummaryLine(null, 3)).toBeNull();
    expect(
      mustPassSummaryLine({ total: 0, rerun_with_candidate: 0 }, 0),
    ).toBeNull();
  });

  it("formats excludedWithoutSubGoalNote for 0, 1, and multiple scenarios", () => {
    expect(excludedWithoutSubGoalNote(0)).toBeNull();
    expect(excludedWithoutSubGoalNote(-1)).toBeNull();
    expect(excludedWithoutSubGoalNote(null)).toBeNull();
    expect(excludedWithoutSubGoalNote(undefined)).toBeNull();
    expect(excludedWithoutSubGoalNote(1)).toBe(
      "1 failed scenario has no failing sub-goal and can't be targeted by Epoch.",
    );
    expect(excludedWithoutSubGoalNote(3)).toBe(
      "3 failed scenarios have no failing sub-goal and can't be targeted by Epoch.",
    );
  });

  it("detects when picked failing cases are below scenarios_min", () => {
    expect(isBelowScenariosMin(0, FLOOR)).toBe(false);
    expect(isBelowScenariosMin(1, FLOOR)).toBe(true);
    expect(isBelowScenariosMin(2, FLOOR)).toBe(true);
    expect(isBelowScenariosMin(3, FLOOR)).toBe(false);
    expect(isBelowScenariosMin(1, { cases_min: 12 })).toBe(false);
  });

  it("formats scenariosSummaryLine without variation promises below scenarios_min", () => {
    expect(scenariosSummaryLine(1, 3, FLOOR)).toBe("1 failing · 3 must-pass");
    expect(scenariosSummaryLine(5, 1, FLOOR)).toBe(
      "5 failing, and up to 20 variations of them · 1 must-pass",
    );
  });

  it("builds a prominent top-of-panel block notice for every launch block", () => {
    const fixable = (...keys) => keys.map((key) => ({ key }));

    expect(
      launchBlockNotice({
        blockedReason: null,
        error: null,
        targets: ["a", "b", "c"],
        fixableScenarios: fixable("a", "b", "c"),
        limits: FLOOR,
      }),
    ).toBeNull();

    expect(
      launchBlockNotice({
        blockedReason: "A fix is already running in this environment.",
        error: "Needs at least 3 failing cases.",
        targets: ["a"],
        fixableScenarios: fixable("a"),
        limits: FLOOR,
      }),
    ).toEqual({
      title: "Can't run Epoch yet",
      message: "A fix is already running in this environment.",
      hint: null,
    });

    expect(
      launchBlockNotice({
        blockedReason: null,
        error:
          "Needs at least 3 failing cases: with 3 variations of each, they can reach the 12 an epoch needs.",
        targets: ["a"],
        fixableScenarios: fixable("a"),
        limits: FLOOR,
      }),
    ).toEqual({
      title: "Can't run Epoch yet",
      message:
        "Needs at least 3 failing cases: with 3 variations of each, they can reach the 12 an epoch needs.",
      hint: "This run has only 1 failing case. Add more scenarios or pick a run with at least 3 failing cases.",
    });

    expect(
      launchBlockNotice({
        blockedReason: null,
        error:
          "Needs at least 3 failing cases: with 3 variations of each, they can reach the 12 an epoch needs.",
        targets: ["a", "b"],
        fixableScenarios: fixable("a", "b", "c", "d", "e"),
        limits: FLOOR,
      }),
    ).toEqual({
      title: "Can't run Epoch yet",
      message:
        "Needs at least 3 failing cases: with 3 variations of each, they can reach the 12 an epoch needs.",
      hint: "Select at least 3 failing cases below to run Epoch.",
    });

    expect(
      launchBlockNotice({
        blockedReason: null,
        error:
          "The only failing case is in the test split. Pick failing cases from the train split.",
        targets: ["a"],
        fixableScenarios: fixable("a"),
        limits: FLOOR,
        testKeys: ["a"],
      }),
    ).toEqual({
      title: "Can't run Epoch yet",
      message:
        "The only failing case is in the test split. Pick failing cases from the train split.",
      hint: null,
    });

    expect(
      launchBlockNotice({
        blockedReason: null,
        error: "Pick at least one failing case to fix.",
        targets: [],
        fixableScenarios: [],
        limits: FLOOR,
      }),
    ).toEqual({
      title: "Can't run Epoch yet",
      message: "Pick at least one failing case to fix.",
      hint: "No scenario failed in this run. Pick a run with failing cases.",
    });

    // When 4 fixable cases exist (2 train + 2 test), ScenarioPicker offers all 4 and selecting a 3rd unlocks launch.
    expect(
      launchBlockNotice({
        blockedReason: null,
        error:
          "Needs at least 3 failing cases: with 3 variations of each, they can reach the 12 an epoch needs.",
        targets: ["a", "b"],
        fixableScenarios: fixable("a", "b", "c", "d"),
        limits: FLOOR,
        testKeys: ["c", "d"],
      }),
    ).toEqual({
      title: "Can't run Epoch yet",
      message:
        "Needs at least 3 failing cases: with 3 variations of each, they can reach the 12 an epoch needs.",
      hint: "Select at least 3 failing cases below to run Epoch.",
    });

    // When failed scenarios exist without a failing sub-goal, do not claim the run has only 1 failing case.
    expect(
      launchBlockNotice({
        blockedReason: null,
        error:
          "Needs at least 3 failing cases: with 3 variations of each, they can reach the 12 an epoch needs.",
        targets: ["a"],
        fixableScenarios: fixable("a"),
        limits: FLOOR,
        excludedWithoutSubGoalCount: 2,
      }),
    ).toEqual({
      title: "Can't run Epoch yet",
      message:
        "Needs at least 3 failing cases: with 3 variations of each, they can reach the 12 an epoch needs.",
      hint: "Add more scenarios with failing checks or pick a run with at least 3 failing cases.",
    });

    // When failed scenarios exist but lack a failing sub-goal, do not falsely claim none failed.
    expect(
      launchBlockNotice({
        blockedReason: null,
        error: "Pick at least one failing case to fix.",
        targets: [],
        fixableScenarios: [],
        limits: FLOOR,
        excludedWithoutSubGoalCount: 2,
      }),
    ).toEqual({
      title: "Can't run Epoch yet",
      message: "Pick at least one failing case to fix.",
      hint: null,
    });
  });
});
