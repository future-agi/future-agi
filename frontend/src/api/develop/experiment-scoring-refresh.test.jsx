import { renderHook } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({ invalidateQueries: vi.fn() }));
vi.mock("@tanstack/react-query", async (original) => ({
  ...(await original()),
  useQueryClient: () => h,
}));

import { useScoringResultsRefresh } from "./experiment-scoring-refresh";

const RESULTS = ["develop", "run-results", "ds"];
const read = (status, dataUpdatedAt, runStatus = "Completed") => ({
  data: { dataset_id: "ds", status, runs: [{ status: runStatus }] },
  dataUpdatedAt,
});
const follow = (first, id = "exp") =>
  renderHook(
    ({ id: experimentId, detail }) =>
      useScoringResultsRefresh(experimentId, detail),
    {
      initialProps: { id, detail: first },
    },
  );
const keys = () => h.invalidateQueries.mock.calls.map(([f]) => f.queryKey);

beforeEach(() => h.invalidateQueries.mockReset());

it("reads nothing again for an experiment that is not scoring", () => {
  const { rerender } = follow(read("Completed", 1));
  rerender({ id: "exp", detail: read("Completed", 2) });
  expect(h.invalidateQueries).not.toHaveBeenCalled();
});

it("reads the results on every status read while scoring, once more at the end", () => {
  const { rerender } = follow(read("Running", 1));
  rerender({ id: "exp", detail: read("Running", 2) });
  expect(keys()).toEqual([RESULTS, RESULTS]);
  // A slow read is left to land, and a refused one is not repeated.
  const [filters, options] = h.invalidateQueries.mock.calls[0];
  expect(options).toEqual({ cancelRefetch: false });
  expect(filters.predicate({ state: { status: "error" } })).toBe(false);
  expect(filters.predicate({ state: { status: "success" } })).toBe(true);

  h.invalidateQueries.mockReset();
  rerender({ id: "exp", detail: read("Completed", 3) });
  expect(keys()).toEqual([
    RESULTS,
    ["develop", "dataset-runs", "ds"],
    ["develop", "analysis", "ds"],
    ["experiment", "user-eval-list"],
    ["experiment-list"],
  ]);

  h.invalidateQueries.mockReset();
  rerender({ id: "exp", detail: read("Completed", 4) });
  expect(h.invalidateQueries).not.toHaveBeenCalled();
});

it("leaves the reads of active runs to their own polling", () => {
  follow(read("Running", 1, "Running"));
  expect(h.invalidateQueries).not.toHaveBeenCalled();
});

it("does not take another experiment's end for this one's", () => {
  const { rerender } = follow(read("Running", 1));
  h.invalidateQueries.mockReset();
  rerender({ id: "other", detail: read("Completed", 2) });
  expect(h.invalidateQueries).not.toHaveBeenCalled();
});
