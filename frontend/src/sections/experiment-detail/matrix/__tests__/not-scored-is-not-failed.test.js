// A row that ran and has no score yet is not a failed row, and not a row that
// never ran: every sentence built from the pair's compare says how many rows
// wait for a score, gives no ship advice that rests on them, and still names
// a real failure. The page candidate's name never stands on another run's
// rows.
import { describe, expect, it } from "vitest";
import { compareRuns, notRunText } from "src/sections/common/Runs/runNumbers";
import { shipLine } from "src/sections/develop-detail/ExperimentTab/leaderboardHeadline";
import { buildMatrixModel, verdictInputs } from "../matrixModel";
import { pageShipLine } from "../pageShip";
import {
  coverageText,
  scopeVerdictInputs,
  shipLineOf,
  verdictOfCompare,
} from "../verdictScope";
import { worseEvaluatorsText } from "../../compareSummary";
import {
  LOUD_OLD,
  PLAIN,
  PLAIN_OLD,
  POLITE,
  RUNS,
  RUN_IDS,
  SHORT,
  cell,
  matrixOf,
  metric,
} from "./unscoredRuns.fixture";

const runsById = Object.fromEntries(RUNS.map((r) => [r.run_id, r]));
const pair = (matrix, candidateId, baselineId = PLAIN) =>
  compareRuns({ matrix, baselineId, candidateId, candidateEnded: true });
const names = {
  cand: "Loud bot (#3)",
  base: "Plain bot (#12)",
  rowLabel: (n) => `Row ${n}`,
  noun: "row",
};
const itemsOf = (matrix) =>
  scopeVerdictInputs(
    verdictInputs(
      buildMatrixModel(matrix, { runIds: RUN_IDS, baselineId: PLAIN }),
      runsById,
    ),
    { matrix, baselineId: PLAIN, noun: "row" },
  );
const shipOf = (items) =>
  shipLineOf(items, {
    candId: LOUD_OLD,
    rowLabelOf: (id) => id.replace("row-", ""),
    baseLabel: "#12",
    candName: names.cand,
    baseName: names.base,
    noun: "row",
  });

