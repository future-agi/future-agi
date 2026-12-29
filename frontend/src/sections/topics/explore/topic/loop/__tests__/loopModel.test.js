import { describe, expect, it } from "vitest";
import {
  FAILING_CAP,
  PASSING_CAP,
  askedStep,
  caseCounts,
  caseResult,
  datasetColumns,
  datasetError,
  datasetKept,
  datasetName,
  daysWords,
  defaultPassesWhen,
  defaultTestFocus,
  emailsOf,
  environmentSituation,
  errorStart,
  evalName,
  evalQuestion,
  expectedCases,
  fixLine,
  fixPlanTip,
  fixThrough,
  fixTip,
  goalLine,
  goalTip,
  isBuilding,
  isEmail,
  lineProblem,
  makerWords,
  mutedAlert,
  nextTests,
  ourAlert,
  passesWhenOf,
  perDay,
  pickCases,
  planTip,
  projectPerDay,
  seededPassesWhen,
  shortCount,
  simulateTip,
  stepNumbers,
  stepOrder,
  takesCases,
  tellsWhen,
  testsLine,
  testsState,
  testsTodo,
  tooFewWords,
  watchCondition,
  watchKind,
  watches,
} from "../loopModel";

const SESSIONS = { one: "session", many: "sessions" };
const week = { start: "2026-12-07T00:00:00Z", end: "2026-12-14T00:00:00Z" };

describe("Close the loop's steps", () => {
  it("are three, with Cheaper model first on a route", () => {
    expect(stepOrder({ route: null })).toEqual(["eval", "tests", "watch"]);
    expect(stepOrder({ route: { model: "m" } })).toEqual([
      "route",
      "tests",
      "watch",
    ]);
  });

  it("numbers only the steps it counts, so N/M matches the tiles", () => {
    // Cheaper model is a hand-off to Gateway: no number.
    expect(stepNumbers(["tests", "watch"])).toEqual({ tests: 1, watch: 2 });
  });

  it("open by the addresses other pages use, old ones included", () => {
    expect(askedStep("eval")).toEqual({ step: "eval" });
    expect(askedStep("watch")).toEqual({ step: "watch" });
    expect(askedStep("dataset")).toEqual({ step: "tests", choice: "dataset" });
    // Simulate fix is what one does with an environment.
    expect(askedStep("simulate")).toEqual({
      step: "tests",
      choice: "simulate",
    });
    expect(askedStep("fix")).toBeNull();
    expect(askedStep("constructor")).toBeNull();
    expect(askedStep(null)).toBeNull();
  });

  it("words the Fix plan tooltip from the steps shown", () => {
    expect(fixPlanTip({ route: null, steps: 3 })).toBe("The 3-step plan below");
    expect(fixPlanTip({ route: { model: "m" }, steps: 3 })).toBe(
      "The plan below: route it to a cheaper model",
    );
    expect(fixPlanTip({ route: null, steps: 0 })).toBe("The plan below");
  });

  it("says Simulate's result as a test run on the failing cases", () => {
    const run = { with_fix: 0.84, was: 0.31, cases: 33, tried: 50, held: 50 };
    expect(fixLine(run)).toBe("fix 84%");
    expect(fixLine(null)).toBeNull();
    expect(fixTip(run)).toBe(
      "Test run in Simulate, not live: 84% of the 33 cases tried pass with the fix, against 31% without it. They are made from this topic's failing sessions. Click to open it.",
    );
    // Picked by hand, most of them this topic's.
    expect(fixTip({ ...run, held: 41 })).toContain(
      "41 of the 50 sessions they are made from are this topic's.",
    );
    expect(fixThrough(run, SESSIONS)).toBe("");
  });

  it("takes a run on another topic's cases for none of its own", () => {
    const run = { with_fix: 0.84, was: 0.31, cases: 20, tried: 20, held: 18 };
    const through = { ...run, through: "Prompt generation" };
    expect(fixLine(through)).toBeNull();
    expect(fixThrough(through, SESSIONS)).toBe(
      "20 sessions of “Prompt generation”, 18 of them in this topic too",
    );
    expect(fixThrough({ ...through, held: 20 }, SESSIONS)).toBe(
      "20 sessions of “Prompt generation”, all of them in this topic too",
    );
  });

  it("names the step that watches a route's guard", () => {
    const tip = planTip({
      name: "Track an order",
      line: null,
      route: { model: "mini", saving: 0.6, guard: 0.84 },
      silent: false,
      steps: 3,
      watchStep: 2,
    });
    expect(tip).toContain(
      "Resolution must stay above 84% (step 2 watches it).",
    );
  });
});

