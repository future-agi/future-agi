import { QueryClient } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import { datasetAccessKey } from "src/api/develop/dataset-access";
import { CAPABILITIES_QUERY_KEY } from "src/hooks/useCapabilities";
import DatasetRuns from "src/sections/develop-detail/DatasetOptimization/DatasetOptimizationRunList";
import DatasetStatus from "src/sections/develop-detail/DatasetOptimization/CellRenderers/StatusCellRenderer";
import { useDatasetOptimizationStore } from "src/sections/develop-detail/DatasetOptimization/states";
import SimulationTrials from "src/sections/simulate/environments/workspace/runs/detail/page/RunTrialsTab";
import SimulationStatus from "src/sections/test-detail/OptimizationRunDetail/CellRenderers/StatusCellRenderer";
import useSimulationRuns from "src/sections/test-detail/OptimizationRunDetail/states";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/utils/ag-grid-setup", () => ({}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/ag-grid/AgGridReact", () => ({
  AgGridReact: () => <div>Previous dataset runs</div>,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));

function renderRuns(allowed, { cloud = false, rows = 1, canRun = true } = {}) {
  const queryClient = new QueryClient();
  queryClient.setQueryData(datasetAccessKey("dataset"), {
    data: { me: { perms: { view: true, run: canRun } } },
  });
  queryClient.setQueryData(CAPABILITIES_QUERY_KEY, {
    data: {
      deployment_flavor: cloud ? "cloud_image" : "self_hosted_ee_image",
      features: { optimization: { allowed } },
    },
  });
  queryClient.setQueryData(
    ["dataset-optimization-runs", "dataset", undefined, 10, 1],
    { data: { metadata: { total_rows: rows } } },
  );
  const dataset = vi.fn();
  const simulation = vi.fn();
  render(
    <>
      <DatasetRuns datasetId="dataset" onCreateClick={dataset} />
      <SimulationTrials
        testId="test"
        executionId="execution"
        runs={[{ id: "run", name: "Previous simulation", status: "completed" }]}
        isLoading={false}
        onLaunch={simulation}
      />
      <DatasetStatus value="failed" data={{ columnId: "column" }} />
      <SimulationStatus value="failed" data={{ model: "model" }} />
      <DatasetStatus value="running" data={{ id: "in-progress" }} />
    </>,
    { queryClient },
  );
  return { dataset, simulation };
}

afterEach(() => {
  cleanup();
  useDatasetOptimizationStore.getState().reset();
  useSimulationRuns.getState().setOpenOptimizationRerun(false);
});

describe("Prompt optimization entry points", () => {
  it("explains the license before either form and keeps history", () => {
    const { dataset, simulation } = renderRuns(false);
    const locked = screen.getAllByRole("button", {
      name: /Enterprise license required/,
    });
    expect(locked).toHaveLength(4);
    for (const button of locked) {
      expect(button).toBeDisabled();
      fireEvent.click(button);
    }
    expect(dataset).not.toHaveBeenCalled();
    expect(simulation).not.toHaveBeenCalled();
    expect(useDatasetOptimizationStore.getState().isCreateDrawerOpen).toBe(
      false,
    );
    expect(useSimulationRuns.getState().openOptimizationRerun).toBe(false);
    expect(screen.getByText("Previous dataset runs")).toBeVisible();
    expect(screen.getByText("Previous simulation")).toBeVisible();
    expect(screen.getByRole("button", { name: "Stop" })).toBeEnabled();
  });

  it.each([0, 1])("respects dataset Run permission with %i runs", (rows) => {
    const { dataset } = renderRuns(true, { rows, canRun: false });
    const button = screen.getByRole("button", {
      name: rows ? "Optimize Prompts" : "Run Optimization",
    });
    expect(button).toBeDisabled();
    fireEvent.click(button);
    expect(dataset).not.toHaveBeenCalled();
  });

  it("marks the first optimization on an empty dataset", () => {
    renderRuns(false, { rows: 0 });
    expect(
      screen.getByRole("button", {
        name: /Run Optimization.*Enterprise license required/,
      }),
    ).toBeDisabled();
  });

  it.each([
    ["licensed self-hosted", true, false],
    ["Cloud with its existing plan checks", false, true],
  ])("allows launch and rerun on %s", (_, allowed, cloud) => {
    const { dataset, simulation } = renderRuns(allowed, { cloud });
    fireEvent.click(screen.getByRole("button", { name: "Optimize Prompts" }));
    fireEvent.click(
      screen.getByRole("button", { name: "Launch optimization" }),
    );
    expect(dataset).toHaveBeenCalledOnce();
    expect(simulation).toHaveBeenCalledOnce();
    for (const button of screen.getAllByRole("button", {
      name: "Rerun optimization",
    })) {
      fireEvent.click(button);
    }
    expect(useDatasetOptimizationStore.getState().isCreateDrawerOpen).toBe(
      true,
    );
    expect(useSimulationRuns.getState().openOptimizationRerun).toBeTruthy();
  });

  it("disables unknown access without claiming a missing license", () => {
    renderRuns(undefined);
    expect(
      screen.getByRole("button", { name: /Launch optimization/ }),
    ).toBeDisabled();
    expect(screen.queryByText(/Enterprise license required/)).toBeNull();
  });
});
