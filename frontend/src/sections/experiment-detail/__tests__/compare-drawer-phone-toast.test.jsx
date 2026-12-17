/* eslint-disable react/prop-types */
// On Compare Data at phone widths, the route-scoped heading top lock
// must yield while the ResultDrawer is open (`row=`), so phone toasts are not
// pinned onto the drawer's header and controls. On Compare Summary, the host
// passes the compared runs down to ExperimentAnalysisView so incomplete-evidence
// refusals can name the affected runs.
import React from "react";
import { cleanup, render } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const state = vi.hoisted(() => ({
  runs: [
    { run_id: "r1", label: "#1", name: "Baseline run" },
    { run_id: "r2", label: "#2", name: "Legacy run" },
  ],
  analysisProps: null,
}));

vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: () => {},
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/api/develop/runs", () => ({
  useDatasetRuns: () => ({
    data: { results: state.runs, pinned_run_id: "r1" },
  }),
  usePinBaseline: () => ({ mutate: vi.fn() }),
  useUnpinBaseline: () => ({ mutate: vi.fn() }),
}));
vi.mock("src/api/develop/r2", () => ({
  useMatrix: () => ({ data: undefined }),
  useRunConfigs: () => ({ data: { results: state.runs } }),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({
    data: [{ datasetId: "d1", name: "Example dataset" }],
  }),
}));
vi.mock("src/api/develop/analysis", () => ({
  useCandidateRunId: () => "r2",
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../ExperimentBar", () => ({ default: () => null }));
vi.mock("../results/RunResultsView", () => ({ default: () => null }));
vi.mock("../matrix/MatrixView", () => ({ default: () => null }));
vi.mock("../paths/PathsView", () => ({ default: () => null }));
vi.mock("../ExperimentSummary/Analysis/ExperimentAnalysisView", () => ({
  default: (props) => {
    state.analysisProps = props;
    return <div data-testid="analysis-stub" />;
  },
}));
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
vi.mock("src/sections/common/Datasets/datasetKind", () => ({
  useDatasetKind: () => ({ kind: "dataset" }),
}));

import CompareWrapperView from "../CompareWrapperView";

const rect = (top, bottom, width = 80) => ({
  top,
  bottom,
  width,
  height: bottom - top,
  left: 0,
  right: width,
  x: 0,
  y: top,
});

const phoneToastRules = () =>
  [...document.querySelectorAll("style")]
    .map((style) => style.textContent)
    .filter((text) => text.includes(".fa-toasts-phone"));

function renderCompare(tab, search) {
  return render(
    <MemoryRouter initialEntries={[`/dashboard/develop/d1/compare/${tab}${search}`]}>
      <Routes>
        <Route
          path={`/dashboard/develop/:dataset/compare/${tab}`}
          element={<CompareWrapperView tab={tab} />}
        />
      </Routes>
    </MemoryRouter>,
  );
}

let widthSpy;
let rectSpy;
beforeEach(() => {
  state.analysisProps = null;
  widthSpy = vi.spyOn(window, "innerWidth", "get").mockReturnValue(390);
  rectSpy = vi.spyOn(Element.prototype, "getBoundingClientRect").mockImplementation(
    function boxOf() {
      if (this.parentElement?.getAttribute?.("data-testid") === "compare-heading-row")
        return rect(12, 56);
      if (this.hasAttribute?.("data-compare-heading-title"))
        return rect(12, 56, 160);
      return rect(0, 0, 0);
    },
  );
});

afterEach(() => {
  cleanup();
  widthSpy?.mockRestore();
  rectSpy?.mockRestore();
});

describe("Compare runs phone toast lock and summary run metadata", () => {
  it("suspends the heading phone toast lock while the result drawer is open", () => {
    const closed = renderCompare("data", "?runs=r1,r2&baseline=r1&cand=r2");
    expect(phoneToastRules().join("\n")).toContain("64px");
    closed.unmount();

    renderCompare("data", "?runs=r1,r2&baseline=r1&cand=r2&row=example-1");
    expect(phoneToastRules()).toEqual([]);
  });

  it("passes the compared runs to ExperimentAnalysisView on Summary", () => {
    renderCompare("summary", "?runs=r1,r2&baseline=r1&cand=r2");
    expect(state.analysisProps?.runs).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ run_id: "r1", label: "#1", name: "Baseline run" }),
        expect.objectContaining({ run_id: "r2", label: "#2", name: "Legacy run" }),
      ]),
    );
  });
});