describe("which sessions went wrong", () => {
  const topic = {
    sessions: 100,
    outcomes: { resolved: 50, unresolved: 20, escalated: 5, partial: 5 },
  };

  it("is how they ended, and apart where nobody can tell", () => {
    expect(caseResult("want", "partial")).toBe("wrong");
    expect(caseResult("want", "resolved")).toBe("right");
    expect(caseResult("want", "unclear")).toBe("unclear");
    expect(caseCounts(topic, "want")).toEqual({
      wrong: 30,
      right: 50,
      unclear: 20,
      total: 100,
    });
    expect(expectedCases(topic, "want")).toBe(80);
  });

  it("is every session of a topic of what goes wrong", () => {
    expect(caseResult("short", "resolved")).toBe("wrong");
    expect(caseCounts(topic, "short")).toEqual({
      wrong: 100,
      right: 0,
      unclear: 0,
      total: 100,
    });
  });
});

describe("Build tests, as a dataset", () => {
  it("has a row for how each turn went, and names a session only where there is one", () => {
    const names = (unit) => datasetColumns(unit).map((one) => one.col_name);
    expect(names("sessions")).toEqual([
      "input",
      "output",
      "what_went_wrong",
      "result",
      "outcome",
      "model",
      "cost",
      "latency_ms",
      "session_id",
      "trace_id",
    ]);
    expect(names("traces")).not.toContain("session_id");
  });

  it("is named for the window's last day, and for a filter that was on", () => {
    expect(datasetName("Refunds", week.end)).toBe(
      "Refunds · cases from Dec 14",
    );
    expect(datasetName("Refunds", week.end, true)).toBe(
      "Refunds · cases from Dec 14 · filtered",
    );
  });

  it("picks up to 200 that went wrong and 50 that went right, each once", () => {
    const failing = Array.from({ length: 260 }, (_, i) => `w${i}`);
    const passing = ["w0", ...Array.from({ length: 80 }, (_, i) => `r${i}`)];
    const picked = pickCases({ failing: [...failing, "w1"], passing });
    expect(picked.wrong).toHaveLength(FAILING_CAP);
    expect(picked.right).toHaveLength(PASSING_CAP);
    expect(picked.right).not.toContain("w0");
    // Tests go on past the cases a dataset takes.
    expect(picked.failing).toEqual(failing);
    expect(new Set(picked.ids).size).toBe(picked.ids.length);
  });

  describe("Undo", () => {
    const seen = { id: "d1", rows: 250, expected_rows: 250, filling: false };
    const own = datasetColumns("sessions").map((one) => one.col_name);
    const kept = (over = {}) =>
      datasetKept({ seen, now: seen, columns: own, unit: "sessions", ...over });

    it("may delete one that is as it was built", () => {
      expect(kept()).toBeNull();
      // Its rows were still coming in when the page first read it.
      const early = { ...seen, rows: 80, filling: true };
      expect(kept({ seen: early })).toBeNull();
      // A column somebody removed is no work that would be lost.
      expect(kept({ columns: own.slice(1) })).toBeNull();
    });

    it.each([
      ["rows were added", { now: { ...seen, rows: 251 } }, /250 rows.*has 251/],
      ["rows were removed", { now: { ...seen, rows: 9 } }, /250 rows.*has 9/],
      [
        "rows were added while it was filled",
        {
          seen: { ...seen, rows: 80, filling: true },
          now: { ...seen, rows: 252 },
        },
        /250 rows.*has 252/,
      ],
      ["columns were added", { columns: [...own, "Tone"] }, /\(Tone\)/],
      ["its rows still come in", { now: { ...seen, filling: true } }, /coming/],
      ["it is another one", { now: { ...seen, id: "d2" } }, /another dataset/],
      ["it is gone", { now: null }, /no dataset any more/],
    ])("leaves it alone where %s", (_name, over, words) => {
      expect(kept(over)).toMatch(words);
      expect(kept(over)).toMatch(/^Not undone: /);
    });
  });

  it("says why it was refused in the server's words, never permissions", () => {
    const missing = {
      response: {
        data: {
          message:
            "Error creating the dataset observe Some selected sessions could not be found.",
        },
      },
    };
    expect(datasetError(missing)).toBe(
      "Some of these sessions are no longer stored, so the dataset could not be built. Nothing was created.",
    );
    expect(
      datasetError({ message: "The selection is too large to add at once" }),
    ).toBe(
      "The dataset could not be built: The selection is too large to add at once.",
    );
    expect(datasetError({})).toBe(
      "The dataset could not be built. Nothing was created; try again.",
    );
    expect(datasetError(missing, "runs")).toMatch(/^Some of these runs/);
  });
});

