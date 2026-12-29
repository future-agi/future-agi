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
  rowNumberOf,
  scoreCell,
  valueText,
} from "../uploadedRunResultsModel";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn() },
}));

const DATASET = "11111111-1111-4111-8111-111111111111";
const RUN = "22222222-2222-4222-8222-222222222222";
const METRIC = { key: "eval:one_line", name: "One line", type: "eval" };
const row = (n, cell) => ({
  example_id: `ex-${n}`,
  row_label: String(n),
  inputs: { values: { "c-q": `question ${n}`, gone: "old" } },
  results: { [RUN]: cell },
  // The dataset's own order: row 1 of the results is row 8 of the dataset.
  metadata: { order: n + 6 },
});
const page = (rows, extra = {}) => ({
  data: {
    status: true,
    result: {
      rows,
      summary: { metrics: [METRIC, { key: "ops:cost", type: "system" }] },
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
            scores: {
              [METRIC.key]: { value: 1, passed: true, explanation: "One line" },
            },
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
