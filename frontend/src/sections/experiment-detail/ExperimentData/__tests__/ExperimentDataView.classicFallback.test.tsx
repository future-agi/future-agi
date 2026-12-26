import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import { CANONICAL_RUN_CATALOG_UNAVAILABLE_MESSAGE } from "src/api/develop/runs";

const mockUseExperimentDetail = vi.fn();

vi.mock("react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("react-router")>();
  return {
    ...actual,
    useParams: () => ({ experimentId: "exp-classic-1" }),
  };
});

vi.mock("src/api/develop/runs", async (importOriginal) => {
  const actual = await importOriginal<typeof import("src/api/develop/runs")>();
  return {
    ...actual,
    useExperimentDetail: (...args: unknown[]) =>
      mockUseExperimentDetail(...args),
    useDatasetRuns: () => ({ data: null }),
  };
});

vi.mock("src/api/develop/eval-movement", () => ({
  useEvalMovementRefusal: () => false,
}));

vi.mock("src/sections/experiment-detail/experiment-context", () => ({
  useExperimentDetailContext: () => ({
    evaluateOpen: false,
    setEvaluateOpen: vi.fn(),
  }),
}));

vi.mock(
  "src/sections/experiment-detail-classic/ExperimentData/ClassicExperimentDataView",
  () => ({
    default: function MockClassicExperimentDataView() {
      return <div data-testid="classic-experiment-data-view">Classic grid</div>;
    },
  }),
);

vi.mock("src/sections/experiment-detail/results/RunResultsView", () => ({
  default: function MockRunResultsView() {
    return <div data-testid="dsx-run-results-view">DSX grid</div>;
  },
}));

vi.mock("src/sections/experiment-detail/ExperimentRunHistory", () => ({
  default: () => null,
  useExperimentComparison: () => ({
    history: [],
    runs: [],
    linked: null,
    apart: null,
  }),
}));

vi.mock("src/sections/experiment-detail/results/useResultsUrlState", () => ({
  default: () => ({ baseline: null, patch: vi.fn() }),
  experimentDefaultBaseline: () => null,
}));

vi.mock("src/sections/common/EvaluationDrawer/EvaluationDrawer", () => ({
  default: () => null,
}));

import ExperimentDataView from "../ExperimentDataView";

afterEach(() => {
  cleanup();
  mockUseExperimentDetail.mockReset();
});

