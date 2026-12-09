// Row 24 (r5I): ticking 2 runs of one kind whose evaluators differ (the
// lb-seed shape: #1 scores 2 evaluators, #3 scores 3) and pressing Compare
// opened the Data tab, whose results read refuses runs that can't be lined
// up row by row (409, model_hub results_selection._select_population), so
// the page showed the refusal and an error toast. Compare with no tab named
// now opens the Summary whenever the Data tab could not line the runs up,
// just as it already did for a Matrix that can't line them up.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import axios from "src/utils/axios";
import {
  compareOpeningTab,
  compareSelection,
  compareUrl,
} from "../leaderboardModel";
import SelectionBar from "../SelectionBar";

const run = (n, group, created) => ({
  run_id: `r${n}`,
  label: `#${n}`,
  experiment_id: "e1",
  status: "Completed",
  listed: true,
  created_at: `2026-11-2${created}T10:00:00Z`,
  ...(group === undefined ? {} : { comparison_group: group }),
  dataset_version: { id: "snapshot", number: 1 },
  trials: 1,
  progress: { done: 10, total: 10 },
  success_rate: { passed: 8, total: 10 },
});

// lb-seed: #1 and #2 score two evaluators; #3, #4 and #5 score three.
const R1 = run(1, "two-evals", 1);
const R2 = run(2, "two-evals", 2);
const R3 = run(3, "three-evals", 3);
const R4 = run(4, "three-evals", 4);
const R5 = run(5, "three-evals", 5);
const ALL = [R5, R4, R3, R2, R1];

const tabOf = (url) => url.match(/\/compare\/([^?]+)\?/)[1];

describe("compareOpeningTab: never a tab that refuses the runs", () => {
  it("opens the Summary for 2 runs of one kind whose evaluators differ", () => {
    expect(compareOpeningTab(["r1", "r3"], "r1", [R1, R3])).toBe("summary");
    expect(compareOpeningTab(["r3", "r1"], "r3", [R3, R1])).toBe("summary");
  });

  it("keeps the Data tab for 2 runs of one kind that line up", () => {
    expect(compareOpeningTab(["r3", "r4"], "r3", [R3, R4])).toBe("data");
    expect(compareOpeningTab(["r1", "r2"], "r1", [R1, R2])).toBe("data");
  });

  it("keeps the Data tab when the runs' groups are not known", () => {
    const a = run(1, undefined, 1);
    const b = run(2, undefined, 2);
    expect(compareOpeningTab(["r1", "r2"], "r1", [a, b])).toBe("data");
  });

  it("opens the Summary when a run's plan is unavailable (no group)", () => {
    const lone = run(6, null, 6);
    expect(compareOpeningTab(["r3", "r6"], "r3", [R3, lone])).toBe("summary");
  });

  it("leaves a run with no record to the server", () => {
    expect(compareOpeningTab(["r3", "rx"], "r3", [R3])).toBe("data");
  });
});

describe("compareUrl from a selection", () => {
  it("opens the Summary for #1 and #3", () => {
    expect(
      compareUrl("DS", compareSelection([R1, R3], "r1", { allRuns: ALL })),
    ).toBe(
      "/dashboard/develop/DS/compare/summary?runs=r1,r3&baseline=r1&cand=r3",
    );
  });

  it("opens the Summary for one run against a baseline set up differently", () => {
    const c = compareSelection([R4], "r1", { allRuns: ALL });
    expect(c.runIds).toEqual(["r1", "r4"]);
    expect(tabOf(compareUrl("DS", c))).toBe("summary");
  });

  it("keeps the Data tab for one run against a baseline that lines up", () => {
    const c = compareSelection([R4], "r3", { allRuns: ALL });
    expect(tabOf(compareUrl("DS", c))).toBe("data");
  });

  it("still opens Data for filters or a review", () => {
    expect(
      tabOf(
        compareUrl("DS", {
          ...compareSelection([R1, R3], "r1", { allRuns: ALL }),
          review: "pairwise",
        }),
      ),
    ).toBe("data");
  });
});

describe("Selection bar: Compare 2 runs set up differently", () => {
  let client;
  beforeEach(() => {
    client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    vi.spyOn(axios, "get").mockImplementation(() =>
      Promise.resolve({ data: { result: {} } }),
    );
  });
  afterEach(() => {
    cleanup();
    client.clear();
    vi.restoreAllMocks();
  });

  const bar = (selected, baselineId, navigate) =>
    render(
      <QueryClientProvider client={client}>
        <SelectionBar
          selected={selected}
          allRuns={ALL}
          datasetId="DS"
          baselineId={baselineId}
          navigate={navigate}
          onPin={vi.fn()}
          onRerun={vi.fn()}
          onDelete={vi.fn()}
          onCancel={vi.fn()}
        />
      </QueryClientProvider>,
    );

  it("opens the Summary for #1 and #3", () => {
    const navigate = vi.fn();
    bar([R1, R3], "r1", navigate);
    fireEvent.click(screen.getByRole("button", { name: /Compare 2 runs/ }));
    expect(navigate).toHaveBeenCalledTimes(1);
    expect(tabOf(navigate.mock.calls[0][0])).toBe("summary");
  });

  it("opens the Summary for one run against a baseline set up differently", () => {
    const navigate = vi.fn();
    bar([R4], "r1", navigate);
    fireEvent.click(
      screen.getByRole("button", { name: /Compare with baseline/ }),
    );
    expect(tabOf(navigate.mock.calls[0][0])).toBe("summary");
  });

  it("opens the Data tab for #3 and #4", () => {
    const navigate = vi.fn();
    bar([R3, R4], "r3", navigate);
    fireEvent.click(screen.getByRole("button", { name: /Compare 2 runs/ }));
    expect(tabOf(navigate.mock.calls[0][0])).toBe("data");
  });
});
