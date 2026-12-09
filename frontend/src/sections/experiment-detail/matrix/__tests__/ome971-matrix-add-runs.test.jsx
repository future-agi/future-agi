import React from "react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { SnackbarProvider, closeSnackbar } from "notistack";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { palette } from "src/theme/palette";
import { afterEach, describe, expect, it, vi } from "vitest";
import CompareWrapperView from "../../CompareWrapperView";
import MatrixView from "../MatrixView";

const h = vi.hoisted(() => ({ runs: [], reads: [], noop: () => {} }));

vi.mock("src/api/develop/runs", async (importOriginal) => ({
  ...(await importOriginal()),
  useExperimentDetail: () => ({
    data: { dataset_id: "dataset", runs: h.runs },
  }),
  useDatasetRuns: () => ({
    data: { results: h.runs, pinned_run_id: h.runs[0]?.run_id },
    isLoading: false,
    isError: false,
    refetch: h.noop,
  }),
}));
vi.mock("../useMatrixData", async (importOriginal) => ({
  ...(await importOriginal()),
  default: (args) => {
    h.reads.push(args);
    return { runsById: {}, allRuns: [], inView: [], matrix: null };
  },
}));
vi.mock("../useVoiceMatrix", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
vi.mock("src/api/develop/r2", async (importOriginal) => ({
  ...(await importOriginal()),
  useMatrix: () => ({ data: undefined }),
  useRunConfigs: () => ({}),
}));
vi.mock("src/api/develop/analysis", async (importOriginal) => ({
  ...(await importOriginal()),
  useCandidateRunId: () => null,
}));
vi.mock("src/api/develop/develop-detail", async (importOriginal) => ({
  ...(await importOriginal()),
  useDevelopDatasetList: () => ({}),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "viewer" }),
}));
vi.mock("src/sections/common/ux/oneview/layoutPrefs", () => ({
  useLayoutPrefs: () => [{}, h.noop],
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const theme = createTheme({ palette: palette("light") });

const runId = (n) =>
  `${String(n).padStart(8, "0")}-1111-4111-8111-111111111111`;

const makeRun = (n, group) => ({
  run_id: runId(n),
  label: `#${n}`,
  name: `Run ${n}`,
  status: "Completed",
  experiment_id: "experiment",
  comparison_group: group,
  created_at: `2026-01-${String(n).padStart(2, "0")}T00:00:00Z`,
});

function RouteProbe() {
  const { pathname, search } = useLocation();
  return <output data-testid="route">{`${pathname}${search}`}</output>;
}

const routeParams = () =>
  new URLSearchParams(screen.getByTestId("route").textContent.split("?")[1]);

function openCompareMatrix(runs, selectedIds, extra = "") {
  h.runs = runs;
  const search = `?runs=${selectedIds.join(",")}${extra}`;
  return render(
    <ThemeProvider theme={theme}>
      <SnackbarProvider>
        <QueryClientProvider client={new QueryClient()}>
          <HelmetProvider>
            <MemoryRouter
              initialEntries={[
                `/dashboard/develop/dataset/compare/matrix${search}`,
              ]}
            >
              <Routes>
                <Route
                  path="/dashboard/develop/:dataset/compare/matrix"
                  element={
                    <>
                      <CompareWrapperView tab="matrix" />
                      <RouteProbe />
                    </>
                  }
                />
              </Routes>
            </MemoryRouter>
          </HelmetProvider>
        </QueryClientProvider>
      </SnackbarProvider>
    </ThemeProvider>,
  );
}

function openStandaloneMatrix(runs, selectedIds, { mode = "compare" } = {}) {
  h.runs = runs;
  const entry =
    mode === "experiment"
      ? "/dashboard/develop/experiment/experiment/matrix"
      : `/dashboard/develop/dataset/compare/matrix?runs=${selectedIds.join(",")}`;
  return render(
    <ThemeProvider theme={theme}>
      <SnackbarProvider>
        <QueryClientProvider client={new QueryClient()}>
          <MemoryRouter initialEntries={[entry]}>
            <MatrixView
              mode={mode}
              datasetId="dataset"
              experimentId={mode === "experiment" ? "experiment" : undefined}
              runIds={selectedIds}
              baselineId={selectedIds[0]}
            />
          </MemoryRouter>
        </QueryClientProvider>
      </SnackbarProvider>
    </ThemeProvider>,
  );
}

afterEach(() => {
  closeSnackbar();
  cleanup();
  h.reads = [];
});

describe("Matrix run picker with eight selected runs", () => {
  it("uses replace copy when all eight selected runs lack a trial plan and compares the picked runs", () => {
    const noPlanRuns = Array.from({ length: 8 }, (_, i) => makeRun(i + 1, null));
    const plannedRuns = [
      makeRun(9, "shared-plan"),
      makeRun(10, "shared-plan"),
    ];
    const noPlanIds = noPlanRuns.map((r) => r.run_id);

    openCompareMatrix([...noPlanRuns, ...plannedRuns], noPlanIds);

    expect(screen.getByTestId("matrix-left-out")).toHaveTextContent(
      /Pick at least 2 runs to compare.*trial plans are unavailable/i,
    );
    expect(screen.queryByRole("button", { name: "Add runs" })).toBeNull();
    const pickButton = screen.getByRole("button", {
      name: "Pick runs to compare",
    });
    expect(pickButton).toBeEnabled();

    fireEvent.click(pickButton);
    const searchInput = screen.getByPlaceholderText("Search #4, name, model");
    const paper = searchInput.closest(".MuiPopover-paper");
    expect(
      within(paper).getByText(
        "Your current runs can't be lined up in the Matrix, so these replace them.",
      ),
    ).toBeVisible();
    expect(within(paper).getByText("Select up to 8 runs")).toBeVisible();
    expect(within(paper).getByText("#9")).toBeVisible();
    expect(within(paper).getByText("#10")).toBeVisible();
    expect(within(paper).queryByText("#1")).toBeNull();

    fireEvent.click(within(paper).getByText("#9"));
    expect(
      within(paper).getByRole("button", { name: "Pick 2 or more runs" }),
    ).toBeDisabled();

    fireEvent.click(within(paper).getByText("#10"));
    const compareButton = within(paper).getByRole("button", {
      name: "Compare 2 runs",
    });
    expect(compareButton).toBeEnabled();
    fireEvent.click(compareButton);

    const params = routeParams();
    expect(params.get("runs")).toBe(`${runId(9)},${runId(10)}`);
    expect(params.get("baseline")).toBe(runId(9));
    expect(h.reads.at(-1)).toMatchObject({
      runIds: [runId(9), runId(10)],
      baselineId: runId(9),
    });
  });

  it("uses replace copy in standalone MatrixView when all eight selected runs lack a trial plan", () => {
    const noPlanRuns = Array.from({ length: 8 }, (_, i) => makeRun(i + 1, null));
    const noPlanIds = noPlanRuns.map((r) => r.run_id);

    openStandaloneMatrix(noPlanRuns, noPlanIds);

    expect(h.reads.at(-1)).toMatchObject({ runIds: [], baselineId: null });
    expect(screen.getByTestId("matrix-left-out")).toHaveTextContent(
      /trial plans are unavailable/i,
    );
    expect(
      screen.getByRole("button", { name: "Pick runs to compare" }),
    ).toBeEnabled();
  });

  it("names the left-out count at the eight-run limit and restores the selection on Undo", async () => {
    const selected = [
      makeRun(1, "shared-plan"),
      ...Array.from({ length: 7 }, (_, i) => makeRun(i + 2, null)),
    ];
    const selectedIds = selected.map((r) => r.run_id);
    const peer = makeRun(9, "shared-plan");

    openCompareMatrix([...selected, peer], selectedIds);

    const addButton = screen.getByRole("button", { name: "Add runs" });
    expect(addButton).toBeDisabled();

    const describedBy = addButton.getAttribute("aria-describedby");
    expect(describedBy).toBeTruthy();
    const reason = document.getElementById(describedBy);
    expect(reason).toBeVisible();
    expect(reason).toHaveTextContent(
      "Compare takes up to 8 runs. Remove the left-out runs to make room.",
    );

    const clearButton = screen.getByRole("button", {
      name: "Remove 7 left-out runs",
    });
    expect(clearButton).toBeEnabled();
    fireEvent.click(clearButton);

    expect(routeParams().get("runs")).toBe(runId(1));
    expect(
      await screen.findByText("Removed 7 left-out runs from this comparison"),
    ).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));

    expect(routeParams().get("runs")).toBe(selectedIds.join(","));
    expect(screen.getByRole("button", { name: "Add runs" })).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Remove 7 left-out runs" }),
    ).toBeEnabled();

    fireEvent.click(
      screen.getByRole("button", { name: "Remove 7 left-out runs" }),
    );
    const enabledAdd = screen.getByRole("button", { name: "Add runs" });
    expect(enabledAdd).toBeEnabled();
    fireEvent.click(enabledAdd);

    const searchInput = screen.getByPlaceholderText("Search #4, name, model");
    const paper = searchInput.closest(".MuiPopover-paper");
    expect(within(paper).queryByText(/so these replace them/i)).toBeNull();
    fireEvent.click(within(paper).getByText("#9"));
    fireEvent.click(within(paper).getByRole("button", { name: "Add run" }));

    expect(h.reads.at(-1)).toMatchObject({
      runIds: [runId(1), runId(9)],
      baselineId: runId(1),
    });
  });

  it("counts four left-out runs in a split selection and restores both groups on Undo", async () => {
    const groupA = Array.from({ length: 4 }, (_, i) =>
      makeRun(i + 1, "plan-a"),
    );
    const groupB = Array.from({ length: 4 }, (_, i) =>
      makeRun(i + 5, "plan-b"),
    );
    const allIds = [...groupA, ...groupB].map((r) => r.run_id);

    // The baseline and another view setting must survive Remove and Undo.
    openCompareMatrix(
      [...groupA, ...groupB],
      allIds,
      `&baseline=${runId(2)}&show=changed`,
    );

    const clearButton = screen.getByRole("button", {
      name: "Remove 4 left-out runs",
    });
    expect(clearButton).toBeEnabled();
    fireEvent.click(clearButton);

    expect(routeParams().get("runs")).toBe(
      groupA.map((r) => r.run_id).join(","),
    );
    expect(routeParams().get("baseline")).toBe(runId(2));
    expect(routeParams().get("show")).toBe("changed");
    expect(
      await screen.findByText("Removed 4 left-out runs from this comparison"),
    ).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));

    expect(routeParams().get("runs")).toBe(allIds.join(","));
    expect(routeParams().get("baseline")).toBe(runId(2));
    expect(routeParams().get("show")).toBe("changed");
  });

  it("states the eight-run limit without a remove instruction in experiment mode", () => {
    const runs = Array.from({ length: 8 }, (_, i) =>
      makeRun(i + 1, "shared-plan"),
    );
    const ids = runs.map((r) => r.run_id);

    openStandaloneMatrix(runs, ids, { mode: "experiment" });

    const addButton = screen.getByRole("button", { name: "Add runs" });
    expect(addButton).toBeDisabled();

    const describedBy = addButton.getAttribute("aria-describedby");
    expect(describedBy).toBeTruthy();
    const reason = document.getElementById(describedBy);
    expect(reason).toBeVisible();
    expect(reason).toHaveTextContent("Compare takes up to 8 runs.");
    expect(reason.textContent).not.toMatch(/remove/i);
    expect(
      screen.queryByRole("button", { name: /Remove .*left-out/i }),
    ).toBeNull();
  });
});
