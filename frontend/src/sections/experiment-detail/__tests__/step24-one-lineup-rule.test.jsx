/* eslint-disable react/prop-types */
// Step 24: ONE row-alignment rule on Compare runs. The page compares the
// runs that line up with the chosen baseline (R1 `comparison_group`);
// Summary, Matrix and Data read exactly those runs, the candidate is one of
// them, and the runs left out are named once, in the same line, above
// every tab. The Summary never compares a run the Matrix and Data leave out.
import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useNavigationType,
} from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import {
  compareLabel,
  compareUrl,
} from "src/sections/develop-detail/ExperimentTab/leaderboardModel";
import { selectionCompare } from "src/sections/develop-detail/ExperimentTab/selectionCompare";

const h = vi.hoisted(() => ({ runs: [], props: {}, loading: false }));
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
  useRunConfigs: () => ({
    data: { results: h.loading ? [] : h.runs },
    isLoading: h.loading,
  }),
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
vi.mock("../results/RunResultsView", () => ({
  default: (p) => {
    h.props.data = p;
    return null;
  },
}));
vi.mock("../matrix/MatrixView", () => ({
  default: (p) => {
    h.props.matrix = p;
    return null;
  },
}));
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
vi.mock("../ExperimentSummary/Analysis/ExperimentAnalysisView", () => ({
  default: (p) => {
    h.props.summary = p;
    return null;
  },
}));

import CompareWrapperView from "../CompareWrapperView";

const LABELS = { a: "#1", b: "#2", c: "#3" };
// #1 and #2 share a dataset version, trials and evaluators; #3 ran on
// dataset v3.
const GROUPS = { a: "g1", b: "g1", c: "g2" };
const VERSIONS = { a: 2, b: 2, c: 3 };

function RouteProbe() {
  const { search } = useLocation();
  const action = useNavigationType();
  return (
    <output data-testid="route" data-action={action}>
      {search}
    </output>
  );
}

function mount(tab, query = "?runs=a,b,c&baseline=b&cand=c") {
  return render(
    <MemoryRouter
      initialEntries={[`/dashboard/develop/d1/compare/${tab}${query}`]}
    >
      <Routes>
        <Route
          path="/dashboard/develop/:dataset/compare/:tab"
          element={
            <>
              <CompareWrapperView tab={tab} />
              <RouteProbe />
            </>
          }
        />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  setLaunchOverrideForTest({ launch: true, experimentsBasic: true });
  h.props = {};
  h.loading = false;
  h.runs = ["a", "b", "c"].map((id) => ({
    run_id: id,
    dataset_id: "d1",
    label: LABELS[id],
    name: `Prompt ${id}`,
    status: "Completed",
    comparison_group: GROUPS[id],
    dataset_version: { number: VERSIONS[id] },
    trials: 1,
    config: { kind: "prompt", model: { id } },
  }));
});

afterEach(() => {
  cleanup();
  setLaunchOverrideForTest(null);
});

const NOTICE =
  "Summary, Matrix and Data compare baseline #2 and candidate #1, the runs that line up with the baseline row by row. Run #3 is left out: it ran on dataset v3 and the baseline on v2.";

