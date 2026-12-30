// The page an uploaded run's `app_url` opens (`?tab=experiments&run=<id>`)
// showed a traces panel only: a run sent with outputs and scores read as empty.
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import UploadedRunResults from "../UploadedRunResults";
import {
  errorText,
  inputColumnsOf,
  inputValue,
  rowNumberOf,
  scoreCell,
  scoredMetricsOf,
  valueText,
} from "../uploadedRunResultsModel";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn() },
}));

const DATASET = "11111111-1111-4111-8111-111111111111";
const RUN = "22222222-2222-4222-8222-222222222222";
// As results_catalog.metric_definitions answers: `type` is the output type.
const METRIC = {
  key: "33333333-3333-4333-8333-333333333333",
  name: "One line",
  type: "pass_fail",
  kind: "eval",
  output_type: "pass_fail",
};
// As results_grid.result_cell answers: a verdict per try, none on the cell.
const scored = (value, trials) => ({
  value,
  trials,
  n: trials.length,
  status: "assessed",
  rule: "assessed_trial_mean",
});
const row = (n, cell) => ({
  example_id: `ex-${n}`,
  row_label: String(n),
  inputs: { question: `question ${n}` },
  results: { [RUN]: cell },
  // The dataset's own order: row 1 of the results is row 8 of the dataset.
  metadata: { order: n + 6 },
});
const page = (rows, extra = {}) => ({
  data: {
    status: true,
    result: {
      rows,
      summary: { metrics: [METRIC], system_metrics: [] },
      pagination: { total: rows.length, has_more: false, ...extra },
    },
  },
});
const table = {
  data: { result: { column_config: [{ id: "c-q", name: "question" }] } },
};
const ERRORS = {
  data: {
    status: true,
    result: { items: [{ example_id: "ex-2", error: { message: "boom" } }] },
  },
};
const serve = (read) =>
  axios.get.mockImplementation((url, config) => {
    if (url === endpoints.develop.datasetRuns.results(DATASET))
      return read(config.params);
    if (url === endpoints.develop.experimentRuns.items(RUN))
      return Promise.resolve(ERRORS);
    return Promise.resolve(table);
  });
const show = () =>
  render(<UploadedRunResults datasetId={DATASET} runId={RUN} />);

describe("an uploaded run's results", () => {
  beforeEach(() => vi.clearAllMocks());

  it("shows each row's input, output, score and error", async () => {
    serve(() =>
      Promise.resolve(
        page([
          row(1, {
            status: "completed",
            output: { text: "answer one" },
            latency_ms: 101.4,
            scores: { [METRIC.key]: scored(1, [true]) },
          }),
          // As the server answers a failed row: no message here.
          row(2, { status: "error", error: null, scores: {} }),
        ]),
      ),
    );
    show();
    const [first, second] = await screen.findAllByTestId("uploaded-run-row");
    await screen.findByRole("columnheader", { name: "question" });
    expect(
      screen.getAllByRole("columnheader").map((th) => th.textContent),
    ).toEqual(["Row", "question", "Output", "One line", "Status", "Time"]);
    expect(first).toHaveTextContent("8question 1answer onePassCompleted101 ms");
    await waitFor(() =>
      expect(second).toHaveTextContent("9question 2boomNot scoredError–"),
    );
    expect(screen.getByText("Rows 1–2 of 2")).toBeVisible();
    expect(axios.get).toHaveBeenCalledWith(
      endpoints.develop.datasetRuns.results(DATASET),
      expect.objectContaining({
        params: { runs: RUN, baseline: "none", page: 0, page_size: 25 },
      }),
    );
  });

  it("pages through a long run", async () => {
    serve(({ page: n }) =>
      Promise.resolve(
        page([row(n * 25 + 1, { status: "completed", output: `out ${n}` })], {
          total: 26,
          has_more: n === 0,
        }),
      ),
    );
    show();
    expect(await screen.findByText("out 0")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Next rows" }));
    expect(await screen.findByText("out 1")).toBeVisible();
    expect(screen.getByText("Rows 26–26 of 26")).toBeVisible();
    expect(screen.getByRole("button", { name: "Next rows" })).toBeDisabled();
  });

  it("says a failed read failed, and reads again", async () => {
    let down = true;
    serve(() =>
      down ? Promise.reject(new Error("down")) : Promise.resolve(page([])),
    );
    show();
    const alert = await screen.findByTestId(
      "uploaded-run-results-error",
      {},
      { timeout: 5000 },
    );
    down = false;
    fireEvent.click(within(alert).getByRole("button", { name: "Try again" }));
    await waitFor(() =>
      expect(
        screen.getByText("This run has no uploaded results yet."),
      ).toBeVisible(),
    );
  });

  it("shows every evaluation, whatever its output type", () => {
    const metrics = ["pass_fail", "percentage", "deterministic", null].map(
      (type, i) => ({ key: `m${i}`, type, kind: "eval" }),
    );
    const cost = { key: "ops:cost", type: "system" };
    expect(scoredMetricsOf({ metrics: [...metrics, cost] })).toEqual(metrics);
    expect(scoredMetricsOf(undefined)).toEqual([]);
  });

  it("finds inputs by column name, and by id where the row keeps ids", () => {
    const id = "44444444-4444-4444-8444-444444444444";
    const columns = [
      { id: "c-a", name: "answer" },
      { id: "c-q", name: "question" },
      { id: "c-q2", name: "question" },
      { id: "c-x", name: "unused" },
    ];
    const rows = [
      { inputs: { question: "q", "question (c-q2)": "q2", old: "o", [id]: 1 } },
      { inputs: { values: { "c-a": "a", "c-q": "by id", [id]: 1 } } },
    ];
    const found = inputColumnsOf(rows, columns);
    expect(found.map((c) => c.name)).toEqual([
      "answer",
      "question",
      "question",
      "old",
    ]);
    expect(rows.map((r) => found.map((c) => inputValue(r, c)))).toEqual([
      [undefined, "q", "q2", "o"],
      ["a", "by id", undefined, undefined],
    ]);
    // The dataset's columns are still loading: the names are in the rows.
    expect(
      inputColumnsOf([{ inputs: { question: "q" } }]).map((c) => c.name),
    ).toEqual(["question"]);
  });

  it("reads a verdict from the tries", () => {
    expect(scoreCell(scored(0, [false]))).toMatchObject({
      label: "Fail",
      role: "danger",
    });
    expect(scoreCell(scored(0.5, [true, false]))).toMatchObject({
      label: "1 of 2 passed",
      role: "warning",
    });
    expect(scoreCell(scored(0.9, [null]))).toMatchObject({
      label: "0.90",
      role: null,
    });
    expect(
      scoreCell({ value: null, trials: [null], status: "not_assessed" }),
    ).toMatchObject({ label: "Not scored" });
  });

  it("reads values as they were uploaded", () => {
    expect(valueText({ text: "a" })).toBe("a");
    expect(valueText({ a: 1, b: 2 })).toBe('{"a":1,"b":2}');
    expect(valueText(null)).toBe("");
    expect(errorText({ message: "boom", code: 1 })).toBe("boom");
    expect(errorText(null)).toBe("");
    expect(rowNumberOf({ metadata: { order: 0 }, row_label: "4" })).toBe(1);
    expect(rowNumberOf({ row_label: "4" })).toBe("4");
    expect(scoreCell({ value: 0.456, passed: false })).toMatchObject({
      label: "Fail · 0.46",
      role: "danger",
    });
    expect(scoreCell({ value: 0.9 })).toMatchObject({ label: "0.90" });
  });
});
