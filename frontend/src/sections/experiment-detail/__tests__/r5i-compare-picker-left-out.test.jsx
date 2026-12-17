import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import CompareWrapperView from "../CompareWrapperView";

const { records, configs, readMatrix, summary } = vi.hoisted(() => {
  const configs = [
    { run_id: "r1", label: "#1" },
    { run_id: "r4", label: "#4" },
    { run_id: "r3", label: "#3" },
  ];
  return {
    configs,
    readMatrix: vi.fn(() => ({})),
    summary: vi.fn(() => null),
    records: configs.map((r) => ({
      ...r,
      comparison_group: r.run_id === "r3" ? "B" : "A",
    })),
  };
});

vi.mock("src/api/develop/runs", () => ({
  useDatasetRuns: () => ({ data: { results: records } }),
  usePinBaseline: () => ({}),
  useUnpinBaseline: () => ({}),
}));
vi.mock("src/api/develop/r2", () => ({
  useRunConfigs: () => ({ data: { results: configs } }),
  useMatrix: readMatrix,
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({}),
}));
vi.mock("src/api/develop/analysis", () => ({
  useCandidateRunId: () => "r3",
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/launch/launchSwitch", async (importOriginal) => ({
  ...(await importOriginal()),
  isSurfaceShown: () => false,
}));
vi.mock("src/sections/common/Analysis/workbench/w5Api", () => ({
  hasW5: () => false,
}));
vi.mock("src/sections/common/CompareRuns/MatchByKeyDialog", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Runs/ConfigDiffStrip", () => ({
  default: () => null,
}));
vi.mock("src/sections/develop-detail/Experiment/RunActionConfirmHost", () => ({
  default: () => null,
}));
vi.mock("../ExperimentBar", () => ({ default: () => null }));
vi.mock("../results/RunResultsView", () => ({ default: () => null }));
vi.mock("../ExperimentSummary/Analysis/ExperimentAnalysisView", () => ({
  default: summary,
}));
vi.mock("../matrix/MatrixView", () => ({ default: () => null }));
vi.mock("../paths/PathsView", () => ({ default: () => null }));
vi.mock("../iterate/IterateButton", () => ({ default: () => null }));
vi.mock("../iterate/IterateDock", () => ({ default: () => null }));
vi.mock("../iterate/IterateResultBanner", () => ({ default: () => null }));
vi.mock("../iterate/LineageRibbon", () => ({ default: () => null }));

let lastSearch = "";
function SearchProbe() {
  lastSearch = useLocation().search;
  return null;
}

function mount(tab, cand, runs = "r1,r4,r3", baseline = "r1") {
  const path = `/dashboard/develop/d1/compare/${tab}`;
  const entry = `${path}?runs=${runs}&baseline=${baseline}&cand=${cand}&run=r3`;
  // The URL state merges its writes into window.location (as in the app).
  window.history.replaceState({}, "", entry);
  return render(
    <MemoryRouter initialEntries={[entry]}>
      <Routes>
        <Route
          path={`/dashboard/develop/:dataset/compare/${tab}`}
          element={
            <>
              <CompareWrapperView tab={tab} />
              <SearchProbe />
            </>
          }
        />
      </Routes>
    </MemoryRouter>,
  );
}

const candOfUrl = () => new URLSearchParams(lastSearch).get("cand");

const candidateButton = () => screen.getByTestId("candidate-select");
const candidateOption = (name) =>
  within(screen.getByRole("menu")).queryByRole("menuitem", { name });

afterEach(cleanup);

describe("Compare header candidate picker", () => {
  it("offers only runs the Matrix includes alongside the baseline", () => {
    mount("matrix", "r4");
    fireEvent.click(candidateButton());
    expect(candidateOption(/#4/)).toBeTruthy();
    expect(candidateOption(/#3/)).toBeNull();
  });

  it("falls back to the baseline's group when the URL picks a left-out run", () => {
    mount("matrix", "r3", "r3,r1,r4");
    expect(candidateButton()).toHaveAttribute(
      "aria-label",
      "Candidate #4. Change candidate",
    );
  });

  it("rewrites a cand= naming a left-out run, so the Matrix reads the same", () => {
    mount("matrix", "r3", "r3,r1,r4");
    expect(candOfUrl()).toBe("r4");
    expect(new URLSearchParams(lastSearch).get("runs")).toBe("r3,r1,r4");
  });

  it("repairs a left-out candidate on Data to match its row-aligned read", () => {
    mount("data", "r3");
    expect(candOfUrl()).toBe("r4");
    expect(candidateButton()).toHaveAttribute(
      "aria-label",
      "Candidate #4. Change candidate",
    );
    fireEvent.click(candidateButton());
    expect(candidateOption(/#3/)).toBeNull();
    expect(candidateOption(/#4/)).toBeTruthy();
  });

  it("keeps the URL's candidate on Summary for shared-evaluation results", () => {
    mount("summary", "r3");
    expect(summary.mock.calls.at(-1)[0]).toMatchObject({
      runIds: ["r1", "r3", "r4"],
      baselineId: "r1",
      candidateId: "r3",
    });
    expect(candOfUrl()).toBe("r3");
    expect(candidateButton()).toHaveAttribute(
      "aria-label",
      "Candidate #3. Change candidate",
    );
    fireEvent.click(candidateButton());
    expect(candidateOption(/#3/)).toBeTruthy();
    expect(candidateOption(/#4/)).toBeTruthy();
  });

  it("keeps an explicitly selected Summary baseline with no row-aligned peer", () => {
    mount("summary", "r4", "r3,r1,r4", "r3");
    expect(summary.mock.calls.at(-1)[0]).toMatchObject({
      runIds: ["r3", "r1", "r4"],
      baselineId: "r3",
      candidateId: "r4",
    });
    expect(new URLSearchParams(lastSearch).get("baseline")).toBe("r3");
    expect(candOfUrl()).toBe("r4");
    expect(readMatrix.mock.calls.at(-1)[1]).toMatchObject({ enabled: false });
  });

  it("reads absolute Summary values for all selected runs without a baseline", () => {
    mount("summary", "", "r1,r4,r3", "none");
    expect(summary.mock.calls.at(-1)[0]).toMatchObject({
      runIds: ["r1", "r3", "r4"],
      baselineId: "none",
      candidateId: null,
    });
    expect(new URLSearchParams(lastSearch).get("baseline")).toBe("none");
    expect(screen.queryByTestId("candidate-select")).toBeNull();
    expect(readMatrix.mock.calls.at(-1)[1]).toMatchObject({ enabled: false });
  });
});
