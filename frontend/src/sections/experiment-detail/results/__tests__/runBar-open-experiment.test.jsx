// Walk finding t38-experiment-menu-undefined-01: a run's menu said
// "Open experiment #undefined". Real runs carry experiment_name and their
// own label (`#3`) but no experiment_ordinal (model_hub results_catalog.py),
// so the menu names the experiment it knows, and a run outside any
// experiment offers no door to an experiment page.
/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import RunBar from "../RunBar";

const EXP = "6d0a3c1e-5b7e-4d7a-9a51-1f6f3c2b8e01";
const RUN = "0f3e2d1c-4b5a-4c6d-8e7f-9a0b1c2d3e4f";

vi.mock("src/api/develop/experiment-run-actions", async (importOriginal) => ({
  ...(await importOriginal()),
  stopRuns: async () => ({ status: 200, data: { status: true, result: {} } }),
  resumeRuns: async () => ({ status: 202, data: { status: true, result: {} } }),
}));
vi.mock("src/api/develop/runs", async (importOriginal) => ({
  ...(await importOriginal()),
  useExperimentDetail: () => ({ data: null }),
  useDatasetRuns: () => ({ data: { results: [], pinned_run_id: null } }),
  usePinBaseline: () => ({ mutate: () => {} }),
  useUnpinBaseline: () => ({ mutate: () => {} }),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({
    data: [{ datasetId: "ds", name: "Tickets" }],
  }),
}));
vi.mock("src/api/develop/r2", async (importOriginal) => ({
  ...(await importOriginal()),
  useMatrix: () => ({ data: { rows: [] } }),
  useRunConfigs: () => ({ data: { results: [] } }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/sections/common/Access/useDatasetAccess", () => ({
  default: () => ({
    can: { view: true, download: true, edit: true, run: true, manage: false },
    reason: () => null,
    ask: [],
    isLoading: false,
    view: null,
  }),
}));
vi.mock("src/sections/common/Datasets/datasetKind", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetKind: () => ({ kind: "rows" }),
}));
vi.mock("../../iterate/IterateButton", () => ({
  default: () => null,
  iterateDoorHref: () => "/x?iterate=1",
}));
vi.mock("src/sections/common/Runs/RunPickerPopover", () => ({
  default: () => null,
}));
vi.mock("../RunDetailsPopover", () => ({ default: () => null }));
vi.mock("src/utils/prototype", async (importOriginal) => ({
  ...(await importOriginal()),
  isPrototypeMode: () => false,
}));

// The run as the real results catalog serves it: no experiment_ordinal.
const realRun = (over = {}) => ({
  run_id: RUN,
  experiment_id: EXP,
  experiment_name: "Ticket triage",
  dataset_id: "ds",
  ordinal: 3,
  label: "#3",
  status: "Completed",
  progress: { total: 10, done: 10, errors: 0 },
  ...over,
});

function Where() {
  const { pathname } = useLocation();
  return <span data-testid="where">{pathname}</span>;
}

function openMenu(run) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/dashboard/develop/ds/results"]}>
        <Routes>
          <Route
            path="*"
            element={
              <>
                <RunBar
                  datasetId="ds"
                  mode="compare"
                  runs={[run]}
                  colors={{}}
                  onBaselineChange={() => {}}
                />
                <Where />
              </>
            }
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByLabelText(`${run.label} menu`));
}

const itemNames = () =>
  screen.getAllByRole("menuitem").map((item) => item.textContent);

describe("a waiting run's menu", () => {
  it("offers no simulated results, only the run's id", async () => {
    window.innerWidth = 1600;
    openMenu(realRun({ status: "WaitingForResults" }));
    await screen.findByRole("menuitem", { name: "Copy run ID" });
    expect(itemNames().filter((name) => /simulat/i.test(name))).toEqual([]);
  });
});

describe("a run's menu door to its experiment", () => {
  it("names the experiment, never #undefined, and opens its page", async () => {
    window.innerWidth = 1600;
    openMenu(realRun());
    const door = await screen.findByRole("menuitem", {
      name: "Open experiment (Ticket triage)",
    });
    expect(itemNames().filter((name) => /undefined/.test(name))).toEqual([]);
    fireEvent.click(door);
    expect(screen.getByTestId("where").textContent).toBe(
      `/dashboard/develop/experiment/${EXP}/data`,
    );
  });

  it("says Open experiment when the experiment has no name", async () => {
    window.innerWidth = 1600;
    openMenu(realRun({ experiment_name: null }));
    expect(
      await screen.findByRole("menuitem", { name: "Open experiment" }),
    ).toBeInTheDocument();
    expect(itemNames().filter((name) => /undefined/.test(name))).toEqual([]);
  });

  it("offers no simulated results on a run that waits for them", async () => {
    window.innerWidth = 1600;
    openMenu(realRun({ status: "WaitingForResults" }));
    await screen.findByRole("menuitem", { name: "Copy run ID" });
    expect(itemNames().filter((name) => /Simulate/.test(name))).toEqual([]);
  });

  it("offers no experiment door for a run outside any experiment", async () => {
    window.innerWidth = 1600;
    openMenu(realRun({ experiment_id: null, experiment_name: null }));
    await screen.findAllByRole("menuitem");
    expect(
      itemNames().filter((name) => name.startsWith("Open experiment")),
    ).toEqual([]);
  });
});
