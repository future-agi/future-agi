/* eslint-disable react/prop-types */
import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import {
  BrowserRouter,
  MemoryRouter,
  Route,
  Routes,
  useLocation,
} from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  isSurfaceShown,
  setLaunchOverrideForTest,
} from "src/launch/launchSwitch";

const h = vi.hoisted(() => ({
  runs: [],
  pinned: "a",
  analysis: vi.fn(),
  pin: vi.fn(),
  unpin: vi.fn(),
  options: [],
  commands: vi.fn(),
}));
vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: h.commands,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/api/develop/runs", () => ({
  useDatasetRuns: () => ({
    data: { results: h.runs, pinned_run_id: h.pinned },
  }),
  useExperimentDetail: () => ({
    data: { id: "e1", dataset_id: "d1", runs: h.runs },
  }),
  usePinBaseline: () => ({ mutate: h.pin }),
  useUnpinBaseline: () => ({ mutate: h.unpin }),
}));
vi.mock("src/api/develop/r2", () => ({
  useRunConfigs: () => ({ data: { results: h.runs } }),
  useMatrix: () => ({}),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({
    data: [{ datasetId: "d1", name: "Example dataset" }],
  }),
}));
vi.mock("src/api/develop/analysis", () => ({
  useCandidateRunId: () => "b",
  useRunAnalysis: (...args) => {
    h.analysis(...args);
    return { data: undefined, isLoading: false };
  },
}));
vi.mock("src/api/develop/experiment-stats", () => ({
  useExperimentStats: () => ({ data: undefined, isPending: true }),
}));
vi.mock("../ExperimentSummary/ChooseWinnerDrawer", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../ExperimentContextProvider", () => ({
  default: ({ children }) => children,
}));
// The real header's primary and menu doors are covered in linkedRunsHeader.
vi.mock("../ExperimentRow", () => ({ default: () => null }));
vi.mock("../ExperimentBar", () => ({ default: () => null }));
vi.mock("../results/RunResultsView", () => ({ default: () => null }));
vi.mock("../matrix/MatrixView", () => ({ default: () => null }));
vi.mock("../paths/PathsView", () => ({ default: () => null }));
vi.mock("../iterate/LineageRibbon", () => ({ default: () => null }));
vi.mock("../iterate/IterateButton", () => ({
  default: () => <button>Test a fix</button>,
}));
// A sentinel mounts even for a supplied iterate URL. The host must never
// mount it, rather than relying on a collapsed panel to hide a keyboard door.
vi.mock("../iterate/IterateDock", () => ({
  default: () => <div data-testid="iterate-dock" />,
}));
vi.mock("../iterate/IterateResultBanner", () => ({
  default: () => <div data-testid="iterate-banner" />,
}));
vi.mock("src/sections/develop-detail/Experiment/RunActionConfirmHost", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/develop-detail/Experiment/ExternalRunWaitingBanner",
  () => ({
    default: () => null,
  }),
);
vi.mock("src/sections/common/Access/DatasetAccessGate", () => ({
  DatasetDeniedPage: () => null,
}));
vi.mock("src/sections/common/Runs/ConfigDiffDetail", () => ({
  default: ({ chip, a, b }) => (
    <output data-testid="config-diff-detail">
      {`${a.run_id},${b.run_id}:${chip.axis}`}
    </output>
  ),
}));
vi.mock("src/sections/common/Runs/configDiff", async (importOriginal) => ({
  ...(await importOriginal()),
  configDiff: () => [{ axis: "model", label: "Model A → B", text: "A → B" }],
  configDiffSentence: () => "Changed model",
}));
vi.mock("src/sections/common/Runs/isolate", () => ({
  isolateOptions: () => ({ options: h.options }),
}));

import CompareWrapperView from "../CompareWrapperView";
import ExperimentWrapperView from "../ExperimentWrapperView";
import ExperimentAnalysisView from "../ExperimentSummary/Analysis/ExperimentAnalysisView";
import BaselinePicker from "src/sections/common/Runs/BaselinePicker";

function LocationProbe() {
  const { pathname, search } = useLocation();
  return (
    <output data-testid="location">
      {pathname}
      {search}
    </output>
  );
}

const query = "?runs=a,b&baseline=a&cand=b&iterate=b";
function mount(host) {
  const path =
    host === "compare"
      ? "/dashboard/develop/d1/compare/summary"
      : "/dashboard/develop/experiment/e1/summary";
  // Results URL writes merge with browser history, as in the app host.
  window.history.replaceState({}, "", `${path}${query}`);
  return render(
    <BrowserRouter>
      <Routes>
        {["summary", "data"].map((tab) => (
          <Route
            key={tab}
            path={`/dashboard/develop/:dataset/compare/${tab}`}
            element={<CompareWrapperView tab={tab} />}
          />
        ))}
        <Route
          path="/dashboard/develop/experiment/:experimentId"
          element={<ExperimentWrapperView />}
        >
          <Route
            path="summary"
            element={
              <ExperimentAnalysisView
                datasetId="d1"
                runIds={["a", "b"]}
                baselineId="a"
                mode="experiment"
              />
            }
          />
        </Route>
      </Routes>
      <LocationProbe />
    </BrowserRouter>,
  );
}