describe("Build tests, as an environment", () => {
  const env = (fields) => ({
    id: "e1",
    name: "Support env",
    status: "completed",
    versioned: true,
    sourceKind: "github",
    agent: { id: "a1", name: "Support agent" },
    ...fields,
  });
  const kind = (environments, rest = {}) =>
    environmentSituation({ environments, ...rest }).kind;

  it("goes to one that is ready", () => {
    expect(takesCases(env())).toBe(true);
    const found = environmentSituation({
      environments: [env({ id: "new", status: "building" }), env()],
    });
    expect(found.kind).toBe("ready");
    expect(found.environments.map((one) => one.id)).toEqual(["e1"]);
  });

  it("waits for one still being built, which has no version yet", () => {
    const building = env({ status: "building", versioned: false });
    expect(isBuilding(building)).toBe(true);
    expect(kind([building])).toBe("building");
    expect(kind([env({ status: "needs_input", versioned: false })])).toBe(
      "waiting",
    );
  });

  it("tells one whose build stopped from one that keeps no versions", () => {
    expect(kind([env({ status: "failed", versioned: false })])).toBe("stopped");
    expect(isBuilding(env({ status: "failed" }))).toBe(false);
    expect(kind([env({ versioned: false })])).toBe("closed");
  });

  it("never sends sessions to a world somebody else made", () => {
    // A ready world with this agent put in it takes no imports: build one.
    const borrowed = env({ sourceKind: "adaptation_run" });
    expect(takesCases(borrowed)).toBe(false);
    expect(environmentSituation({ environments: [borrowed] })).toEqual({
      kind: "build",
      agent: borrowed.agent,
    });
  });

  it("builds one for the project's agent, or asks which agent it is", () => {
    expect(kind([], { linkedAgent: { id: "a1", name: "Agent" } })).toBe(
      "build",
    );
    expect(kind([])).toBe("link");
  });

  it("says why where this installation runs none", () => {
    expect(
      environmentSituation({
        environments: [env()],
        runner: {
          hostedRunnerReady: false,
          hostedRunnerBlockers: [{ message: "Add a sandbox key." }],
        },
      }),
    ).toEqual({ kind: "unavailable", reason: "Add a sandbox key." });
  });

  it("takes the first 50 that went wrong, by an id Simulate knows", () => {
    const uuid = (n) =>
      `11111111-1111-4111-8111-${String(n).padStart(12, "0")}`;
    const wrong = [
      "not-an-id",
      ...Array.from({ length: 60 }, (_, n) => uuid(n)),
    ];
    const first = nextTests(wrong);
    expect(first).toMatchObject({ sent: 0, again: false });
    expect(first.ids).toHaveLength(50);
    expect(first.ids[0]).toBe(uuid(0));
    expect(nextTests(undefined).ids).toEqual([]);

    // Then the ones after those that were sent, however they came out.
    const held = first.ids.slice(0, 48).map((id) => id.toUpperCase());
    const more = nextTests(wrong, {
      held_ids: held,
      left_ids: first.ids.slice(48),
    });
    expect(more).toMatchObject({ sent: 50, again: false });
    expect(more.ids).toEqual(wrong.slice(51));

    // At the end only those left out there can go again.
    const all = wrong.slice(1);
    expect(
      nextTests(wrong, { held_ids: all.slice(2), left_ids: all.slice(0, 2) }),
    ).toMatchObject({
      ids: [uuid(0), uuid(1)],
      sent: 60,
      there: 0,
      again: true,
    });
    expect(nextTests(wrong, { held_ids: all, left_ids: [] }).ids).toEqual([]);

    // None that is there through another topic: it takes no session twice.
    expect(
      nextTests(
        all,
        { held_ids: [uuid(0)], left_ids: [uuid(1), uuid(2)] },
        {
          session_ids: all.slice(2, 49).map((id) => id.toUpperCase()),
          // Nor one whose test was archived there.
          archived_ids: all.slice(49, 59).map((id) => id.toUpperCase()),
        },
      ),
    ).toEqual({
      ids: [uuid(59)],
      sent: 2,
      there: 47,
      archived: 10,
      again: false,
    });
    expect(nextTests(all, null, { session_ids: all })).toEqual({
      ids: [],
      sent: 0,
      there: 60,
      archived: 0,
      again: false,
    });
    expect(simulateTip({ one: "run", many: "runs" })).toBe(
      "Adds up to 50 runs as tests in your environment, to run your agent against",
    );
  });

  it("asks for the topic and its fix, and never quotes a conversation", () => {
    const topic = { name: "Refunds", root_cause: { fix: "look it up first" } };
    expect(defaultTestFocus(topic, "want")).toBe(
      "Requests about “Refunds”, above all those it leaves unresolved. What should happen: look it up first.",
    );
    expect(defaultTestFocus({ name: "Made it up" }, "short")).toBe(
      "Where the agent falls short: “Made it up”.",
    );
  });
});