describe("ExperimentDataView classic results fallback", () => {
  it("renders ClassicExperimentDataView when canonical run catalog is unavailable", () => {
    mockUseExperimentDetail.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      error: new Error(CANONICAL_RUN_CATALOG_UNAVAILABLE_MESSAGE),
      failureReason: new Error(CANONICAL_RUN_CATALOG_UNAVAILABLE_MESSAGE),
    });

    render(<ExperimentDataView />);

    expect(
      screen.getByTestId("classic-experiment-data-view"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("This experiment could not be loaded."),
    ).not.toBeInTheDocument();
  });

  it("switches to ClassicExperimentDataView immediately on the first canonical-unavailable failure while retrying", () => {
    mockUseExperimentDetail.mockReturnValue({
      data: undefined,
      isLoading: true,
      isError: false,
      error: null,
      failureReason: new Error(CANONICAL_RUN_CATALOG_UNAVAILABLE_MESSAGE),
    });

    render(<ExperimentDataView />);

    expect(
      screen.getByTestId("classic-experiment-data-view"),
    ).toBeInTheDocument();
  });

  it("keeps the error state for non-catalog load failures", () => {
    mockUseExperimentDetail.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      error: new Error("Network error"),
      failureReason: new Error("Network error"),
    });

    render(<ExperimentDataView />);

    expect(
      screen.getByText("This experiment could not be loaded."),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("classic-experiment-data-view"),
    ).not.toBeInTheDocument();
  });

  it("renders ClassicExperimentDataView when detail resolved via dataset-runs fallback with empty runs", () => {
    mockUseExperimentDetail.mockReturnValue({
      data: {
        id: "exp-classic-1",
        dataset_id: "ds-1",
        runs: [],
        runs_total: 0,
        runs_has_more: false,
        runs_next: null,
        runs_catalog_fallback: true,
      },
      isLoading: false,
      isError: false,
      error: null,
      failureReason: null,
    });

    render(<ExperimentDataView />);

    expect(
      screen.getByTestId("classic-experiment-data-view"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("dsx-run-results-view"),
    ).not.toBeInTheDocument();
  });

  it("renders ClassicExperimentDataView when detail resolved via dataset-runs fallback even with populated runs", () => {
    mockUseExperimentDetail.mockReturnValue({
      data: {
        id: "exp-classic-1",
        dataset_id: "ds-1",
        runs: [{ run_id: "run-1", label: "R1" }],
        runs_total: 1,
        runs_has_more: false,
        runs_next: null,
        runs_catalog_fallback: true,
      },
      isLoading: false,
      isError: false,
      error: null,
      failureReason: null,
    });

    render(<ExperimentDataView />);

    expect(
      screen.getByTestId("classic-experiment-data-view"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("dsx-run-results-view"),
    ).not.toBeInTheDocument();
  });

  it("renders ClassicExperimentDataView when experiments/v2/<id>/ returns an empty inline run catalog", () => {
    mockUseExperimentDetail.mockReturnValue({
      data: {
        id: "exp-classic-1",
        dataset_id: "ds-1",
        runs: [],
        runs_total: 0,
        runs_has_more: false,
        runs_next: null,
      },
      isLoading: false,
      isError: false,
      error: null,
      failureReason: null,
    });

    render(<ExperimentDataView />);

    expect(
      screen.getByTestId("classic-experiment-data-view"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("dsx-run-results-view"),
    ).not.toBeInTheDocument();
  });

  it("says so when recorded runs are left out of the original view", async () => {
    const { newestResultsOf } = await vi.importActual<
      typeof import("src/api/develop/runs")
    >("src/api/develop/runs");
    mockUseExperimentDetail.mockReturnValue({
      data: newestResultsOf({
        id: "exp-classic-1",
        dataset_id: "ds-1",
        snapshot_dataset_id: "snap-1",
        opens_in_full_results: false,
        runs: [
          { run_id: "run-1", label: "#1" },
          { run_id: "run-2", label: "#2" },
        ],
        runs_total: 2,
        runs_has_more: false,
        runs_next: null,
      }),
      isLoading: false,
      isError: false,
      error: null,
      failureReason: null,
    });

    render(<ExperimentDataView />);

    expect(
      screen.getByTestId("classic-experiment-data-view"),
    ).toBeInTheDocument();
    expect(screen.getByRole("status")).toHaveTextContent(
      "This view has all of the newest results. 2 recorded runs hold only a part of them and are not shown.",
    );
  });

  it("renders RunResultsView when experiments/v2/<id>/ returns an inline canonical run catalog", () => {
    mockUseExperimentDetail.mockReturnValue({
      data: {
        id: "exp-classic-1",
        dataset_id: "ds-1",
        runs: [{ run_id: "run-1", label: "R1" }],
        runs_total: 1,
        runs_has_more: false,
        runs_next: null,
      },
      isLoading: false,
      isError: false,
      error: null,
      failureReason: null,
    });

    render(<ExperimentDataView />);

    expect(screen.getByTestId("dsx-run-results-view")).toBeInTheDocument();
    expect(
      screen.queryByTestId("classic-experiment-data-view"),
    ).not.toBeInTheDocument();
    // No expected answers were scored: nothing is promised.
    expect(screen.queryByText(/expected answers/)).not.toBeInTheDocument();
  });

  it("opens the scores of the expected answers, which belong to no run", () => {
    mockUseExperimentDetail.mockReturnValue({
      data: {
        id: "exp-classic-1",
        dataset_id: "ds-1",
        snapshot_dataset_id: "snap-1",
        opens_in_full_results: true,
        column_id: "col-expected",
        user_eval_metrics: [{ id: "eval-1", name: "Is JSON" }],
        runs: [{ run_id: "run-1", label: "R1" }],
        runs_total: 1,
        runs_has_more: false,
        runs_next: null,
      },
      isLoading: false,
      isError: false,
      error: null,
      failureReason: null,
    });

    render(<ExperimentDataView />);

    expect(screen.getByTestId("dsx-run-results-view")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Show these scores" }));
    expect(
      screen.getByTestId("classic-experiment-data-view"),
    ).toBeInTheDocument();
    expect(
      screen.queryByTestId("dsx-run-results-view"),
    ).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Back to the runs" }));
    expect(screen.getByTestId("dsx-run-results-view")).toBeInTheDocument();
  });
});
