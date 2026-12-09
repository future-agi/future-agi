// Matrix Results differ filter & count: pass/fail tasks keep the all-pass vs
// all-fail rule, and score-only tasks compare the formatted score each cell
// shows so the count next to the table agrees with the rows shown.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import { glossaryEntry } from "src/sections/common/ux/glossary";
import MatrixCell from "../MatrixCell";
import { MatrixToolbar } from "../MatrixHeader";
import headerSource from "../MatrixHeader.jsx?raw";
import {
  SHOW_OPTIONS,
  buildMatrixModel,
  cellShownScore,
} from "../matrixModel";
import { TS2_MATRIX, runId } from "./ts2Matrix.fixture";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/ux/oneview/ViewMenu", () => ({
  default: () => null,
}));

const RUN_A = "11111111-1111-4111-8111-111111111111";
const RUN_B = "22222222-2222-4222-8222-222222222222";
const METRIC = "33333333-3333-4333-8333-333333333333";

const scoreCell = (value, n = 1) => ({
  trials: Array(n).fill(null),
  trace_summary: Array.from({ length: n }, (_, i) => ({
    status: "completed",
    trial_number: i + 1,
    carried: false,
  })),
  failed_evals: Array.from({ length: n }, () => []),
  scores: {
    [METRIC]:
      value == null
        ? { value: null, status: "not_assessed", n: 0 }
        : { value, status: "assessed", n },
  },
});

const verdictCell = (trials, extraScores) => ({
  trials,
  trace_summary: trials.map((_, i) => ({
    status: "completed",
    trial_number: i + 1,
    carried: false,
  })),
  failed_evals: trials.map(() => []),
  ...(extraScores ? { scores: extraScores } : {}),
});

const scoreOnlyMatrix = (pairs, opts = {}) => {
  // `passFailEvals: undefined` must OMIT the field (a JS default would not).
  const passFailEvals = "passFailEvals" in opts ? opts.passFailEvals : 0;
  const metricDef = opts.metricDef ?? {
    key: METRIC,
    name: "quality",
    kind: "eval",
  };
  return scoreOnlyMatrixWith(pairs, { passFailEvals, metricDef });
};

const scoreOnlyMatrixWith = (pairs, { passFailEvals, metricDef }) => ({
  rows: pairs.map(([a, b], i) => ({
    row_id: `score-row-${i + 1}`,
    n: i + 1,
    label: `S${i + 1}`,
    cells: {
      [RUN_A]: scoreCell(a),
      [RUN_B]: scoreCell(b),
    },
  })),
  columns: {
    [RUN_A]: {
      label: "#1",
      trials: 1,
      status: "completed",
      ...(passFailEvals !== undefined
        ? { pass_fail_evals: passFailEvals }
        : {}),
    },
    [RUN_B]: {
      label: "#2",
      trials: 1,
      status: "completed",
      ...(passFailEvals !== undefined
        ? { pass_fail_evals: passFailEvals }
        : {}),
    },
  },
  summary: { metrics: [metricDef] },
});

afterEach(cleanup);