describe("the Build tests tile", () => {
  const tests = (fields) => [
    {
      sent: 10,
      added: 0,
      to_save: 0,
      to_review: 0,
      drafting: 0,
      waiting: 0,
      ...fields,
    },
  ];

  it("is done once a dataset or a test is there, and says which", () => {
    const dataset = { id: "d1" };
    expect(testsState({ dataset })).toEqual({ done: true, text: "Dataset" });
    expect(testsState({ tests: tests({ added: 10 }) })).toEqual({
      done: true,
      text: "Environment",
    });
    expect(testsState({ dataset, tests: tests({ added: 10 }) }).text).toBe(
      "Dataset and environment",
    );
  });

  it("is not done by a dataset without a row, and says how it stands", () => {
    const none = { id: "d1", rows: 0, expected_rows: 412 };
    expect(testsState({ dataset: { ...none, filling: true } })).toEqual({
      done: false,
      text: "Dataset being filled",
    });
    // Some of its rows are not all of them.
    const some = { ...none, rows: 6, expected_rows: 1506, filling: true };
    expect(testsState({ dataset: some })).toEqual({
      done: false,
      text: "Dataset 6 of 1,506 rows",
    });
    const empty = { ...none, filling: false };
    expect(testsState({ dataset: empty })).toEqual({
      done: false,
      text: "Dataset is empty",
    });
    expect(testsState({ dataset: empty, tests: tests({ added: 3 }) })).toEqual({
      done: true,
      text: "Environment · dataset is empty",
    });
  });

  it("is not done by drafts, which wait for a person", () => {
    expect(testsState({ tests: tests({ to_review: 1 }) })).toEqual({
      done: false,
      text: "1 draft to review",
    });
    expect(testsState({ tests: tests({ drafting: 4 }) }).text).toBe(
      "4 being drafted",
    );
    expect(
      testsState({ dataset: { id: "d1" }, tests: tests({ to_review: 12 }) }),
    ).toEqual({ done: true, text: "Dataset · 12 drafts to review" });
  });

  it("is not done by tests nobody saved, which no run takes", () => {
    expect(testsState({ tests: tests({ to_save: 11 }) })).toEqual({
      done: false,
      text: "11 tests to save",
    });
    expect(testsState({ tests: tests({ added: 2, to_save: 1 }) })).toEqual({
      done: true,
      text: "Environment · 1 test to save",
    });
    expect(testsState({ tests: tests({ waiting: 50 }) }).text).toBe(
      "50 not drafted yet",
    );
  });

  it.each([
    // The end of a build that was waited for, until the first sessions go in.
    ["ready", "Environment ready"],
    ["building", "Environment being built"],
    ["waiting", "Environment waits for you"],
    ["stopped", "Environment build stopped"],
  ])("says that the project's environment is %s", (kind, text) => {
    const situation = { kind };
    expect(testsState({ situation })).toEqual({ done: false, text });
    // News beside a dataset, but for one that is ready: that reads as if its
    // tests were built too. None once the tests are in one.
    expect(testsState({ dataset: { id: "d1" }, situation }).text).toBe(
      kind === "ready"
        ? "Dataset"
        : `Dataset · ${text.charAt(0).toLowerCase()}${text.slice(1)}`,
    );
    expect(testsState({ tests: tests({ added: 1 }), situation }).text).toBe(
      "Environment",
    );
  });

  it("counts no test that was archived, and says how many were", () => {
    const situation = { kind: "ready" };
    expect(
      testsState({ tests: tests({ added: 0, archived: 50 }), situation }),
    ).toEqual({ done: false, text: "50 tests archived" });
    expect(testsState({ tests: tests({ added: 30, archived: 20 }) })).toEqual({
      done: true,
      text: "Environment · 20 tests archived",
    });
  });

  it("counts tests that were made of its sessions elsewhere, and says so", () => {
    const there = (sessions, tests, covers = tests > 0) => ({
      shared: [
        {
          environment_id: "e1",
          session_ids: Array.from({ length: sessions }, (_, n) => `s${n}`),
          tests,
          covers,
        },
      ],
    });
    expect(testsState(there(43, 40))).toEqual({
      done: true,
      text: "Environment · 40 tests there already",
    });
    // One of its 102 sessions, as a test, leaves the step to do.
    const some = there(1, 1, false);
    expect(testsState({ ...some, situation: { kind: "ready" } })).toEqual({
      done: false,
      text: "1 already in an environment",
    });
    // Drafts are no tests yet, whoever sent them.
    expect(testsState(there(41, 0))).toEqual({
      done: false,
      text: "41 already in an environment",
    });
    // What the topic made itself is said first.
    expect(
      testsState({ ...there(41, 41), tests: tests({ to_save: 2 }) }),
    ).toEqual({ done: true, text: "Environment · 2 tests to save" });
    expect(
      testsState({ ...there(41, 41), tests: tests({ added: 2 }) }).text,
    ).toBe("Environment");
  });

  it("says what a person does next with the tests of an environment", () => {
    const next = (fields) => testsTodo(tests(fields)[0]).todo;
    expect(next({ added: 3 })).toBe("run");
    expect(next({ added: 3, waiting: 1 })).toBe("draft");
    expect(next({ added: 3, waiting: 1, drafting: 1 })).toBe("wait");
    expect(next({ added: 3, drafting: 1, to_save: 2 })).toBe("save");
    expect(next({ added: 3, to_save: 2, to_review: 1 })).toBe("review");
    // Only tests that a run takes are said to run.
    ["to_save", "waiting", "drafting", "to_review"].forEach((state) =>
      expect(testsTodo(tests({ [state]: 1 })[0]).says).not.toMatch(
        /run against your agent/,
      ),
    );
  });

  it("says nothing was started when nothing is left of what was sent", () => {
    expect(testsState({ tests: tests({}) })).toEqual({
      done: false,
      text: null,
    });
  });

  it("counts tests and drafts, and says the sessions behind them", () => {
    const line = (fields) => testsLine(tests(fields)[0], SESSIONS);
    expect(line({ added: 28, to_save: 2, to_review: 12, drafting: 3 })).toBe(
      "28 tests · 2 tests to save · 12 drafts to review · 3 being drafted",
    );
    expect(line({ added: 1, held_ids: ["a"] })).toBe("1 test");
    const held = Array.from({ length: 50 }, (_, n) => `s${n}`);
    expect(line({ added: 33, held_ids: held })).toBe(
      "33 tests, from 50 sessions",
    );
    expect(line({})).toBe("None kept");
  });
});

