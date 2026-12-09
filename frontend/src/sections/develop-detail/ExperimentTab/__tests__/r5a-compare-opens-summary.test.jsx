// Row 24: ticking #1, #3 and #4 (where #1 uses other evaluators than #3 and
// #4, and #1 is the baseline) and pressing "Compare 3 runs" opened Compare
// on the Matrix tab, which can only say the runs can't be lined up: a dead
// end. Compare now opens on Summary when the Matrix would show fewer than 2
// of the runs (the rule the Matrix itself uses, comparableRunIds), and
// keeps the Matrix when the runs line up. A link that names its tab (the
// headline's "Compare these two", "Compare with previous") keeps it, and
// filters or a review still open Data.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import axios from "src/utils/axios";
import { compareSelection, compareUrl } from "../leaderboardModel";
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

// #1 scores two evaluators; #3 and #4 score three.
const R1 = run(1, "two-evals", 1);
const R3 = run(3, "three-evals", 3);
const R4 = run(4, "three-evals", 4);

const tabOf = (url) => url.match(/\/compare\/([^?]+)\?/)[1];
const open = (selected, baselineId) =>
  compareUrl("DS", compareSelection(selected, baselineId));

describe("compareUrl: the tab Compare opens on", () => {
  it("opens Summary when the Matrix can't line up 2 of the runs", () => {
    const url = open([R1, R4, R3], "r1");
    expect(tabOf(url)).toBe("summary");
    expect(url).toBe(
      "/dashboard/develop/DS/compare/summary?runs=r1,r4,r3&baseline=r1&cand=r4",
    );
  });

  it("opens Summary for two runs of one kind set up differently", () => {
    // r5I: the Data tab's results read refuses them (409), so Compare
    // opens the Summary instead (r5i-compare-opens-a-working-tab).
    expect(tabOf(open([R1, R4], "r1"))).toBe("summary");
  });

  it("opens Summary when no run shares a group with another", () => {
    const solo = [run(5, null, 5), run(6, null, 6), run(7, null, 7)];
    expect(tabOf(open(solo, "r5"))).toBe("summary");
  });

  it("keeps the Matrix when at least 2 of the runs line up", () => {
    // The baseline #3 lines up with #4; #1 is left out of the Matrix.
    expect(tabOf(open([R1, R4, R3], "r3"))).toBe("matrix");
    expect(tabOf(open([R3, R4, run(5, "three-evals", 5)], "r3"))).toBe(
      "matrix",
    );
  });

  it("keeps the Matrix when the runs' groups are unknown", () => {
    const legacy = [
      run(1, undefined, 1),
      run(2, undefined, 2),
      run(3, undefined, 3),
    ];
    expect(tabOf(open(legacy, "r1"))).toBe("matrix");
  });

  it("keeps a tab the link names, even the Matrix", () => {
    expect(
      tabOf(
        compareUrl("DS", {
          runIds: ["r1", "r4"],
          baselineId: "r1",
          runs: [R1, R4],
          tab: "matrix",
        }),
      ),
    ).toBe("matrix");
    expect(
      tabOf(
        compareUrl("DS", {
          runIds: ["r1", "r4"],
          baselineId: "r1",
          runs: [R1, R4],
          tab: "data",
        }),
      ),
    ).toBe("data");
  });

  it("still opens Data for a review or filters", () => {
    expect(
      tabOf(
        compareUrl("DS", {
          ...compareSelection([R1, R4], "r1"),
          review: "pairwise",
        }),
      ),
    ).toBe("data");
  });

  it("keeps the old tab for two runs of one kind that line up", () => {
    expect(tabOf(open([R3, R4], "r3"))).toBe("data");
  });
});

describe("Selection bar: comparing three ticked runs", () => {
  let client;
  beforeEach(() => {
    client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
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
          allRuns={[R4, R3, R1]}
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

  it("opens Summary for #1, #4 and #3 with #1 as the baseline", () => {
    const navigate = vi.fn();
    bar([R1, R4, R3], "r1", navigate);
    fireEvent.click(screen.getByRole("button", { name: /Compare 3 runs/ }));
    expect(navigate).toHaveBeenCalledTimes(1);
    const url = navigate.mock.calls[0][0];
    expect(tabOf(url)).toBe("summary");
    expect(url.split("?")[1]).toBe("runs=r1,r3,r4&baseline=r1&cand=r4");
  });

  it("opens the Matrix when the baseline lines up with another ticked run", () => {
    const navigate = vi.fn();
    bar([R1, R4, R3], "r3", navigate);
    fireEvent.click(
      screen.getByRole("button", { name: "Compare 2 of 3 runs C" }),
    );
    const url = navigate.mock.calls[0][0];
    expect(tabOf(url)).toBe("matrix");
    expect(url.split("?")[1]).toBe("runs=r3,r1,r4&baseline=r3&cand=r4");
  });

  const hoverTip = async (name = /Compare 3 runs/) => {
    fireEvent.mouseOver(screen.getByRole("button", { name }).parentElement);
    return (await screen.findByRole("tooltip")).textContent;
  };

  it("names the Summary in its hint when Compare opens Summary", async () => {
    bar([R1, R4, R3], "r1", vi.fn());
    const tip = await hoverTip();
    expect(tip).toMatch(/Summary/);
    expect(tip).not.toMatch(/Matrix/);
  });

  it("names the Matrix in its hint when Compare opens the Matrix", async () => {
    bar([R1, R4, R3], "r3", vi.fn());
    expect(await hoverTip("Compare 2 of 3 runs C")).toMatch(/Matrix/);
  });
});