let previousLocation;
beforeEach(() => {
  previousLocation = {
    href: window.location.href,
    state: window.history.state,
  };
  setLaunchOverrideForTest({
    launch: true,
    experimentsBasic: true,
  });
  h.analysis.mockClear();
  h.commands.mockClear();
  h.pin.mockClear();
  h.unpin.mockClear();
  h.pinned = "a";
  h.runs = ["a", "b"].map((id, index) => ({
    run_id: id,
    dataset_id: "d1",
    experiment_id: "e1",
    label: `#${index + 1}`,
    name: `Prompt ${id}`,
    status: "Completed",
    config: { kind: "prompt", model: { id } },
  }));
  h.options = [
    { axis: "model", action: "run", text: "Model only: not run yet" },
  ];
});
afterEach(() => {
  cleanup();
  window.history.replaceState(
    previousLocation.state,
    "",
    previousLocation.href,
  );
  setLaunchOverrideForTest(null);
});

describe("Results hosts in a launch build", () => {
  it("offers the Iterate button and registers its command", async () => {
    const { default: IterateButton } = await vi.importActual(
      "../iterate/IterateButton",
    );
    render(
      <MemoryRouter
        initialEntries={[`/dashboard/develop/d1/compare/summary${query}`]}
      >
        <IterateButton datasetId="d1" runIds={["a", "b"]} baselineId="a" />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("iterate-button")).toBeTruthy();
    expect(h.commands).toHaveBeenCalled();
  });

  it.each(["compare", "experiment"])(
    "shows %s Summary with its Iterate doors and Results views",
    (host) => {
      expect(isSurfaceShown("exp.results.summary")).toBe(true);
      expect(isSurfaceShown("exp.results.addToDataset")).toBe(true);
      expect(isSurfaceShown("exp.results.iterateDock")).toBe(true);
      expect(isSurfaceShown("exp.results.matrix")).toBe(true);
      mount(host);
      expect(screen.getByRole("heading", { name: "Summary" })).toBeTruthy();
      expect(h.analysis.mock.calls.at(-1)).toEqual([
        "d1",
        {
          runIds: ["a", "b"],
          baselineId: "a",
          filters: [],
          groupBy: undefined,
          bmetric: undefined,
          cand: "b",
          wmetric: undefined,
          include: "root_causes",
          // No expected-column selection is encoded in either host's URL.
          expectedColumnId: "",
          enabled: true,
          errorHandled: true,
        },
      ]);
      // The orphan Open Results data button is gone; the tab bar is the door.
      expect(
        screen.queryByRole("link", { name: "Open Results data" }),
      ).toBeNull();
      expect(screen.getByTestId("config-diff-strip")).toBeTruthy();
      // The tooltip supplies the accessible name; the action keeps its copy.
      const whatDiffers = screen.getByRole("button", {
        name: "Every setting that differs between #1 and #2",
      });
      expect(whatDiffers.textContent).toBe("What differs");
      expect(screen.getByRole("button", { name: "Isolate" })).toBeTruthy();
      // The experiment host's header door is covered in linkedRunsHeader.
      if (host === "compare")
        expect(screen.getByRole("button", { name: /Test a fix/ })).toBeTruthy();
      expect(screen.getByTestId("iterate-dock")).toBeTruthy();
      expect(screen.getByTestId("iterate-banner")).toBeTruthy();
      expect(h.pin).not.toHaveBeenCalled();
      expect(h.unpin).not.toHaveBeenCalled();
      fireEvent.click(whatDiffers);
      expect(screen.getByTestId("config-diff-detail").textContent).toBe(
        "a,b:model",
      );
    },
  );

  it.each(["compare", "experiment"])(
    "keeps isolate comparison and offers Run it in the %s host",
    (host) => {
      h.options.push({
        axis: "prompt",
        action: "compare",
        text: "Prompt alone",
        run: h.runs[1],
      });
      mount(host);
      fireEvent.click(screen.getByRole("button", { name: "Isolate" }));
      expect(screen.getByRole("button", { name: "Run it" })).toBeTruthy();
      fireEvent.click(screen.getByRole("button", { name: "Compare" }));
      const [path, search] = screen
        .getByTestId("location")
        .textContent.split("?");
      expect(path).toBe(
        host === "compare"
          ? "/dashboard/develop/d1/compare/summary"
          : "/dashboard/develop/d1/compare/data",
      );
      const params = new URLSearchParams(search);
      expect(params.get("runs")).toBe("a,b");
      expect(params.get("baseline")).toBe("a");
      // Isolate clears the old candidate; the compare host writes its new
      // default back into the URL. Mount that destination for both doors.
      expect(params.get("cand")).toBe("b");
    },
  );

  it.each(["a", "b"])(
    "offers baseline pin and unpin for selected run %s alongside view selection",
    (value) => {
      const onChange = vi.fn();
      render(
        <BaselinePicker
          datasetId="d1"
          value={value}
          pinnedRunId="a"
          runsInView={h.runs}
          restrictTo={["a", "b"]}
          allowNone
          onChange={onChange}
        />,
      );
      fireEvent.click(screen.getByRole("button", { name: /Change baseline/ }));
      fireEvent.click(
        screen.getByRole("button", {
          name:
            value === "a"
              ? /Unpin .*dataset baseline/
              : /Pin .*dataset baseline/,
        }),
      );
      if (value === "a") expect(h.unpin).toHaveBeenCalledTimes(1);
      else expect(h.pin).toHaveBeenCalledWith("b");
      fireEvent.click(screen.getByRole("button", { name: /None/ }));
      expect(onChange).toHaveBeenCalledWith("none", { scope: "view" });
    },
  );
});