describe("Close the loop's words and numbers", () => {
  it("reads the goal line from a rate, a count a day or a route", () => {
    expect(goalLine({ now: 0.61, goal: 0.9, goalWhy: "why" })).toEqual({
      kind: "rate",
      value: "61%",
      goal: "90%",
      why: "why",
    });
    expect(
      goalLine({ countGoal: { now: 231.4, goal: 160, why: "w" } }),
    ).toMatchObject({ kind: "count", value: "231 a day", goal: "160 a day" });
    expect(
      goalLine({
        route: { cost: 0.12, routed_cost: 0.05, saving: 0.584, model: "m" },
      }),
    ).toMatchObject({ kind: "cost", value: "$0.12", goal: "$0.05" });
    expect(goalLine({ now: 0.61, goal: null })).toBeNull();
  });

  it("says why the goal is there and that a click changes it", () => {
    expect(goalTip({ why: "the average across all sessions: 70%" })).toBe(
      "The average across all sessions: 70%. Click to change it.",
    );
    expect(goalTip({ why: null })).toBe("Click to change it.");
  });

  it("says what the plan means, with the route's guard", () => {
    const tip = planTip({
      name: "Track an order",
      line: null,
      route: { model: "mini", saving: 0.6, guard: 0.95 },
      silent: false,
    });
    expect(tip).toContain(
      "Same answers for less: Track an order on mini, about 60% lower cost.",
    );
    expect(tip).toContain("Resolution must stay above 95%");
    expect(tip).toMatch(/Three steps in any order\./);
  });

  it("writes the eval's question from Passes when, and reads it back", () => {
    const question = evalQuestion("Refunds", " Say pending. ");
    // It answers every new session, so it says what a session about
    // something else gets.
    expect(question).toBe(
      "Did the agent get this right for “Refunds”? Answer Yes if the session is not about it. It passes when: Say pending.",
    );
    expect(passesWhenOf(`Instant eval (live) · ${question}`)).toBe(
      "Say pending.",
    );
    expect(passesWhenOf("Something else")).toBe("");
    // A fix is a task for a developer: no session passes "Add a tool".
    const fix = "Add an address-change tool.";
    expect(defaultPassesWhen({ root_cause: { fix } })).toBe(
      "The request is resolved.",
    );
    expect(defaultPassesWhen({})).toBe("The request is resolved.");
  });

  it("asks what each grouping sorts by, in the project's own unit", () => {
    const failure = { name: "Said it was done but the tool failed" };
    expect(defaultPassesWhen(failure, "short", "call")).toBe(
      "The call does not show “Said it was done but the tool failed”.",
    );
    expect(evalQuestion(failure.name, "x", "short", "call")).toBe(
      "Did the agent avoid “Said it was done but the tool failed” in this call? It passes when: x",
    );
    expect(evalQuestion("Called refund", "x", "did")).toMatch(
      /^Did the agent do this right: “Called refund”\?/,
    );
    expect(evalQuestion("Annoyed", "x", "feel")).toMatch(
      /^Did the agent handle this well: a user who is “Annoyed”\?/,
    );
    expect(defaultPassesWhen(failure, "want")).toBe("The request is resolved.");
  });

  it("names the eval so that Yes beside it is the pass, and short", () => {
    expect(evalName("Refunds")).toBe("Refunds: handled right");
    expect(evalName("Made it up", "short")).toBe("Avoided: Made it up");
    expect(evalName("x".repeat(200), "did").length).toBeLessThan(100);
  });

  // An explanation's Create eval seeds Passes when with the changed line.
  it("reads a seeded Passes when from the link, trimmed and cut", () => {
    const seeded = (value) =>
      seededPassesWhen(new URLSearchParams(value ? { passes: value } : {}));
    expect(seeded("  Only say a refund is done once it is issued. ")).toBe(
      "Only say a refund is done once it is issued.",
    );
    expect(seeded("")).toBe("");
    expect(seeded(null)).toBe("");
    expect(seeded("x".repeat(400))).toHaveLength(300);
  });

  it("counts the sessions a day", () => {
    expect(perDay(140, week)).toBe(20);
    expect(perDay(140, { start: "x", end: "y" })).toBeNull();
    // The project's rate, from the topic's count and share.
    expect(projectPerDay({ sessions: 140, share: 0.25 }, week)).toBe(80);
    expect(projectPerDay({ sessions: 140, share: null }, week)).toBeNull();
  });
});