describe("score-only tasks in the Matrix Results differ filter", () => {
  const pairs = [
    [0.9, 0.25],
    [0.85, 0.85],
    [0.4, 0.7],
  ];

  it("counts 2 differing rows for 0.90 vs 0.25, 0.85 vs 0.85, and 0.40 vs 0.70 and filters to those 2 rows", () => {
    const matrix = scoreOnlyMatrix(pairs);
    const allModel = buildMatrixModel(matrix, { runIds: [RUN_A, RUN_B] });
    expect(allModel.showCounts).toEqual({
      all: 3,
      disagree: 2,
      flaky: 0,
      nobody: 0,
      everyone: 0,
    });

    const filtered = buildMatrixModel(matrix, {
      runIds: [RUN_A, RUN_B],
      show: "disagree",
    });
    expect(filtered.showCounts.disagree).toBe(2);
    expect(filtered.rows).toHaveLength(2);
    expect(filtered.rows.map((r) => r.row_id)).toEqual([
      "score-row-1",
      "score-row-3",
    ]);
  });

  it("gives the same count when columns omit pass_fail_evals", () => {
    const matrix = scoreOnlyMatrix(pairs, { passFailEvals: undefined });
    const filtered = buildMatrixModel(matrix, {
      runIds: [RUN_A, RUN_B],
      show: "disagree",
    });
    expect(filtered.showCounts.disagree).toBe(2);
    expect(filtered.rows.map((r) => r.row_id)).toEqual([
      "score-row-1",
      "score-row-3",
    ]);
  });

  it("compares the formatted score each Matrix cell displays", () => {
    const matrix = scoreOnlyMatrix([
      [0.851, 0.854],
      [0.854, 0.856],
      [0.9, null],
    ]);
    const model = buildMatrixModel(matrix, {
      runIds: [RUN_A, RUN_B],
      show: "disagree",
    });
    expect(
      cellShownScore(
        matrix.rows[0].cells[RUN_A],
        model.metricNames,
        model.metricDefs,
      ),
    ).toBe("0.85");
    expect(
      cellShownScore(
        matrix.rows[0].cells[RUN_B],
        model.metricNames,
        model.metricDefs,
      ),
    ).toBe("0.85");
    expect(model.showCounts.disagree).toBe(1);
    expect(model.rows.map((r) => r.row_id)).toEqual(["score-row-2"]);

    render(
      <MatrixCell
        cell={matrix.rows[0].cells[RUN_A]}
        runLabel="#1"
        rowLabel="S1"
        metricNames={model.metricNames}
        metricDefs={model.metricDefs}
        noPassFail
        dense
      />,
    );
    expect(
      screen.getByRole("gridcell", { name: "#1 S1: quality 0.85" }),
    ).toHaveTextContent("0.85");
  });

  it("compares shown choice labels for score-only choice evaluators", () => {
    const judge = {
      key: METRIC,
      name: "judge",
      kind: "eval",
      output_type: "choice",
      choice_scores: { Pass: 1, Fail: 0 },
    };
    const matrix = scoreOnlyMatrix(
      [
        [1, 0],
        [1, 1],
      ],
      { metricDef: judge },
    );
    const filtered = buildMatrixModel(matrix, {
      runIds: [RUN_A, RUN_B],
      show: "disagree",
    });
    expect(filtered.showCounts.disagree).toBe(1);
    expect(filtered.rows.map((r) => r.row_id)).toEqual(["score-row-1"]);
  });

  it("renders the Results differ chip with the matching count in MatrixToolbar", () => {
    const matrix = scoreOnlyMatrix(pairs);
    const model = buildMatrixModel(matrix, { runIds: [RUN_A, RUN_B] });
    const onShow = vi.fn();
    render(
      <MatrixToolbar
        headerText={model.headerText}
        show={model.show}
        showCounts={model.showCounts}
        onShow={onShow}
        k={model.trials}
      />,
    );
    const chip = screen.getByRole("button", {
      name: "Results differ, 2 tasks",
    });
    expect(chip).toHaveTextContent("Results differ");
    expect(chip).toHaveTextContent("2");
    fireEvent.click(chip);
    expect(onShow).toHaveBeenCalledWith("disagree");
  });
});

describe("pass/fail tasks keep their existing count", () => {
  const RUNS = ["2a", "2b", "2c", "2d", "2e"].map(runId);
  const BASE = runId("2b");

  it("preserves the TS2 fixture differing count and filtered row count", () => {
    const allModel = buildMatrixModel(TS2_MATRIX, {
      runIds: RUNS,
      baselineId: BASE,
    });
    expect(allModel.showCounts).toEqual({
      all: 30,
      disagree: 17,
      flaky: 16,
      nobody: 2,
      everyone: 7,
    });
    const filtered = buildMatrixModel(TS2_MATRIX, {
      runIds: RUNS,
      baselineId: BASE,
      show: "disagree",
    });
    expect(filtered.rows).toHaveLength(17);
  });

  it("does not count a flaky pass/fail task as differing even when its cells also carry differing scores", () => {
    const matrix = {
      rows: [
        {
          row_id: "pf-flaky",
          n: 1,
          label: "T1",
          cells: {
            [RUN_A]: verdictCell([1, 0], {
              [METRIC]: { value: 0.9, status: "assessed", n: 2 },
            }),
            [RUN_B]: verdictCell([1, 1], {
              [METRIC]: { value: 0.25, status: "assessed", n: 2 },
            }),
          },
        },
      ],
      columns: {
        [RUN_A]: { label: "#1", trials: 2, pass_fail_evals: 1 },
        [RUN_B]: { label: "#2", trials: 2, pass_fail_evals: 1 },
      },
      summary: { metrics: [{ key: METRIC, name: "quality", kind: "eval" }] },
    };
    const model = buildMatrixModel(matrix, {
      runIds: [RUN_A, RUN_B],
      show: "disagree",
    });
    expect(model.showCounts).toEqual({
      all: 1,
      disagree: 0,
      flaky: 1,
      nobody: 0,
      everyone: 0,
    });
    expect(model.rows).toHaveLength(0);
  });
});

