import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, screen } from "@testing-library/react";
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

vi.mock(
  "src/sections/experiment-detail/experiment-context",
  () => ({
    useExperimentDetailContext: () => ({
      evaluateOpen: false,
      setEvaluateOpen: vi.fn(),
    }),
  }),
);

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
});
