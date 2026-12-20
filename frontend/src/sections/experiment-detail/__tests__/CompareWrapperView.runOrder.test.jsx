/* eslint-disable react/prop-types */
// UX8-B colours: on the compare page each run keeps one colour and one place.
// The order is the one the run colours are given in (runColors): the baseline
// first, then the link's `runs=` order. The dataset's run list (newest first)
// is not that order, so the header pickers must not follow it, and the
// Summary takes the page's colour map instead of making its own.
import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { runColorMap } from "src/sections/common/Runs/runColors";

const h = vi.hoisted(() => ({ runs: [], summaryColors: vi.fn() }));
vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: () => {},
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/api/develop/runs", () => ({
  useDatasetRuns: () => ({
    data: { results: h.runs, pinned_run_id: null },
  }),
  usePinBaseline: () => ({ mutate: vi.fn() }),
  useUnpinBaseline: () => ({ mutate: vi.fn() }),
}));
vi.mock("src/api/develop/r2", () => ({
  useMatrix: () => ({ data: undefined }),
  useRunConfigs: () => ({ data: { results: h.runs } }),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({ data: [] }),
}));
vi.mock("src/api/develop/analysis", () => ({
  useCandidateRunId: () => "c",
  useRunAnalysis: () => ({ data: undefined, isLoading: true }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../ExperimentBar", () => ({ default: () => null }));
vi.mock("../results/RunResultsView", () => ({ default: () => null }));
vi.mock("../matrix/MatrixView", () => ({ default: () => null }));
vi.mock("../paths/PathsView", () => ({ default: () => null }));
vi.mock("../iterate/LineageRibbon", () => ({ default: () => null }));
vi.mock("../iterate/IterateButton", () => ({ default: () => null }));
vi.mock("../iterate/IterateDock", () => ({ default: () => null }));
vi.mock("../iterate/IterateResultBanner", () => ({ default: () => null }));
vi.mock("src/sections/develop-detail/Experiment/RunActionConfirmHost", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Runs/ConfigDiffStrip", () => ({
  default: () => null,
}));
// The Summary reports the colour map it is handed.
vi.mock("../ExperimentSummary/Analysis/ExperimentAnalysisView", () => ({
  default: ({ colors }) => {
    h.summaryColors(colors);
    return null;
  },
}));
// A picker row shows its run label and the colour it was given.
vi.mock("src/sections/common/Runs/RunPickerList", async (importOriginal) => ({
  ...(await importOriginal()),
  RunPickerRow: ({ run, color }) => (
    <div data-testid="picker-row" data-colour={color?.solid}>
      {run.label}
    </div>
  ),
}));

import CompareWrapperView from "../CompareWrapperView";

// The dataset lists its runs newest first: #3, #1, #2.
const LIST_ORDER = ["c", "a", "b"];
const LABELS = { a: "#1", b: "#2", c: "#3" };
// The link compares #1, #2, #3 with #2 as the baseline.
const URL_RUNS = ["a", "b", "c"];
const BASELINE = "b";
const COMPARE_ORDER = ["b", "a", "c"];
const pageColors = runColorMap(URL_RUNS, BASELINE);

function mount() {
  return render(
    <MemoryRouter
      initialEntries={[
        `/dashboard/develop/d1/compare/summary?runs=${URL_RUNS.join(",")}&baseline=${BASELINE}&cand=c`,
      ]}
    >
      <Routes>
        <Route
          path="/dashboard/develop/:dataset/compare/summary"
          element={<CompareWrapperView tab="summary" />}
        />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  setLaunchOverrideForTest({ launch: true, experimentsBasic: true });
  h.summaryColors.mockClear();
  h.runs = LIST_ORDER.map((id) => ({
    run_id: id,
    dataset_id: "d1",
    label: LABELS[id],
    name: `Prompt ${id}`,
    status: "Completed",
    config: { kind: "prompt", model: { id } },
  }));
});

afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
});

describe("Compare page run order and colours", () => {
  it("hands the Summary the colour map the header uses", () => {
    mount();
    const colors = h.summaryColors.mock.calls.at(-1)[0];
    expect(colors).toBeTruthy();
    URL_RUNS.forEach((id) => {
      expect(colors[id].solid).toBe(pageColors[id].solid);
    });
  });

  it("lists the runs in the baseline picker baseline first, with the page colours", () => {
    mount();
    fireEvent.click(
      screen.getByRole("button", { name: "Baseline #2. Change baseline" }),
    );
    const rows = screen.getAllByTestId("picker-row");
    expect(rows.map((row) => row.textContent)).toEqual(
      COMPARE_ORDER.map((id) => LABELS[id]),
    );
    rows.forEach((row, i) => {
      expect(row.dataset.colour).toBe(pageColors[COMPARE_ORDER[i]].solid);
    });
  });

  it("lists the candidates in the link order, not the dataset list order", () => {
    mount();
    fireEvent.click(screen.getByTestId("candidate-select"));
    const items = screen
      .getAllByRole("menuitem")
      .filter((item) => /^#\d/.test(item.textContent));
    expect(items.map((item) => item.textContent.slice(0, 2))).toEqual(
      COMPARE_ORDER.filter((id) => id !== BASELINE).map((id) => LABELS[id]),
    );
  });
});
