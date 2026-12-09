/* eslint-disable react/prop-types */
// UX9-24: one run, one colour and one place on the compare page at every
// width. The leaderboard writes `runs=` in the order the runs were ticked
// (the grid at 1440 px) or listed (the phone cards at 390 px), so the same
// five runs can arrive as #1,#2,#4,#3,#5 or #3,#1,#5,#2,#4. The page lists
// and colours them oldest first whatever that order.
import React from "react";
import { cleanup, render } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";

const h = vi.hoisted(() => ({
  runs: [],
  summaryColors: vi.fn(),
  dataRunIds: vi.fn(),
}));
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
// The Data tab reports the runs it is handed.
vi.mock("../results/RunResultsView", () => ({
  default: ({ runIds }) => {
    h.dataRunIds(runIds);
    return null;
  },
}));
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

const IDS = ["r1", "r2", "r3", "r4", "r5"];
// The same five runs, as the grid (1440) and the phone cards (390) send them.
const WIDE_LINK = ["r1", "r2", "r4", "r3", "r5"];
const PHONE_LINK = ["r3", "r1", "r5", "r2", "r4"];

function summaryColoursFor(link) {
  h.summaryColors.mockClear();
  const view = render(
    <MemoryRouter
      initialEntries={[
        `/dashboard/develop/d1/compare/summary?runs=${link.join(",")}&baseline=r1&cand=r5`,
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
  const colors = h.summaryColors.mock.calls.at(-1)[0];
  view.unmount();
  return Object.fromEntries(
    IDS.map((id) => [id, { solid: colors[id].solid, index: colors[id].index }]),
  );
}

beforeEach(() => {
  setLaunchOverrideForTest({ launch: true, experimentsBasic: true });
  // The dataset lists its runs newest first.
  h.runs = [...IDS].reverse().map((id) => ({
    run_id: id,
    dataset_id: "d1",
    label: `#${id.slice(1)}`,
    name: `gpt-4o run ${id}`,
    status: "Completed",
    created_at: `2026-11-0${id.slice(1)}T10:00:00Z`,
    config: { kind: "prompt", model: { id: "gpt-4o" } },
  }));
});

afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
});

describe("Compare page keeps one run colour and order at every width", () => {
  it("gives #3 and #4 the same colour and place from the 1440 and the 390 link", () => {
    const wide = summaryColoursFor(WIDE_LINK);
    const phone = summaryColoursFor(PHONE_LINK);
    expect(phone).toEqual(wide);
    // Baseline #1 first, then the others oldest first.
    expect(IDS.map((id) => wide[id].index)).toEqual([0, 1, 2, 3, 4]);
  });

  it("keeps the link's baseline first, so a link from the leaderboard is read as written", () => {
    // The selection bar writes the baseline (#4) first, then oldest first.
    render(
      <MemoryRouter
        initialEntries={[
          "/dashboard/develop/d1/compare/data?runs=r4,r1,r2,r3,r5&baseline=r4",
        ]}
      >
        <Routes>
          <Route
            path="/dashboard/develop/:dataset/compare/data"
            element={<CompareWrapperView tab="data" />}
          />
        </Routes>
      </MemoryRouter>,
    );
    expect(h.dataRunIds.mock.calls.at(-1)[0]).toEqual([
      "r4",
      "r1",
      "r2",
      "r3",
      "r5",
    ]);
  });
});
