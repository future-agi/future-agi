// While the run list is still loading, the compare header must not say a run
// is missing, and must not offer Test a fix. A run that is really absent from
// a loaded list still says so.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  render,
  renderWithRouter,
  screen,
} from "src/utils/test-utils";
import BaselinePicker from "../BaselinePicker";
import IterateButton from "src/sections/experiment-detail/iterate/IterateButton";

const h = vi.hoisted(() => ({ configs: vi.fn() }));
vi.mock("src/api/develop/runs", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetRuns: () => ({ data: undefined, isLoading: false }),
  usePinBaseline: () => ({ mutate: vi.fn() }),
  useUnpinBaseline: () => ({ mutate: vi.fn() }),
}));
vi.mock("src/api/develop/r2", async (importOriginal) => ({
  ...(await importOriginal()),
  useRunConfigs: h.configs,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: vi.fn(),
}));

const RUN = {
  run_id: "RUN_1",
  label: "#1",
  name: "Baseline",
  status: "Completed",
  experiment_id: "E1",
  config: { kind: "prompt" },
};

beforeEach(() => {
  h.configs.mockReturnValue({
    data: undefined,
    isLoading: true,
    isSuccess: false,
    held: false,
  });
});
afterEach(cleanup);

describe("compare header while runs load", () => {
  it("shows a loading placeholder, never 'Run not found', in the baseline picker", () => {
    render(
      <BaselinePicker
        datasetId="DS"
        value="RUN_1"
        runsInView={[]}
        restrictTo={["RUN_1", "RUN_2"]}
        loading
        onChange={vi.fn()}
      />,
    );
    expect(screen.queryByText("Run not found")).toBeNull();
    expect(screen.getByTestId("baseline-loading")).toBeInTheDocument();
  });

  it("draws the loading placeholder visibly (at least 14% of the text colour)", () => {
    render(
      <BaselinePicker
        datasetId="DS"
        value="RUN_1"
        runsInView={[]}
        restrictTo={["RUN_1", "RUN_2"]}
        loading
        onChange={vi.fn()}
      />,
    );
    const fill = getComputedStyle(
      screen.getByTestId("baseline-loading"),
    ).backgroundColor;
    const alpha = Number(/rgba\(.*,\s*([\d.]+)\)/.exec(fill)?.[1] ?? 1);
    expect(fill).not.toBe("");
    expect(alpha).toBeGreaterThanOrEqual(0.14);
  });

  it("still says 'Run not found' when the loaded list has no such run", () => {
    render(
      <BaselinePicker
        datasetId="DS"
        value="RUN_9"
        runsInView={[RUN]}
        restrictTo={["RUN_1", "RUN_9"]}
        onChange={vi.fn()}
      />,
    );
    expect(screen.getByText("Run not found")).toBeInTheDocument();
    expect(screen.queryByTestId("baseline-loading")).toBeNull();
  });

  it("hides Test a fix until the run list has loaded", () => {
    const route = "/dashboard/develop/DS/compare/summary";
    const door = (
      <IterateButton
        datasetId="DS"
        runIds={["RUN_1", "RUN_2"]}
        baselineId="RUN_1"
      />
    );
    const loading = renderWithRouter(door, { route });
    expect(screen.queryByTestId("iterate-button")).toBeNull();
    loading.unmount();
    h.configs.mockReturnValue({
      data: {
        results: [
          RUN,
          { ...RUN, run_id: "RUN_2", label: "#2", name: "Candidate" },
        ],
      },
      isLoading: false,
      isSuccess: true,
      held: false,
    });
    renderWithRouter(door, { route });
    expect(screen.getByTestId("iterate-button")).toBeInTheDocument();
  });
});