describe("mixed pass/fail and score-only tasks", () => {
  it("counts both kinds accurately and filters to the matching rows", () => {
    const matrix = {
      rows: [
        {
          row_id: "pf-diff",
          n: 1,
          label: "T1",
          cells: {
            [RUN_A]: verdictCell([1, 1]),
            [RUN_B]: verdictCell([0, 0]),
          },
        },
        {
          row_id: "pf-same",
          n: 2,
          label: "T2",
          cells: {
            [RUN_A]: verdictCell([1, 1]),
            [RUN_B]: verdictCell([1, 1]),
          },
        },
        {
          row_id: "pf-flaky",
          n: 3,
          label: "T3",
          cells: {
            [RUN_A]: verdictCell([1, 0]),
            [RUN_B]: verdictCell([1, 1]),
          },
        },
        {
          row_id: "score-diff",
          n: 4,
          label: "T4",
          cells: {
            [RUN_A]: scoreCell(0.9),
            [RUN_B]: scoreCell(0.25),
          },
        },
        {
          row_id: "score-same",
          n: 5,
          label: "T5",
          cells: {
            [RUN_A]: scoreCell(0.85),
            [RUN_B]: scoreCell(0.85),
          },
        },
      ],
      columns: {
        [RUN_A]: { label: "#1", trials: 2, status: "completed" },
        [RUN_B]: { label: "#2", trials: 2, status: "completed" },
      },
      summary: { metrics: [{ key: METRIC, name: "quality", kind: "eval" }] },
    };

    const allModel = buildMatrixModel(matrix, { runIds: [RUN_A, RUN_B] });
    expect(allModel.showCounts).toEqual({
      all: 5,
      disagree: 2,
      flaky: 1,
      nobody: 0,
      everyone: 1,
    });

    const filtered = buildMatrixModel(matrix, {
      runIds: [RUN_A, RUN_B],
      show: "disagree",
    });
    expect(filtered.showCounts.disagree).toBe(2);
    expect(filtered.rows).toHaveLength(2);
    expect(filtered.rows.map((r) => r.row_id)).toEqual([
      "pf-diff",
      "score-diff",
    ]);
  });
});

describe("Results differ label, tooltip, header definition, and glossary", () => {
  it("explains both pass/fail and score-only rules consistently", () => {
    const opt = SHOW_OPTIONS.find((o) => o.value === "disagree");
    expect(opt.label).toBe("Results differ");
    expect(opt.tooltip).toMatch(/pass\/fail/i);
    expect(opt.tooltip).toMatch(/shown scores differ/i);

    const entry = glossaryEntry(opt.term);
    expect(entry.label).toBe("Results differ");
    expect(entry.short).toMatch(/pass\/fail/i);
    expect(entry.short).toMatch(/shown scores differ/i);

    expect(headerSource).toMatch(/"Results differ"/);
    expect(headerSource).toMatch(/shown scores differ/);
  });
});

describe("Results differ counts only what the cells show", () => {
  const TONE = "44444444-4444-4444-8444-444444444444";
  const withTone = (cell, value) => ({
    ...cell,
    scores: { ...cell.scores, [TONE]: { value, status: "assessed", n: 1 } },
  });

  it("does not count a task whose runs differ only on an eval the cell does not show", () => {
    const matrix = scoreOnlyMatrix([[0.85, 0.85]]);
    // The cell shows its first score (0.85 in both runs); the second eval
    // differs but appears only in the hover card.
    matrix.rows[0].cells[RUN_A] = withTone(matrix.rows[0].cells[RUN_A], 0.9);
    matrix.rows[0].cells[RUN_B] = withTone(matrix.rows[0].cells[RUN_B], 0.3);
    const model = buildMatrixModel(matrix, {
      runIds: [RUN_A, RUN_B],
      show: "disagree",
    });
    expect(model.showCounts.disagree).toBe(0);
  });

  it("keeps a row with an errored try on the pass/fail rule, as its cell shows N/M", () => {
    const matrix = scoreOnlyMatrix([[0.9, 0.25]], {
      passFailEvals: undefined,
    });
    expect(matrix.columns[RUN_A]).not.toHaveProperty("pass_fail_evals");
    matrix.rows[0].cells[RUN_A] = {
      ...matrix.rows[0].cells[RUN_A],
      trials: ["error"],
    };
    matrix.rows[0].cells[RUN_B] = {
      ...matrix.rows[0].cells[RUN_B],
      trials: ["error"],
    };
    const model = buildMatrixModel(matrix, {
      runIds: [RUN_A, RUN_B],
      show: "disagree",
    });
    // Both cells read 0/1, so the table shows no difference.
    expect(model.showCounts.disagree).toBe(0);
  });

});
