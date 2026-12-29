import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  const { http } = await import("./board-http");
  return { ...actual, default: http };
});
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Tags/useTags", () => ({
  useTags: () => ({ data: { tags: [] } }),
}));
vi.mock("../LeaderboardEditor", () => ({ default: () => null }));

import { baseBoard, renderBoard, setViewport } from "./board-test-kit";
import {
  buildLeaderboardCsv,
  escapeCsvCell,
  leaderboardCsvFilename,
} from "../leaderboardExport";
import { canCompareRuns, compareRunsHref } from "../runHref";
import { LEADERBOARD_DOCS_URL } from "../LeaderboardProvenance";

describe("Leaderboard score provenance, CSV export, and 2-run comparison", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    setViewport(1280);
  });

  it("explains score provenance, eligibility, aggregation, and tie handling on board and run drawer with docs link", async () => {
    renderBoard();

    const boardProv = await screen.findByTestId("leaderboard-provenance");
    expect(boardProv).toHaveTextContent(/Completed or PartialCompleted/i);
    expect(boardProv).toHaveTextContent(/pass rate|mean/i);
    expect(boardProv).toHaveTextContent(/competition rank \(1, 1, 3\)/i);
    expect(
      screen.getByTestId("leaderboard-provenance-docs-link"),
    ).toHaveAttribute("href", LEADERBOARD_DOCS_URL);

    const rows = await screen.findAllByTestId("leaderboard-row");
    fireEvent.click(within(rows[0]).getByRole("link", { name: /gpt-4o/i }));

    const drawerProv = await screen.findByTestId(
      "leaderboard-drawer-provenance",
    );
    expect(drawerProv).toHaveTextContent(/Score provenance/i);
    expect(drawerProv).toHaveTextContent(/competition rank \(1, 1, 3\)/i);
    expect(
      screen.getByTestId("leaderboard-drawer-provenance-docs-link"),
    ).toHaveAttribute("href", LEADERBOARD_DOCS_URL);
  });

  it("builds and exports ranked leaderboard CSV with selected metric, ranks, and eligible rows", async () => {
    const csv = buildLeaderboardCsv(baseBoard);
    const lines = csv.split("\n");
    expect(lines).toHaveLength(3);
    expect(lines[0]).toContain("Rank");
    expect(lines[0]).toContain("Selected Metric");
    expect(lines[0]).toContain("Accuracy");
    expect(lines[0]).toContain("Latency");
    expect(lines[1]).toContain("r1");
    expect(lines[1]).toContain("gpt-4o");
    expect(lines[1]).toMatch(/90(\.0)?%/);
    expect(lines[2]).toContain("r2");
    expect(lines[2]).toContain("claude");
    expect(escapeCsvCell("=CMD()")).toBe("'=CMD()");
    expect(leaderboardCsvFilename(baseBoard)).toBe("release-ranked-results.csv");

    const createObjectURL = vi.fn(() => "blob:leaderboard-csv");
    const revokeObjectURL = vi.fn();
    window.URL.createObjectURL = createObjectURL;
    window.URL.revokeObjectURL = revokeObjectURL;

    renderBoard();
    fireEvent.click(await screen.findByTestId("leaderboard-more-actions"));
    const exportItem = await screen.findByTestId("leaderboard-export-csv");
    expect(exportItem).toBeEnabled();
    fireEvent.click(exportItem);

    expect(createObjectURL).toHaveBeenCalledTimes(1);
  });

  it("lets users select two eligible runs on desktop and launch side-by-side comparison with metric context", async () => {
    renderBoard();

    const cb1 = within(
      await screen.findByTestId("leaderboard-select-r1"),
    ).getByRole("checkbox");
    const cb2 = within(screen.getByTestId("leaderboard-select-r2")).getByRole(
      "checkbox",
    );

    fireEvent.click(cb1);
    expect(screen.getByTestId("leaderboard-compare-bar")).toHaveTextContent(
      /select 1 more eligible run/i,
    );

    fireEvent.click(cb2);
    const launch = screen.getByTestId("leaderboard-compare-launch");
    const href = launch.getAttribute("href");
    expect(href).toContain("/dashboard/develop/d/compare/data?");
    expect(href).toContain("runs=r1%2Cr2");
    expect(href).toContain("metric=eval%3Aacc");
  });

  it("supports 2-run side-by-side selection and per-card Compare action on phone layout", async () => {
    setViewport(375);
    renderBoard();

    const cb1 = within(
      await screen.findByTestId("leaderboard-select-r1"),
    ).getByRole("checkbox");
    const cb2 = within(screen.getByTestId("leaderboard-select-r2")).getByRole(
      "checkbox",
    );
    fireEvent.click(cb1);
    fireEvent.click(cb2);

    expect(screen.getByTestId("leaderboard-compare-launch")).toHaveAttribute(
      "href",
      expect.stringContaining("runs=r1%2Cr2"),
    );

    fireEvent.click(screen.getByTestId("leaderboard-compare-row-r1"));
    const target = await screen.findByTestId("leaderboard-compare-target-r1-r2");
    expect(target.getAttribute("href")).toContain("runs=r1%2Cr2");
  });

  it("constructs comparison links for both experiment and dataset leaderboard variants and exposes drawer compare", async () => {
    const expHref = compareRunsHref(
      { run_id: "r1", experiment_id: "exp-9", dataset_id: "ds-1" },
      { run_id: "r2", experiment_id: "exp-9", dataset_id: "ds-1" },
      { metric: "eval:acc", from: "/dashboard/develop/leaderboards/lb-1" },
    );
    expect(expHref).toBe(
      "/dashboard/develop/experiment/exp-9/data?runs=r1%2Cr2&metric=eval%3Aacc&from=%2Fdashboard%2Fdevelop%2Fleaderboards%2Flb-1",
    );

    const dsHref = compareRunsHref(
      { run_id: "r1", experiment_id: "exp-1", dataset_id: "ds-7" },
      { run_id: "r2", experiment_id: null, dataset_id: "ds-7" },
      { metric: "ops:latency", from: "/dashboard/develop/leaderboards/lb-1" },
    );
    expect(dsHref).toBe(
      "/dashboard/develop/ds-7/compare/data?runs=r1%2Cr2&metric=ops%3Alatency&from=%2Fdashboard%2Fdevelop%2Fleaderboards%2Flb-1",
    );

    renderBoard();
    const rows = await screen.findAllByTestId("leaderboard-row");
    fireEvent.click(within(rows[0]).getByRole("link", { name: /gpt-4o/i }));
    const drawerCompareLink = await screen.findByTestId(
      "leaderboard-drawer-compare-link",
    );
    expect(drawerCompareLink.getAttribute("href")).toContain("runs=r1%2Cr2");
    expect(drawerCompareLink.getAttribute("href")).toContain(
      "metric=eval%3Aacc",
    );
  });

  it("prevents mixed-dataset comparison selection, row compare targets, and drawer compare links", async () => {
    const runD1A = { run_id: "r1", experiment_id: "exp-1", dataset_id: "ds-1" };
    const runD2 = { run_id: "r2", experiment_id: "exp-2", dataset_id: "ds-2" };
    const runD1B = { run_id: "r3", experiment_id: null, dataset_id: "ds-1" };

    expect(canCompareRuns(runD1A, runD2)).toBe(false);
    expect(
      compareRunsHref(runD1A, runD2, {
        metric: "eval:acc",
        from: "/dashboard/develop/leaderboards/lb-1",
      }),
    ).toBeNull();
    expect(canCompareRuns(runD1A, runD1B)).toBe(true);
    expect(
      compareRunsHref(runD1A, runD1B, { metric: "eval:acc" }),
    ).toBe("/dashboard/develop/ds-1/compare/data?runs=r1%2Cr3&metric=eval%3Aacc");

    const mixedBoard = {
      ...baseBoard,
      count: 3,
      matched: 3,
      definition: {
        ...baseBoard.definition,
        dataset_ids: ["d1", "d2"],
      },
      datasets: [
        { id: "d1", name: "Alpha" },
        { id: "d2", name: "Beta" },
      ],
      rows: [
        {
          ...baseBoard.rows[0],
          run_id: "r1",
          name: "gpt-4o · alpha-v1",
          experiment_id: "e1",
          dataset_id: "d1",
          dataset: "Alpha",
          rank: 1,
        },
        {
          ...baseBoard.rows[1],
          run_id: "r2",
          name: "claude · beta-v1",
          experiment_id: "e2",
          dataset_id: "d2",
          dataset: "Beta",
          rank: 2,
        },
        {
          ...baseBoard.rows[1],
          run_id: "r3",
          label: "#3",
          name: "gemini · alpha-v2",
          experiment_id: null,
          dataset_id: "d1",
          dataset: "Alpha",
          rank: 3,
        },
      ],
    };

    renderBoard(mixedBoard);

    const cb1 = within(
      await screen.findByTestId("leaderboard-select-r1"),
    ).getByRole("checkbox");
    const cb2 = within(screen.getByTestId("leaderboard-select-r2")).getByRole(
      "checkbox",
    );
    const cb3 = within(screen.getByTestId("leaderboard-select-r3")).getByRole(
      "checkbox",
    );

    // Selecting a d1 run disables the d2 run checkbox while keeping the other d1 run enabled.
    fireEvent.click(cb1);
    expect(cb2).toBeDisabled();
    expect(screen.getByTestId("leaderboard-select-r2")).toHaveAttribute(
      "data-incompatible",
      "true",
    );
    expect(cb3).not.toBeDisabled();
    expect(screen.getByTestId("leaderboard-compare-bar")).toHaveTextContent(
      /from the same dataset/i,
    );

    // Per-row Compare menu for r1 lists only same-dataset peer r3, never d2 run r2.
    fireEvent.click(screen.getByTestId("leaderboard-compare-row-r1"));
    expect(
      await screen.findByTestId("leaderboard-compare-target-r1-r3"),
    ).toHaveAttribute(
      "href",
      expect.stringContaining("/dashboard/develop/d1/compare/data?runs=r1%2Cr3"),
    );
    expect(
      screen.queryByTestId("leaderboard-compare-target-r1-r2"),
    ).not.toBeInTheDocument();
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });

    // Selecting the compatible d1 peer launches a valid d1 comparison URL.
    fireEvent.click(cb3);
    expect(screen.getByTestId("leaderboard-compare-launch")).toHaveAttribute(
      "href",
      expect.stringContaining("/dashboard/develop/d1/compare/data?runs=r1%2Cr3"),
    );

    // Opening the sole d2 run in the drawer shows the same-dataset notice and no broken compare link.
    const rows = await screen.findAllByTestId("leaderboard-row");
    fireEvent.click(within(rows[1]).getByRole("link", { name: /claude/i }));
    expect(
      await screen.findByTestId("leaderboard-drawer-compare-unavailable"),
    ).toHaveTextContent(/same dataset/i);
    expect(
      screen.queryByTestId("leaderboard-drawer-compare-link"),
    ).not.toBeInTheDocument();
  });
});
