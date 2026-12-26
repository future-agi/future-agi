import { describe, expect, it } from "vitest";
import {
  FAILING_CAP,
  PASSING_CAP,
  datasetError,
  datasetName,
  defaultPassesWhen,
  evalQuestion,
  fixLine,
  fixPlanTip,
  fixTip,
  goalLine,
  goalTip,
  labelled,
  passesWhenOf,
  perDay,
  pickCases,
  planTip,
  projectPerDay,
  seededPassesWhen,
  stepNumbers,
  stepOrder,
  WATCH_RATE_KINDS,
  watchAlert,
  watchCondition,
  watchKind,
  watchMeasure,
} from "../loopModel";
import sameCondition from "../../../../../../../../api_contracts/topics/alert-same-condition-cases.json";

describe("the alert Watch after release changes", () => {
  const below = { id: "b", kind: "measure_below", measure: "resolution_rate" };
  const above = { id: "a", kind: "measure_above", measure: "resolution_rate" };
  const other = { id: "o", kind: "measure_below", measure: "satisfied_share" };
  const count = { id: "c", kind: "volume_below", measure: "topic_volume" };
  const growth = { id: "g", kind: "volume_jump", measure: "topic_volume" };
  const rate = { counts: false, measure: "resolution_rate" };

  it("is the rate alert on the step's measure, the drop below first", () => {
    expect(watchAlert([other, above, below, growth], rate)).toBe(below);
    expect(watchAlert([other, above], rate)).toBe(above);
  });

  it("is the alert of the kind a save sends, when asked for one", () => {
    const list = [other, below, above];
    expect(watchAlert(list, { ...rate, kind: "measure_above" })).toBe(above);
    const onlyBelow = [other, below];
    expect(watchAlert(onlyBelow, { ...rate, kind: "measure_above" })).toBeNull();
  });

  it("watches the resolution rate, or the error share on a basic read", () => {
    expect(watchMeasure({ basic: false })).toBe("resolution_rate");
    expect(watchMeasure({ basic: true })).toBe("error_share");
  });

  it("is never another measure's alert, a growth or a count alert", () => {
    expect(watchAlert([other, growth, count], rate)).toBeNull();
    expect(watchAlert(undefined, rate)).toBeNull();
  });

  // The backend's save_alert test reads the same cases. The step reads one
  // topic's list, so project-wide alerts never reach it, and it saves only
  // the rate kinds.
  it.each(
    sameCondition.cases
      .filter((c) => c.saved.topic && WATCH_RATE_KINDS.includes(c.save.kind))
      .map((c) => [c.name, c]),
  )(
    "treats a saved alert as the one a save changes as the backend does: %s",
    (_name, { saved, save, updates }) => {
      const alert = { id: "saved", kind: saved.kind, measure: saved.measure };
      expect(
        watchAlert([alert], { counts: false, measure: save.measure }),
      ).toBe(updates ? alert : null);
    },
  );

  it("is the count alert on a count goal", () => {
    expect(watchAlert([below, growth, count], { counts: true })).toBe(count);
    expect(watchAlert([below, growth], { counts: true })).toBeNull();
  });
});

describe("Close the loop's step count and Simulate's result", () => {
  it("numbers only the steps it counts, so N/M matches the tiles", () => {
    // Cheaper model is a hand-off to Gateway: no number.
    expect(stepNumbers(["dataset", "simulate", "watch"])).toEqual({
      dataset: 1,
      simulate: 2,
      watch: 3,
    });
  });

  it("words the Fix plan tooltip from the steps shown", () => {
    expect(fixPlanTip({ route: null, steps: 3 })).toBe("The 3-step plan below");
    expect(fixPlanTip({ route: { model: "m" }, steps: 3 })).toBe(
      "The plan below: route it to a cheaper model",
    );
    expect(fixPlanTip({ route: null, steps: 0 })).toBe("The plan below");
  });

  it("says Simulate's result as a test run on the failing cases", () => {
    const run = { with_fix: 0.84, was: 0.31, cases: 50 };
    expect(fixLine(run)).toBe("fix 84%");
    expect(fixLine(null)).toBeNull();
    expect(fixTip(run)).toBe(
      "Test run in Simulate, not live: 84% of 50 of this topic's failing sessions pass with the fix, against 31% without it.",
    );
  });

  it("names the step that watches a route's guard", () => {
    const tip = planTip({
      name: "Track an order",
      line: null,
      route: { model: "mini", saving: 0.6, guard: 0.84 },
      silent: false,
      steps: 3,
      watchStep: 3,
    });
    expect(tip).toContain(
      "Resolution must stay above 84% (step 3 watches it).",
    );
  });
});

describe("Close the loop's words and numbers", () => {
  it("orders the steps, with Cheaper model first on a route", () => {
    expect(stepOrder({ route: null })).toEqual([
      "eval",
      "dataset",
      "simulate",
      "watch",
    ]);
    expect(stepOrder({ route: { model: "m" } })).toEqual([
      "route",
      "dataset",
      "simulate",
      "watch",
    ]);
    // No environment to replay the cases: no Simulate fix.
    expect(stepOrder({ route: null, simulate: false })).toEqual([
      "eval",
      "dataset",
      "watch",
    ]);
  });

  it("says why a dataset was refused in the server's words, never permissions", () => {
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
    expect(tip).toMatch(/Four steps in any order\./);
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
    expect(defaultPassesWhen({ root_cause: { fix: " Fix it. " } })).toBe(
      "Fix it.",
    );
    expect(defaultPassesWhen({})).toBe("The request is resolved.");
    // A falls-short topic with no reported fix names its own failure.
    const failure = { name: "Said it was done but the tool failed" };
    expect(defaultPassesWhen(failure, "short")).toBe(
      "The session does not show “Said it was done but the tool failed”.",
    );
    expect(defaultPassesWhen(failure, "want")).toBe("The request is resolved.");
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

  it("counts the labelled sessions and the sessions a day", () => {
    expect(labelled({ sessions: 120, outcomes: { resolved: 73 } })).toEqual({
      fail: 47,
      pass: 73,
      total: 120,
    });
    const week = {
      start: "2026-12-07T00:00:00Z",
      end: "2026-12-14T00:00:00Z",
    };
    expect(perDay(140, week)).toBe(20);
    expect(perDay(140, { start: "x", end: "y" })).toBeNull();
    // The project's rate, from the topic's count and share.
    expect(projectPerDay({ sessions: 140, share: 0.25 }, week)).toBe(80);
    expect(projectPerDay({ sessions: 140, share: null }, week)).toBeNull();
  });

  it("names the dataset for the window's last day", () => {
    expect(datasetName("Refunds", "2026-12-14T00:00:00Z")).toBe(
      "Refunds · cases from Dec 14",
    );
  });

  it("picks up to 200 that went wrong and 50 that went right, each once", () => {
    const failing = Array.from({ length: 260 }, (_, i) => `w${i}`);
    const passing = ["w0", ...Array.from({ length: 80 }, (_, i) => `r${i}`)];
    const picked = pickCases({ failing: [...failing, "w1"], passing });
    expect(picked.wrong).toHaveLength(FAILING_CAP);
    expect(picked.right).toHaveLength(PASSING_CAP);
    expect(picked.right).not.toContain("w0");
    expect(new Set(picked.ids).size).toBe(picked.ids.length);
  });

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
  });
});