describe("Track", () => {
  it("words the alert as the drawer's title says it", () => {
    const kind = watchKind({ basic: false, now: 0.61, threshold: 90 });
    expect(kind).toBe("measure_above");
    expect(watchCondition({ name: "Refunds", kind, threshold: 90 })).toBe(
      "Refunds is back above 90%",
    );
    expect(
      watchCondition({ name: "Refunds", kind: "measure_below", threshold: 80 }),
    ).toBe("Refunds drops below 80%");
    expect(watchCondition({ name: "Refunds", basic: true, threshold: 5 })).toBe(
      "Refunds has errors in more than 5% of sessions",
    );
    expect(
      watchCondition({
        name: "Made it up",
        kind: "volume_below",
        threshold: 1,
        units: { one: "call", many: "calls" },
      }),
    ).toBe("Made it up is back under 1 call a day");
  });

  it("starts an alert on errors over what there is, for it tells of a rise", () => {
    expect([undefined, 0, 0.02].map(errorStart)).toEqual([0.05, 0.05, 0.05]);
    expect([0.04, 0.11, 0.13, 0.94].map(errorStart)).toEqual([
      0.1, 0.15, 0.2, 0.95,
    ]);
  });

  it("knows its own alert among all on the topic", () => {
    const growth = { id: "g", kind: "volume_jump" };
    const latency = { id: "l", kind: "measure_above", measure: "latency" };
    const rate = { id: "r", kind: "measure_below", measure: "resolution_rate" };
    const count = { id: "c", kind: "volume_below" };
    const all = [growth, latency, rate, count];
    expect(ourAlert(all, "resolution")?.id).toBe("r");
    expect(ourAlert(all, "count")?.id).toBe("c");
    expect(ourAlert([growth, latency], "resolution")).toBeNull();
    expect(ourAlert([null], "resolution")).toBeNull();
  });

  it("shows, of two that are on, the one that still tells somebody", () => {
    const rate = { measure: "resolution_rate", status: "on" };
    // The newer one's only reader took itself off in one of its mails.
    const back = {
      ...rate,
      id: "back",
      kind: "measure_above",
      send_to: { slack: false, emails: [], other: false },
    };
    const drop = {
      ...rate,
      id: "drop",
      kind: "measure_below",
      send_to: { slack: false, emails: ["ann@example.com"], other: false },
    };
    expect(ourAlert([back, drop], "resolution")?.id).toBe("drop");
    expect(ourAlert([back], "resolution")?.id).toBe("back");
    // The one on what the page measures comes first all the same.
    const errors = { ...drop, id: "e", measure: "error_share" };
    expect(ourAlert([errors, back], "resolution")?.id).toBe("back");
  });

  it("keeps to the alert that is on when the page measures something else", () => {
    // A page read without a model shows errors in place of resolution.
    const on = {
      id: "r",
      kind: "measure_above",
      measure: "resolution_rate",
      status: "on",
    };
    const errors = { ...on, id: "e", measure: "error_share" };
    expect(ourAlert([on], "errors")?.id).toBe("r");
    expect(ourAlert([on, errors], "errors")?.id).toBe("e");
    expect(ourAlert([on, { ...errors, status: "muted" }], "errors")?.id).toBe(
      "r",
    );
    // One that is off watches nothing: a new one is offered.
    const off = { ...on, status: "muted" };
    expect(ourAlert([off], "errors")).toBeNull();
    // It is named beside the new one, unless it is the one that is shown.
    expect(mutedAlert([errors, off], errors)).toBe(off);
    expect(mutedAlert([off], off)).toBeNull();
    expect(mutedAlert([on, errors, null], null)).toBeNull();
    expect(mutedAlert(undefined, null)).toBeNull();
    expect(watches(errors)).toBe("errors");
    expect(watches({ kind: "measure_above", measure: "latency" })).toBeNull();
  });

  it("says how often it tells: a drop again while it lasts", () => {
    expect(tellsWhen("measure_below", 14)).toMatch(
      /when it drops, then every 14 days while it stays below/,
    );
    expect(tellsWhen("measure_below", 1)).toMatch(/then every day while/);
    expect(tellsWhen("measure_above", 7)).toMatch(/each time this happens/);
    expect(tellsWhen("volume_below", null)).toMatch(/each time this happens/);
    // Back below on a measure where higher is worse is told on the crossing.
    expect(tellsWhen("measure_below", 1, "error_share")).toMatch(
      /each time this happens/,
    );
    expect(tellsWhen("measure_below", 1, "resolution_rate")).toMatch(
      /then every day while/,
    );
  });

  it("says when there are too few to judge, for a rate and for a count", () => {
    const runs = { one: "run", many: "runs" };
    expect(daysWords(1)).toBe("the last 24 hours");
    expect(daysWords(7)).toBe("the last 7 days");
    expect(tooFewWords(runs, { level: { units: 6 } })).toBe(
      "A rate needs 30 runs within 14 days to be judged. This topic has 6, so the alert stays quiet until there are more.",
    );
    expect(tooFewWords(runs, { counts: true })).toMatch(
      /one quiet day would cross it.*from about 3 a day it tells you/,
    );
    // A project whose sessions only began has no usual week to compare with.
    const level = { judged: false, judged_from: "2026-12-29T07:00:00+00:00" };
    expect(tooFewWords(runs, { counts: true, level })).toBe(
      "A count is judged against a full week of all runs before it, and there is none yet. The alert stays quiet until Dec 29.",
    );
  });

  it("says in words which lines and addresses it takes", () => {
    expect(["1", "85", "99"].map((v) => lineProblem(v, false))).toEqual([
      null,
      null,
      null,
    ]);
    ["", "0", "100", "140", "-5", "x"].forEach((v) =>
      expect(lineProblem(v, false)).toBe("From 1 to 99."),
    );
    expect(lineProblem("640", true)).toBeNull();
    expect(lineProblem("0", true)).toBe("At least 1 a day.");
    expect(emailsOf(" a@b.co, c@d.co ,")).toEqual(["a@b.co", "c@d.co"]);
    expect(isEmail("a@b.co")).toBe(true);
    expect(isEmail("a@b")).toBe(false);
  });

  it("names who made what somebody else is about to undo", () => {
    const sam = { id: "u2", name: "Sam Lee" };
    expect(makerWords(sam, { id: "u1" })).toBe("Sam Lee made it. ");
    expect(makerWords(sam, { id: "u2" })).toBe("");
    expect(makerWords(null, { id: "u1" })).toBe("");
  });

  it("counts a topic of what goes wrong, also one too small for a goal", () => {
    const goal = { now: 231, goal: 160 };
    expect(shortCount(goal, { sessions: 1617 }, week)).toBe(goal);
    expect(shortCount(null, { sessions: 70 }, week)).toEqual({
      now: 10,
      goal: 8,
    });
    expect(shortCount(null, { sessions: 7 }, week)).toEqual({
      now: 1,
      goal: 1,
    });
  });
});
