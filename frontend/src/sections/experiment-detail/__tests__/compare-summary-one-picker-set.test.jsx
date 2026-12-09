/* eslint-disable react/prop-types */
// UX8-B pickers: the compare Summary showed the run pair three times (the
// header Baseline and Candidate menus, the clickable run names in the What
// changed line and the Runs compared selects). The What changed line names
// the pair as plain text and the header menus appear once, at desktop and
// phone widths; they keep the pinned dataset baseline, pin and unpin, the
// runs of this view only (restrictTo) and the URL (baseline=, cand=). On the
// Summary the Baseline menu also offers None. The Summary keeps its Runs
// compared selects (the page's pinned behaviour, see
// ome146-compare-entry.test.jsx), and with no baseline they are the only
// Baseline menu. The Data and Matrix tabs keep their header menus and
// clickable run names.
import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { BrowserRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";

const h = vi.hoisted(() => ({
  runs: [],
  pinned: "a",
  analysis: null,
}));
vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: () => {},
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/api/develop/runs", () => ({
  useDatasetRuns: () => ({
    data: { results: h.runs, pinned_run_id: h.pinned },
  }),
  usePinBaseline: () => ({ mutate: vi.fn() }),
  useUnpinBaseline: () => ({ mutate: vi.fn() }),
}));
vi.mock("src/api/develop/r2", () => ({
  useMatrix: () => ({ data: undefined }),
  useRunConfigs: () => ({ data: { results: h.runs } }),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({
    data: [{ datasetId: "d1", name: "Example dataset" }],
  }),
}));
vi.mock("src/api/develop/analysis", () => ({
  useCandidateRunId: () => "b",
  useRunAnalysis: () => ({
    data: h.analysis,
    isLoading: false,
    isFetching: false,
    isError: false,
    error: null,
    refetch: vi.fn(),
  }),
}));
vi.mock("src/api/develop/experiment-stats", () => ({
  useExperimentStats: () => ({ data: undefined, isPending: true }),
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
vi.mock("src/sections/common/Runs/ConfigDiffDetail", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Runs/configDiff", async (importOriginal) => ({
  ...(await importOriginal()),
  configDiff: () => [{ axis: "model", label: "Model A → B", text: "A → B" }],
  configDiffSentence: () => "Changed model",
}));
vi.mock("src/sections/common/Runs/isolate", () => ({
  isolateOptions: () => ({ options: [] }),
}));

import CompareWrapperView from "../CompareWrapperView";

const available = { state: "available", reason: null };
const unavailable = { state: "unavailable", reason: "Not compared here." };

const analysisRun = (run) => ({
  run_id: run.run_id,
  dataset_id: "d1",
  dataset_version_id: "v1",
  experiment_id: null,
  label: run.label,
  name: run.name,
  status: "completed",
  task_kind: "prompt",
  planned_trials: 1,
  recorded_trials: 1,
  missing_trials: 0,
});

function analysisOf(runs, baselineId, candidateId) {
  return {
    dataset_id: "d1",
    running: false,
    runs: runs.map(analysisRun),
    baseline_run_id: baselineId,
    baseline_label: runs.find((r) => r.run_id === baselineId)?.label,
    candidate_run_id: candidateId,
    examples_in_view: 2,
    examples_total: 2,
    scope: { complete: true, population: "full_filtered_plan" },
    metrics: [],
    verdicts: [],
    default_evals: [],
    breakdown_options: [],
    preference: null,
    human: null,
    agent: null,
    worklist: null,
    breakdown: null,
    pattern: null,
    root_causes: null,
    observed_failures: {
      groups: [],
      total: 0,
      has_more: false,
      availability: available,
    },
    availability: {
      uncertainty: unavailable,
      candidate: unavailable,
      root_causes: unavailable,
      ops: unavailable,
      actions: unavailable,
      preference: unavailable,
      human: unavailable,
      agent: unavailable,
      worklist: unavailable,
      breakdown: unavailable,
    },
  };
}

// matchMedia that answers min-width / max-width queries for one width.
function atWidth(width) {
  window.matchMedia = vi.fn().mockImplementation((query) => {
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    const matches =
      (!min || width >= Number(min[1])) && (!max || width <= Number(max[1]));
    return {
      matches,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    };
  });
}

function LocationProbe() {
  const { search } = useLocation();
  return <output data-testid="location">{search}</output>;
}

function mount(tab, query = "?runs=a,b,c&baseline=a&cand=b") {
  window.history.replaceState(
    {},
    "",
    `/dashboard/develop/d1/compare/${tab}${query}`,
  );
  return render(
    <BrowserRouter>
      <Routes>
        {["summary", "data", "matrix"].map((t) => (
          <Route
            key={t}
            path={`/dashboard/develop/:dataset/compare/${t}`}
            element={<CompareWrapperView tab={t} />}
          />
        ))}
      </Routes>
      <LocationProbe />
    </BrowserRouter>,
  );
}

const urlParam = (key) =>
  new URLSearchParams(screen.getByTestId("location").textContent).get(key);

let previous;
let originalMatchMedia;
beforeEach(() => {
  previous = { href: window.location.href, state: window.history.state };
  originalMatchMedia = window.matchMedia;
  setLaunchOverrideForTest({ launch: true, experimentsBasic: true });
  h.pinned = "a";
  h.runs = ["a", "b", "c"].map((id, index) => ({
    run_id: id,
    dataset_id: "d1",
    experiment_id: "e1",
    label: `#${index + 1}`,
    name: `Prompt ${id}`,
    status: "Completed",
    config: { kind: "prompt", model: { id } },
  }));
  h.analysis = analysisOf(h.runs, "a", "b");
});
afterEach(() => {
  cleanup();
  window.matchMedia = originalMatchMedia;
  window.history.replaceState(previous.state, "", previous.href);
  setLaunchOverrideForTest(null);
});

const pickerRow = (label) =>
  screen
    .getAllByRole("button")
    .find(
      (b) =>
        b.getAttribute("aria-pressed") !== null &&
        b.textContent.includes(label),
    );

describe("compare Summary shows one Baseline and one Candidate picker", () => {
  it.each([1440, 390])(
    "renders a single header picker pair at %ipx beside the Runs compared selects",
    (width) => {
      atWidth(width);
      mount("summary");
      // The Summary keeps one Runs compared select of each kind.
      const compared = screen.getByRole("region", { name: "Runs compared" });
      expect(
        within(compared).getAllByRole("combobox", {
          name: "Analysis baseline",
        }),
      ).toHaveLength(1);
      expect(
        within(compared).getAllByRole("combobox", {
          name: "Analysis candidate",
        }),
      ).toHaveLength(1);
      const group = screen.getByRole("group", {
        name: "Baseline and candidate runs",
      });
      expect(
        screen.getAllByRole("button", { name: /Change baseline/ }),
      ).toHaveLength(1);
      expect(
        screen.getAllByRole("button", { name: /Change candidate/ }),
      ).toHaveLength(1);
      expect(
        within(group).getByRole("button", { name: /Change baseline/ }),
      ).toBeTruthy();
      expect(within(group).getByTestId("candidate-select")).toBeTruthy();
      // The What changed line still names the pair, as plain text.
      const strip = screen.getByTestId("config-diff-strip");
      expect(within(strip).getByText("What changed")).toBeTruthy();
      expect(within(strip).getByText("#1")).toBeTruthy();
      expect(within(strip).getByText("#2")).toBeTruthy();
      expect(screen.queryByTestId("config-diff-base")).toBeNull();
      expect(screen.queryByTestId("config-diff-pair")).toBeNull();
    },
  );

  it("keeps the pinned run, the runs in view and None in the Baseline menu", () => {
    mount("summary");
    fireEvent.click(screen.getByRole("button", { name: /Change baseline/ }));
    expect(screen.getByText("Pinned baseline")).toBeTruthy();
    expect(screen.getByText("Runs in this experiment")).toBeTruthy();
    expect(screen.queryByText("Other runs on this dataset")).toBeNull();
    expect(screen.getByText("Show absolute values, no deltas")).toBeTruthy();
  });

  it("writes baseline and candidate into the URL from the kept menus", () => {
    mount("summary");
    fireEvent.click(screen.getByRole("button", { name: /Change candidate/ }));
    fireEvent.click(
      screen
        .getAllByRole("menuitem")
        .find((item) => item.textContent.includes("#3")),
    );
    expect(urlParam("cand")).toBe("c");
    fireEvent.click(screen.getByRole("button", { name: /Change baseline/ }));
    fireEvent.click(pickerRow("#2"));
    expect(urlParam("baseline")).toBe("b");
  });

  it("keeps one Baseline menu when the Summary reads absolute values", () => {
    h.analysis = analysisOf(h.runs, null, null);
    mount("summary", "?runs=a,b,c&baseline=none");
    // With no baseline the header pair steps aside and the Summary's own
    // Baseline select is the one menu.
    expect(
      screen.queryByRole("button", { name: /Change baseline/ }),
    ).toBeNull();
    const baseline = screen.getByRole("combobox", {
      name: "Analysis baseline",
    });
    expect(
      screen.getAllByRole("combobox", { name: "Analysis baseline" }),
    ).toHaveLength(1);
    expect(baseline).toHaveDisplayValue("None — absolute values");
    expect(
      screen.queryByRole("combobox", { name: "Analysis candidate" }),
    ).toBeNull();
    expect(screen.queryByTestId("candidate-select")).toBeNull();
    fireEvent.change(baseline, { target: { value: "a" } });
    expect(urlParam("baseline")).toBe("a");
  });

  it.each(["data", "matrix"])(
    "keeps the header pickers and the run name menus on the %s tab",
    (tab) => {
      mount(tab);
      expect(
        screen.getAllByRole("button", { name: /Change baseline/ }),
      ).toHaveLength(1);
      expect(screen.getAllByTestId("candidate-select")).toHaveLength(1);
      expect(screen.getByTestId("config-diff-base")).toBeTruthy();
      expect(screen.getByTestId("config-diff-pair")).toBeTruthy();
    },
  );
});
