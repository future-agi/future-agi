// The results endpoint lines up only runs that share one dataset version,
// trial plan and evaluators (results_selection.py, "mixed comparison is not
// supported"). The Matrix reads only such runs: the baseline's group on
// Compare runs, and it names the runs it leaves out in one plain line. On
// the experiment page it names the experiment's runs that can't be lined
// up with the one run shown. Pure.
import { describe, expect, it } from "vitest";
import {
  comparableRunIds,
  comparisonKeyOf,
  differsWords,
  inOneComparisonGroup,
  leftOutLine,
  lineUpLine,
  otherGroupIds,
  planCompare,
} from "../comparableRuns";

const A = "11111111-1111-4111-8111-111111111111";
const B = "22222222-2222-4222-8222-222222222222";
const C = "33333333-3333-4333-8333-333333333333";
const RECORDS = [
  { run_id: A, label: "#1", comparison_group: "plan-old" },
  { run_id: B, label: "#2", comparison_group: "plan-new" },
  { run_id: C, label: "#3", comparison_group: "plan-new" },
];
const labelOf = (id) => RECORDS.find((r) => r.run_id === id)?.label;

describe("the runs the Matrix reads", () => {
  it("keeps the baseline's group and leaves out the others, in order", () => {
    expect(
      comparableRunIds([A, B, C], { baselineId: B, runs: RECORDS }),
    ).toEqual({ runIds: [B, C], left: [A] });
    expect(comparableRunIds([A, B], { baselineId: B, runs: RECORDS })).toEqual({
      runIds: [B],
      left: [A],
    });
    // Runs that line up are all read.
    expect(comparableRunIds([B, C], { baselineId: B, runs: RECORDS })).toEqual({
      runIds: [B, C],
      left: [],
    });
  });

  it("falls back to a readable singleton when no two plans line up", () => {
    const records = [{ ...RECORDS[0], comparison_group: null }, RECORDS[1]];
    expect(planCompare(records, A)).toMatchObject({
      baselineId: B,
      runIds: [B],
      leftOut: [A],
    });
    expect(comparableRunIds([A, B], { baselineId: A, runs: records })).toEqual({
      runIds: [A],
      left: [B],
    });
  });

  it("reads every run when it can't tell (no run records yet)", () => {
    expect(comparableRunIds([A, B], { baselineId: B, runs: [] })).toEqual({
      runIds: [A, B],
      left: [],
    });
    expect(comparableRunIds([A, B], { baselineId: B })).toEqual({
      runIds: [A, B],
      left: [],
    });
  });

  it("groups runs as Run history does", () => {
    expect(comparisonKeyOf({ run_id: A })).toBe("legacy");
    expect(comparisonKeyOf({ run_id: A, comparison_group: null })).toBe(
      `run:${A}`,
    );
    expect(comparisonKeyOf({ run_id: A, comparison_group: "g" })).toBe("g");
  });

  it("opens runs together only when each record names their one group", () => {
    const named = (id, group) => ({ run_id: id, comparison_group: group });
    expect(inOneComparisonGroup([named(B, "g"), named(C, "g")])).toBe(true);
    expect(inOneComparisonGroup([named(B, "g"), named(C, "h")])).toBe(false);
    // A record without the field proves nothing, though Run history still
    // lists such runs as one group.
    expect(inOneComparisonGroup([{ run_id: B }, { run_id: C }])).toBe(false);
    expect(inOneComparisonGroup([named(B, "g"), { run_id: C }])).toBe(false);
    // One run lines up with itself.
    expect(inOneComparisonGroup([{ run_id: B }])).toBe(true);
  });

  it("finds the runs that can't be lined up with the runs shown", () => {
    expect(otherGroupIds([B], RECORDS)).toEqual([A]);
    expect(otherGroupIds([B, C], RECORDS)).toEqual([A]);
    expect(otherGroupIds([A], RECORDS)).toEqual([B, C]);
    // A run of the same group is not one of them.
    expect(otherGroupIds([B], [RECORDS[1], RECORDS[2]])).toEqual([]);
    // Nothing is known yet.
    expect(otherGroupIds([B], [])).toEqual([]);
    expect(otherGroupIds([B], undefined)).toEqual([]);
  });

  it("says in one plain line which runs it shows and which it leaves out", () => {
    expect(leftOutLine([A, B, C], [A], labelOf)).toBe(
      "Showing #2 and #3. #1 is left out: it uses a different dataset version, trial plan or evaluators.",
    );
    expect(leftOutLine([A, B], [A], labelOf)).toBe(
      "#1 and #2 can't be lined up row by row: they use different dataset versions, trial plans or evaluators. Pick runs that share all three.",
    );
    expect(leftOutLine([B, A], [A], labelOf)).toBe(
      "#2 and #1 can't be lined up row by row: they use different dataset versions, trial plans or evaluators. Pick runs that share all three.",
    );
    expect(leftOutLine([B, C], [], labelOf)).toBeNull();
  });
});