describe("one row-alignment rule on every Compare runs tab", () => {
  it("hands Summary, Matrix and Data the same runs: the ones that line up with the baseline", () => {
    const query = "?runs=a,b,c&baseline=b&cand=a";
    mount("summary", query);
    expect([...h.props.summary.runIds].sort()).toEqual(["a", "b"]);
    cleanup();
    mount("matrix", query);
    expect([...h.props.matrix.runIds].sort()).toEqual(["a", "b"]);
    cleanup();
    mount("data", query);
    expect([...h.props.data.runIds].sort()).toEqual(["a", "b"]);
  });

  it("shows the same one line above every tab", () => {
    const query = "?runs=a,b,c&baseline=b&cand=a";
    ["summary", "matrix", "data"].forEach((tab) => {
      mount(tab, query);
      expect(screen.getByTestId("compare-lineup-notice")).toHaveTextContent(
        NOTICE,
      );
      expect(screen.getAllByTestId("compare-lineup-notice")).toHaveLength(1);
      cleanup();
    });
  });

  it("offers Remove for the run left out", () => {
    mount("summary", "?runs=a,b,c&baseline=b&cand=a");
    expect(
      screen.getByRole("button", { name: "Remove #3 from comparison" }),
    ).toBeTruthy();
  });

  it("keeps an explicitly linked cross-group Summary pair and all its runs", () => {
    mount("summary");
    expect({
      baselineId: h.props.summary.baselineId,
      candidateId: h.props.summary.candidateId,
      runIds: [...h.props.summary.runIds].sort(),
    }).toEqual({
      baselineId: "b",
      candidateId: "c",
      runIds: ["a", "b", "c"],
    });
  });

  it("names the compared counts in the header", () => {
    mount("matrix");
    expect(screen.getByText(/2 of 3 runs compared/)).toBeTruthy();
  });

  it("makes the candidate one of the runs compared, never a run left out", () => {
    mount("summary", "?runs=a,b,c&baseline=b");
    expect(h.props.summary.candidateId).toBe("a");
    cleanup();
    mount("matrix");
    expect(
      screen.getByRole("button", { name: "Candidate #1. Change candidate" }),
    ).toBeInTheDocument();
  });

  it("holds the Summary until the runs' set-ups are read", () => {
    h.loading = true;
    mount("summary");
    expect(h.props.summary.held).toBe(true);
  });

  const setLegacyRuns = () => {
    h.runs = h.runs.map((r, i) => ({
      ...r,
      label: ["#1", "#3", "#4"][i],
      comparison_group: i === 0 ? "g1" : "g2",
      dataset_version: { number: i === 0 ? 2 : 3 },
    }));
  };

  it("opens the same pair, count and left-out run that the run list promises", () => {
    setLegacyRuns();
    const promise = selectionCompare(h.runs, { allRuns: h.runs });
    expect(compareLabel(promise, h.runs.length)).toBe("Compare 2 of 3 runs");
    expect(promise.reason).toContain("#1 is left out");
    const query = compareUrl("d1", promise).split("?")[1];
    mount("matrix", `?${query}`);
    expect(screen.getByText(/^\d runs$|runs compared/)).toHaveTextContent(
      "2 of 3 runs compared",
    );
    expect(h.props.matrix).toMatchObject({
      baselineId: promise.baselineId,
      runIds: promise.runIds,
    });
    expect(
      screen.getByRole("button", { name: "Remove #1 from comparison" }),
    ).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Candidate #4. Change candidate" }),
    ).toBeVisible();
  });

  it("lands an old link on Baseline #3 and Candidate #4 and replaces its URL", () => {
    setLegacyRuns();
    mount("matrix", "?runs=a,b,c&baseline=a&cand=a&show=differ");
    expect(screen.getByText(/runs compared/)).toHaveTextContent(
      "2 of 3 runs compared",
    );
    expect(
      screen.getByRole("button", { name: "Baseline #3. Change baseline" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Candidate #4. Change candidate" }),
    ).toBeInTheDocument();
    expect(h.props.matrix).toMatchObject({
      runIds: ["b", "c"],
      baselineId: "b",
    });
    const route = screen.getByTestId("route");
    const resolved = new URLSearchParams(route.textContent);
    expect(route).toHaveAttribute("data-action", "REPLACE");
    expect(Object.fromEntries(resolved)).toMatchObject({
      runs: "a,b,c",
      baseline: "b",
      cand: "c",
      show: "differ",
    });
  });

  it("disables a baseline with no matching linked run and explains why", () => {
    setLegacyRuns();
    mount("matrix", "?runs=a,b,c&baseline=b&cand=c");
    fireEvent.click(
      screen.getByRole("button", { name: "Baseline #3. Change baseline" }),
    );
    expect(screen.getByRole("button", { name: /^#1\b/ })).toBeDisabled();
    expect(
      screen.getByText("Unavailable runs don't line up with another run here."),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: /^#4\b/ })).toBeEnabled();
  });

  it("regroups to a smaller pair without dropping the original linked runs", () => {
    h.runs.push(
      { ...h.runs[2], run_id: "d", label: "#4" },
      { ...h.runs[0], run_id: "e", label: "#5" },
    );
    mount("matrix", "?runs=a,b,c,d,e&baseline=a&cand=b");
    expect(screen.getByText(/3 of 5 runs compared/)).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "Compare #3 and #4 instead" }),
    );
    expect(screen.getByText(/2 of 5 runs compared/)).toBeInTheDocument();
    expect(h.props.matrix).toMatchObject({
      runIds: ["c", "d"],
      baselineId: "c",
    });
    expect(
      screen.getByRole("button", { name: "Candidate #4. Change candidate" }),
    ).toBeInTheDocument();
  });

  it("says nothing when every run lines up", () => {
    h.runs = h.runs.map((r) => ({ ...r, comparison_group: "g1" }));
    mount("summary");
    expect(screen.queryByTestId("compare-lineup-notice")).toBeNull();
    expect([...h.props.summary.runIds].sort()).toEqual(["a", "b", "c"]);
    expect(h.props.summary.candidateId).toBe("c");
  });
});