describe("the ship line of a candidate with no scored row", () => {
  it("never reads another run's failures out under its name", () => {
    // #3 has no verdict of its own; #11 fails rows 1, 2 and 4.
    const items = itemsOf(matrixOf());
    expect(items.map((v) => v.runId)).not.toContain(LOUD_OLD);
    expect(items[0].compare.worseIds).toEqual(["row-1", "row-2", "row-4"]);
    expect(shipOf(items)?.text ?? "").not.toMatch(/Loud bot|Don't ship/);
  });

  it("says how many rows are not scored yet, with no ship advice", () => {
    const unscored = matrixOf({ [LOUD_OLD]: Array(4).fill([null, null]) });
    const s = pageShipLine(pair(unscored, LOUD_OLD), names);
    expect(s.text).toBe("Not fully scored yet: 4 of 4 rows for Loud bot (#3).");
    expect(s.tone).toBe("tie");
    expect(s.rowId).toBeNull();
    // Short answer scored rows 1 and 4 in both runs: those two count.
    expect(pageShipLine(pair(matrixOf(), LOUD_OLD), names).text).toBe(
      "No row got worse on the 2 with scores in both runs. Not fully scored yet: 4 of 4 rows for Loud bot (#3).",
    );
  });
});

describe("a row counts for every evaluation that scored it in both runs", () => {
  // The stored scores of a 40-row experiment that ran into the plan's
  // evaluations a minute: `[Judge, Short answer]` of baseline and candidate.
  const STORED_40 = [
    ...Array(15).fill([
      [null, null],
      [null, null],
    ]),
    ...Array(10).fill([
      [null, 1],
      [null, 1],
    ]),
    ...Array(13).fill([
      [null, 1],
      [null, 0],
    ]),
    [
      [null, null],
      [null, 0],
    ],
    [
      [null, 1],
      [null, null],
    ],
  ];
  const matrix = {
    ...matrixOf(),
    rows: STORED_40.map(([base, cand], i) => ({
      row_id: `r${i + 1}`,
      n: i + 1,
      label: String(i + 1),
      values: {},
      cells: { [PLAIN]: cell(...base), [POLITE]: cell(...cand) },
    })),
  };
  const compare = pair(matrix, POLITE);

  it("counts the 13 worse rows, and says the drop is real", () => {
    expect([compare.worse, compare.same, compare.better]).toEqual([13, 10, 0]);
    expect(compare.notRun).toBe(17);
    expect(compare.scopeText).toBe("across 23 rows with scores in both runs");
    expect(compare.deltaPts).toBe(-56.5);
    expect(compare.significant).toBe(true);
    const line = pageShipLine(compare, { ...names, cand: "Polite bot (#2)" });
    expect(line.text).toBe(
      "Don't ship Polite bot (#2) yet: it fails Row 26, Row 27 and 11 more, which Plain bot (#12) passes. Not fully scored yet: 26 of 40 rows for Polite bot (#2) and 40 of 40 rows for Plain bot (#12).",
    );
    expect(worseEvaluatorsText(matrix, compare)).toBe("Short answer");
  });

  it("the Matrix table counts the same rows as its headline", () => {
    const model = buildMatrixModel(matrix, {
      runIds: [PLAIN, POLITE],
      baselineId: PLAIN,
    });
    expect(model.columnsById[POLITE].worseRows).toEqual(compare.worseIds);
    expect(model.columnsById[POLITE].better).toBe(0);
  });

  it("reads the evaluation two experiments share by its shared key", () => {
    // Each experiment has its own copy: `local_metric_ids` names it.
    const own = (id) => (k) => (k === SHORT ? `short-of-${id}` : k);
    const renamed = (c, name) => ({
      ...c,
      passed_evals: c.passed_evals.map((ids) => ids.map(name)),
      failed_evals: c.failed_evals.map((ids) => ids.map(name)),
    });
    const across = {
      ...matrix,
      rows: matrix.rows.map((r) => ({
        ...r,
        cells: {
          [PLAIN]: renamed(r.cells[PLAIN], own("a")),
          [POLITE]: renamed(r.cells[POLITE], own("b")),
        },
      })),
      summary: {
        metrics: [
          {
            ...metric(SHORT, "Short answer"),
            local_metric_ids: { [PLAIN]: "short-of-a", [POLITE]: "short-of-b" },
          },
        ],
      },
    };
    expect(pair(across, POLITE).worseIds).toEqual(compare.worseIds);
  });

  it("compares nothing where no evaluation scored both runs", () => {
    const apart = matrixOf({ [POLITE]: Array(4).fill([1, null]) });
    const c = compareRuns({
      matrix: apart,
      baselineId: PLAIN_OLD, // Only Short answer.
      candidateId: POLITE, // Only Judge.
      candidateEnded: true,
    });
    expect([c.worse, c.better, c.same, c.notRun]).toEqual([0, 0, 0, 4]);
    // No tie and no "worse 0" is said about rows nothing compared.
    const verdict = verdictOfCompare(c, {
      candidate: { label: "#11", name: "Polite bot" },
      baseline: { label: "#5" },
      noun: "row",
    });
    expect(verdict.sentence).toMatch(
      / can't be compared: no row has a Pass\/fail result in both runs\.$/,
    );
    expect(verdict.sentence).not.toMatch(/Too close to call|worse/);
  });
});

describe("a pair where some rows wait for a score", () => {
  it("does not tell to run rows that ran", () => {
    const s = pageShipLine(pair(matrixOf(), PLAIN_OLD), {
      ...names,
      cand: "Plain bot (#5)",
    });
    expect(s.text).toBe(
      "No row got worse on the 4 with scores in both runs. Not fully scored yet: 3 of 4 rows for Plain bot (#5).",
    );
    expect(s.text).not.toMatch(/ship/);
  });

  it("does not call a candidate fine while the baseline is not scored", () => {
    const s = pageShipLine(pair(matrixOf(), PLAIN, PLAIN_OLD), {
      ...names,
      cand: "Plain bot (#12)",
      base: "Plain bot (#5)",
    });
    expect(s.tone).toBe("tie");
    expect(s.text).toBe(
      "No row got worse on the 4 with scores in both runs. Not fully scored yet: 3 of 4 rows for Plain bot (#5).",
    );
  });

  it("still names a real failure, and gives no advice within noise", () => {
    const matrix = matrixOf({
      [LOUD_OLD]: [
        [1, 0],
        [null, null],
        [null, null],
        [1, 1],
      ],
    });
    const s = pageShipLine(pair(matrix, LOUD_OLD), names);
    expect(s.text).toBe(
      "Loud bot (#3) fails Row 1, which Plain bot (#12) passes. Not fully scored yet: 2 of 4 rows for Loud bot (#3).",
    );
    expect(s.parts.map((p) => p.text).join("")).toBe(s.text);
    expect(s.tone).toBe("tie");
    expect(s.rowId).toBe("row-1");
  });

  it("keeps Don't ship on real failures and counts the rest beside it", () => {
    const s = shipLine(pair(matrixOf(), POLITE), {
      ...names,
      cand: "Polite bot (#11)",
    });
    expect(s.text).toBe(
      "Don't ship Polite bot (#11) yet: it fails Row 1, Row 2 and 1 more, which Plain bot (#12) passes.",
    );
    const waiting = matrixOf({
      [POLITE]: [
        [1, 0],
        [1, 0],
        [null, null],
        [1, 0],
      ],
    });
    const w = shipLine(pair(waiting, POLITE), {
      ...names,
      cand: "Polite bot (#11)",
    });
    expect(w.text).toBe(
      `${s.text} Not fully scored yet: 1 of 4 rows for Polite bot (#11).`,
    );
    expect(w.parts.map((p) => p.text).join("")).toBe(w.text);
  });
});

describe("the coverage of a pair with rows waiting for a score", () => {
  const compare = pair(matrixOf(), LOUD_OLD);

  it("never says a row that ran did not run", () => {
    expect(coverageText(compare, { candidate: "#3", noun: "row" })).toBe(
      "Not fully scored yet: 4 of 4 rows for #3",
    );
    expect(notRunText(compare, { candidate: "Loud bot" })).toBe(
      "not fully scored yet: 4 of 4 rows for Loud bot",
    );
    expect(compare.scopeText).toBe("across 2 rows with scores in both runs");
  });

  it("keeps the words for a row that never ran", () => {
    const matrix = matrixOf();
    delete matrix.rows[3].cells[POLITE];
    const c = pair(matrix, POLITE);
    expect(coverageText(c, { candidate: "#11", noun: "row" })).toBe(
      "#11 ran 3 of 4 rows; Row 4 unknown",
    );
    expect(c.scopeText).toBe("across 3 rows both ran");
  });
});

describe("a run with nothing to count is not waiting", () => {
  it("a score with no Pass/fail rule leaves the row alone", () => {
    const matrix = matrixOf();
    matrix.columns[LOUD_OLD].pass_fail_evals = 0;
    expect(pair(matrix, LOUD_OLD).rows.some((r) => r.unscored)).toBe(false);
  });
});