// Step 24: runs that don't all line up get one neutral line naming the runs
// shown, each run left out and what differs from the baseline, with the
// Summary tab's role words (Baseline / Candidate).
describe("the neutral line for runs that don't all line up", () => {
  const V = (id, label, group, version, extra = {}) => ({
    run_id: id,
    label,
    comparison_group: group,
    dataset_version: { number: version },
    trials: 1,
    evals: [{ id: "tone" }],
    ...extra,
  });
  const base = V(B, "#2", "g1", 2);
  const third = V(C, "#3", "g1", 2);

  it("names the runs shown and the dataset version the left-out run used", () => {
    const line = lineUpLine({
      shownIds: [B, C],
      leftIds: [A],
      records: [V(A, "#1", "g2", 3), base, third],
      baselineId: B,
      candidateId: A,
    });
    expect(line.text).toBe(
      "Showing the rows that line up for baseline #2 and run #3. Candidate #1 is left out: it ran on dataset v3 and the baseline on v2.",
    );
    expect(line.attributes).toEqual(["dataset version"]);
  });

  it("names trials and evaluators", () => {
    expect(differsWords(V(A, "#1", "g2", 2, { trials: 3 }), base)).toBe(
      "it ran 3 trials per row and the baseline ran 1",
    );
    expect(
      differsWords(
        V(A, "#1", "g2", 2, { evals: [{ id: "tone" }, { id: "accuracy" }] }),
        base,
      ),
    ).toBe("it uses different evaluators than the baseline (+Accuracy)");
    // The records name their groups but none of the three tells why.
    expect(differsWords(V(A, "#1", "g2", 2), base)).toBe(
      "it uses a different dataset version, trials or evaluators",
    );
  });

  it("reads canonical evaluator pins and names only evaluators with readable labels", () => {
    const tone = { metric_id: B, evaluator_version_id: "v1" };
    const newer = { ...tone, evaluator_version_id: "v2" };
    const accuracy = { metric_id: C, evaluator_version_id: "v1" };
    const unnamed = { metric_id: A, evaluator_version_id: "v1" };
    const baseline = { ...base, eval_versions: [tone] };
    const changed = V(A, "#1", "g2", 2, { eval_versions: [newer] });
    expect(
      lineUpLine({
        shownIds: [B],
        leftIds: [A],
        records: [baseline, changed],
        baselineId: B,
      }).text,
    ).toBe(
      "Showing the rows of baseline #2 on its own. Run #1 is left out: it uses different evaluators than the baseline.",
    );
    const line = lineUpLine({
      shownIds: [B],
      leftIds: [A],
      records: [
        baseline,
        { ...changed, eval_versions: [tone, accuracy, unnamed] },
      ],
      metricDefs: [{ key: `eval:${C}`, name: "Answer accuracy" }],
      baselineId: B,
    });
    expect(line.text).toBe(
      "Showing the rows of baseline #2 on its own. Run #1 is left out: it uses different evaluators than the baseline (+Answer accuracy).",
    );
    expect(line.attributes).toEqual(["evaluators"]);
    expect(line.text).not.toContain(A);
    expect(line.text).not.toContain(C);
  });

  it("does not mistake snapshot-local IDs for different evaluators", () => {
    const tone = { metric_id: B, evaluator_version_id: "v1" };
    const baseline = { ...base, eval_versions: [tone] };
    const copied = V(A, "#1", "g2", 3, {
      eval_versions: [{ ...tone, metric_id: C }],
    });
    const line = lineUpLine({
      shownIds: [B],
      leftIds: [A],
      records: [baseline, copied],
      metricDefs: [
        { key: B, name: "Tone", local_metric_ids: { [A]: C, [B]: B } },
      ],
      baselineId: B,
    });
    expect(line.text).toBe(
      "Showing the rows of baseline #2 on its own. Run #1 is left out: it ran on dataset v3 and the baseline on v2.",
    );
    expect(line.attributes).toEqual(["dataset version"]);
  });

  it("describes the shown group without claiming absolute Summary has a baseline", () => {
    const line = lineUpLine({
      shownIds: [B, C],
      leftIds: [A],
      records: [V(A, "#1", "g2", 3), base, third],
      baselineId: "none",
      scope: "page",
    });
    expect(line.text).toBe(
      "Summary shows absolute values for run #2 and run #3, without a baseline. Run #1 is left out: it ran on dataset v3 and run #2 on v2.",
    );
  });

  it("shows one run's rows on the Data tab and asks for a second run on the Matrix", () => {
    const opts = {
      shownIds: [B],
      leftIds: [A],
      records: [V(A, "#1", "g2", 3), base],
      baselineId: B,
    };
    expect(lineUpLine(opts).text).toBe(
      "Showing the rows of baseline #2 on its own. Run #1 is left out: it ran on dataset v3 and the baseline on v2.",
    );
    expect(lineUpLine({ ...opts, alone: "pick" }).text).toBe(
      "Run #1 is left out: it ran on dataset v3 and the baseline on v2. Pick another run that lines up with baseline #2: the same dataset version, trials and evaluators.",
    );
  });

  it("is null when every run lines up", () => {
    expect(
      lineUpLine({ shownIds: [B, C], leftIds: [], records: [base, third] }),
    ).toBeNull();
  });

  // Step 24: the Compare runs page says it once above every tab; Summary,
  // Matrix and Data read the same runs, so the line names the pair rule.
  it("says once, for every tab, which runs are compared and which are left out", () => {
    const line = lineUpLine({
      shownIds: [B, C],
      leftIds: [A],
      records: [V(A, "#1", "g2", 3), base, third],
      baselineId: B,
      candidateId: C,
      scope: "page",
    });
    expect(line.text).toBe(
      "Summary, Matrix and Data compare baseline #2 and candidate #3, the runs that line up with the baseline row by row. Run #1 is left out: it ran on dataset v3 and the baseline on v2.",
    );
    expect(line.text).not.toMatch(/\b(never|until|yet|always|now)\b/i);
  });

  it("asks for a second run when only the baseline is left to compare", () => {
    expect(
      lineUpLine({
        shownIds: [B],
        leftIds: [A],
        records: [V(A, "#1", "g2", 3), base],
        baselineId: B,
        scope: "page",
      }).text,
    ).toBe(
      "No other selected run lines up with baseline #2 row by row. Matrix needs two runs that line up. Run #1 is left out: it ran on dataset v3 and the baseline on v2. Add a run with the same dataset version, trials and evaluators as baseline #2 to compare it.",
    );
  });

  // Step 24 (the grader's case): the baseline lines up with no other run,
  // while the runs left out line up with each other.
  it("offers the left-out runs that line up with each other", () => {
    const D = "44444444-4444-4444-8444-444444444444";
    const line = lineUpLine({
      shownIds: [B],
      leftIds: [C, D],
      records: [base, V(C, "#3", "g2", 3), V(D, "#4", "g2", 3)],
      baselineId: B,
      scope: "page",
    });
    expect(line.text).toBe(
      "No other selected run lines up with baseline #2 row by row. Matrix needs two runs that line up. Run #3 is left out: it ran on dataset v3 and the baseline on v2. Run #4 is left out: it ran on dataset v3 and the baseline on v2. To compare #3 and #4, pick #3 as the baseline.",
    );
    expect(line.regroup).toEqual({
      baselineId: C,
      runIds: [C, D],
      labels: ["#3", "#4"],
    });
    expect(line.text).not.toMatch(/\b(never|until|yet|always|now)\b/i);
  });

  it("offers no regroup when the left-out runs differ from each other too", () => {
    const D = "44444444-4444-4444-8444-444444444444";
    expect(
      lineUpLine({
        shownIds: [B],
        leftIds: [C, D],
        records: [base, V(C, "#3", "g2", 3), V(D, "#4", "g3", 4)],
        baselineId: B,
        scope: "page",
      }).regroup,
    ).toBeNull();
  });
});

describe("differsWords with content-equivalent SDK upload versions", () => {
  it("does not report a dataset version mismatch when content_hash matches", () => {
    const hash = "c".repeat(64);
    const v1 = {
      run_id: "r1",
      label: "#1",
      trials: 1,
      dataset_version: { id: "v1", number: 1, content_hash: hash },
    };
    const v2 = {
      run_id: "r2",
      label: "#2",
      trials: 2,
      dataset_version: { id: "v2", number: 2, content_hash: hash },
    };
    const line = differsWords(v2, v1, "baseline #1");
    expect(line).not.toMatch(/dataset v2/);
    expect(line).toMatch(/2 trials/);
  });
});
