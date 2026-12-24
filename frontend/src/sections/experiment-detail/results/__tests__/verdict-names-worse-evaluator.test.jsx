// The Data page's sentence counts the rows that got worse over every Pass/fail
// evaluation, so it names the evaluation those rows are on, not the one shown
// first ("worse on Judge 3" while Judge passed every row), or none. It never
// stands without the names of its two runs.
import React from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import ResultsVerdict from "../ResultsVerdict";
import { populationLine } from "../populationLine";
import {
  PLAIN,
  POLITE,
  RUNS,
  matrixOf,
} from "../../matrix/__tests__/unscoredRuns.fixture";

const h = vi.hoisted(() => ({ matrix: null, runs: undefined }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/api/develop/r2", async (importOriginal) => ({
  ...(await importOriginal()),
  useMatrix: (_params, { enabled }) => (enabled ? { data: h.matrix } : {}),
  useRunConfigs: () => ({ data: h.runs }),
}));
vi.mock("src/sections/common/Datasets/datasetKind", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetKind: () => ({ kind: "rows" }),
}));
vi.mock("../../paths/usePagePair", () => ({ default: () => ({}) }));

const onLead = vi.fn();
const page = () => (
  <MemoryRouter
    initialEntries={[`/dashboard/develop/experiment/exp-1/data?cand=${POLITE}`]}
  >
    <ResultsVerdict
      datasetId="ds-1"
      experimentId="exp-1"
      mode="experiment"
      runIds={[PLAIN, POLITE]}
      baselineId={PLAIN}
      // The evaluation the page shows first.
      primaryName="Judge"
      onLead={onLead}
    />
  </MemoryRouter>
);
const renderVerdict = (matrix, { runListLoaded = true } = {}) => {
  h.matrix = matrix;
  h.runs = runListLoaded ? { results: RUNS } : undefined;
  return render(page());
};
const sentence = () => screen.getByTestId("results-verdict").textContent;
const lead = () => onLead.mock.calls[onLead.mock.calls.length - 1][0];

afterEach(() => {
  cleanup();
  onLead.mockReset();
});

describe("the evaluator the worse rows are on", () => {
  it("names Short answer for the rows only Short answer failed", () => {
    renderVerdict(matrixOf());
    expect(sentence()).toMatch(
      /#11 Polite bot trails baseline #12: −75\.0 pts success/,
    );
    expect(sentence()).toMatch(/worse on Short answer 3/);
    expect(sentence()).not.toMatch(/Judge/);
    expect(lead()).toMatchObject({ worse: 3, worseOn: "Short answer" });
  });

  it("names both when the rows are on two evaluators", () => {
    renderVerdict(
      matrixOf({
        [POLITE]: [
          [0, 1],
          [1, 0],
          [1, 0],
          [1, 0],
        ],
      }),
    );
    expect(sentence()).toMatch(/worse on Judge or Short answer 3/);
  });

  it("names none for rows the agent errored on", () => {
    const matrix = matrixOf();
    matrix.rows.forEach((row) => {
      row.cells[POLITE] = {
        ...row.cells[POLITE],
        trials: ["error"],
        failed_evals: [[]],
        passed_evals: [[]],
        scores: {},
      };
    });
    renderVerdict(matrix);
    expect(sentence()).toMatch(/ · worse 3/);
    expect(sentence()).not.toMatch(/worse on/);
    expect(lead()).toMatchObject({ worse: 3, worseOn: null });
  });
});

describe("the footer's count of the rows compared", () => {
  const row3 = (score) =>
    matrixOf({
      [POLITE]: [
        [1, 0],
        [1, 0],
        [score, score],
        [1, 0],
      ],
    });

  it("says the sentence's words when a row left out ran and has no score", () => {
    renderVerdict(row3(null));
    expect(sentence()).toMatch(/across 3 rows with scores in both runs/);
    expect(populationLine({ lead: lead() })).toBe(
      "3 rows with scores in both runs",
    );
  });

  it("keeps both ran for a row that never ran, and follows it once it ran", () => {
    const matrix = matrixOf();
    delete matrix.rows[2].cells[POLITE];
    const view = renderVerdict(matrix);
    expect(sentence()).toMatch(/across 3 rows both ran/);
    expect(populationLine({ lead: lead() })).toBe("3 rows both ran");
    h.matrix = row3(null);
    view.rerender(page());
    expect(populationLine({ lead: lead() })).toBe(
      "3 rows with scores in both runs",
    );
  });
});

describe("the names of the two runs", () => {
  it("come with the matrix read, before the run list", () => {
    renderVerdict(matrixOf(), { runListLoaded: false });
    expect(sentence()).toMatch(/#11 Polite bot trails baseline #12: /);
    expect(sentence()).toMatch(
      /Don't ship Polite bot \(#11\) yet: .* which Plain bot \(#12\) passes\./,
    );
  });

  it("no sentence stands while they are not known", () => {
    renderVerdict(matrixOf({}, { runs: [] }), { runListLoaded: false });
    expect(screen.queryByTestId("results-verdict")).toBeNull();
    expect(document.body.textContent).not.toMatch(/trails|Don't ship/);
  });
});
