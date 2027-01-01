// The dataset Summary asked the classification of every run in one request. The
// server takes 8 (ClassificationQuerySerializer), so a dataset with more runs
// got a 400 and lost the whole card, without a word.
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "src/utils/test-utils";

const h = vi.hoisted(() => ({ get: vi.fn(), runs: [] }));

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: h.get },
}));
vi.mock("src/api/develop/runs", () => ({
  useDatasetRuns: () => ({ data: { count: h.runs.length, results: h.runs } }),
}));

import SummaryClassificationCard from "../SummaryClassificationCard";

const DATASET = "fa20d99c-2c03-493a-b46b-e904de42f120";
const TRUTH = "a2eb973e-a784-4d2d-a5ca-2dbcedba1675";
const idOf = (n) =>
  `061d3901-f278-4763-8199-922b7248e1${String(n).padStart(2, "0")}`;
// As results_catalog.list_runs sends them: newest first.
const run = (n, more) => ({
  run_id: idOf(n),
  dataset_id: DATASET,
  ordinal: n,
  label: `#${n}`,
  status: "completed",
  task_kind: "prompt",
  comparison_group: "8cc821",
  ...more,
});
const newestFirst = (count) =>
  Array.from({ length: count }, (_, i) => run(count - i));

const setup = {
  truth_column: TRUTH,
  predicted: "output",
  positive: null,
  label_map: {},
};
const columns = [{ id: TRUTH, name: "expected", data_type: "text" }];
// One run as ClassificationRunSerializer sends it.
const scored = {
  n: 4,
  unparsed: 0,
  correct: 3,
  accuracy: { value: 0.75, ci: { low: 0.301, high: 0.954 } },
  macro_f1: 0.7333,
  classes: [],
  positive: null,
  matrix: {
    labels: ["yes", "no"],
    cells: [{ truth: "yes", predicted: "no", count: 1, row_ids: [idOf(99)] }],
  },
};
const refuse = (statusCode, result) =>
  Promise.reject(Object.assign(new Error(result), { statusCode, result }));

/** The classification read, as the server answers it. */
const answer = (saved, { params }) => {
  if (params.runs.length > 8 * 37)
    return refuse(400, "Ensure this field has no more than 296 characters.");
  const ids = params.runs.split(",");
  const planless = h.runs.filter((r) => r.comparison_group === null);
  if (planless.some((r) => ids.includes(r.run_id)))
    return refuse(409, "Immutable run evidence is incomplete.");
  return Promise.resolve({
    data: {
      status: true,
      result: {
        setup: saved,
        columns,
        runs: saved ? Object.fromEntries(ids.map((id) => [id, scored])) : {},
        truth_labels: saved ? ["no", "yes"] : [],
        predicted_labels: saved ? ["no", "yes"] : [],
      },
    },
  });
};
const asked = () =>
  h.get.mock.calls.map(([, { params }]) => params.runs.split(","));
const shown = () =>
  screen
    .getAllByTestId("classification-card-run")
    .map((row) => row.getAttribute("data-run"));
const summary = () => render(<SummaryClassificationCard datasetId={DATASET} />);

beforeEach(() => {
  h.get.mockReset();
  h.get.mockImplementation((_url, config) => answer(setup, config));
});

describe("Dataset Summary: classification", () => {
  it("shows the newest 8 of 14 runs and says so", async () => {
    h.runs = newestFirst(14);
    summary();

    const card = await screen.findByTestId("classification-card");
    const newest = [14, 13, 12, 11, 10, 9, 8, 7].map(idOf);
    expect(asked()).toEqual([newest]);
    expect(shown()).toEqual(newest);
    expect(within(card).getByText("#14")).toBeInTheDocument();
    expect(card).toHaveTextContent("Newest 8 of 14 runs");
    expect(card).toHaveTextContent("75.0% (30.1–95.4%)");
  });

  it("shows every run of a dataset with 8, and no such line", async () => {
    h.runs = newestFirst(8);
    summary();

    expect(await screen.findByTestId("classification-card")).toBeVisible();
    expect(shown()).toHaveLength(8);
    expect(screen.queryByTestId("classification-newest")).toBeNull();
  });

  it("asks nothing for a run without a recorded plan, which would refuse all", async () => {
    h.runs = [run(3), run(2, { comparison_group: null }), run(1)];
    summary();

    expect(await screen.findByTestId("classification-card")).toBeVisible();
    expect(shown()).toEqual([idOf(3), idOf(1)]);
  });

  it("offers no Explore page: this build has none", async () => {
    h.runs = newestFirst(2);
    summary();

    const card = await screen.findByTestId("classification-card");
    expect(within(card).queryByRole("link")).toBeNull();
  });

  it("stays away while the dataset has no classification setup", async () => {
    h.get.mockImplementation((_url, config) => answer(null, config));
    h.runs = newestFirst(14);
    summary();

    await waitFor(() => expect(h.get).toHaveBeenCalledTimes(1));
    expect(screen.queryByTestId("classification-card")).toBeNull();
  });
});
