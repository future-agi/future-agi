import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";

const axiosGet = vi.hoisted(() => vi.fn());
const pathsSpy = vi.hoisted(() => vi.fn());
const tracesSpy = vi.hoisted(() => vi.fn());
const routeParams = vi.hoisted(() => ({
  experimentId: "11111111-1111-4111-8111-111111111111",
}));
const searchState = vi.hoisted(() => ({ params: new URLSearchParams("") }));

vi.mock("react-helmet-async", () => ({
  Helmet: () => null,
}));
vi.mock("react-router", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useParams: () => routeParams,
  };
});
vi.mock("react-router-dom", () => ({
  useParams: () => routeParams,
  useSearchParams: () => [searchState.params, vi.fn()],
}));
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
    default: () => (
      <div data-testid="classic-experiment-data-view">
        <div className="ag-center-cols-container">
          <div className="ag-row" />
        </div>
        <button type="button">Add evaluations</button>
      </div>
    ),
  }),
);
vi.mock("src/sections/experiment-detail/results/RunResultsView", () => ({
  default: () => <div data-testid="dsx-run-results-view">DSX grid</div>,
}));
vi.mock("src/sections/experiment-detail/ExperimentRunHistory", () => ({
  default: () => null,
  useExperimentComparison: (allRuns = []) => ({
    history: [],
    runs: allRuns,
    linked: null,
    apart: null,
  }),
}));
vi.mock("src/sections/experiment-detail/results/useResultsUrlState", () => ({
  default: () => ({ baseline: null, patch: vi.fn() }),
  experimentDefaultBaseline: (runIds, requested, pinnedId) => {
    if (requested && runIds.includes(requested)) return requested;
    if (pinnedId && runIds.includes(pinnedId)) return pinnedId;
    return runIds[0] ?? null;
  },
}));
vi.mock("src/sections/common/EvaluationDrawer/EvaluationDrawer", () => ({
  default: () => null,
}));
vi.mock("src/utils/axios", () => ({
  default: { get: axiosGet },
  endpoints: {
    develop: {
      experiment: {
        getExperimentDetails: (id) => `/model-hub/experiments/v2/${id}/`,
        experimentDetail: (id) => `/model-hub/experiment-detail/?id=${id}`,
      },
      datasetRuns: {
        list: (datasetId) => `/model-hub/datasets/${datasetId}/runs/`,
      },
    },
  },
}));
vi.mock("src/sections/experiment-detail/paths/PathsView", () => ({
  default: (props) => {
    pathsSpy(props);
    return (
      <div data-testid="paths-view-real-detail">
        {props.datasetId}:{props.runIds.join(",")}
      </div>
    );
  },
}));
vi.mock("../TracesView", () => ({
  default: (props) => {
    tracesSpy(props);
    return (
      <div data-testid="traces-view-real-detail">
        {props.experimentId}:{props.runId}
      </div>
    );
  },
}));

import {
  CANONICAL_RUN_CATALOG_UNAVAILABLE_MESSAGE,
  fetchExperimentDetail,
  isDatasetRunsCatalogFallback,
  isEmptyInlineRunCatalog,
  readEnvelope,
} from "src/api/develop/runs";
import ExperimentDataView from "src/sections/experiment-detail/ExperimentData/ExperimentDataView";
import ExperimentPaths from "src/pages/dashboard/Develop/ExperimentPaths";
import ExperimentTraces from "../ExperimentTraces";

const EXP_ID = "11111111-1111-4111-8111-111111111111";
const DATASET_ID = "22222222-2222-4222-8222-222222222222";
const RUN_1 = "33333333-3333-4333-8333-333333333331";
const RUN_2 = "33333333-3333-4333-8333-333333333332";

// Real GET /model-hub/experiments/v2/<id>/ payload shape on dev (no inline runs fields).
function devExperimentDetailResponse(overrides = {}) {
  return {
    data: {
      status: true,
      result: {
        id: EXP_ID,
        name: "Prompt experiment",
        dataset_id: DATASET_ID,
        column_id: null,
        experiment_type: "llm",
        status: "completed",
        snapshot_dataset_id: "44444444-4444-4444-8444-444444444444",
        prompt_configs: [],
        agent_configs: [],
        user_eval_metrics: [],
        created_at: "2026-12-18T00:00:00Z",
        ...overrides,
      },
    },
  };
}

function datasetRunsResponse(runs, { pinnedRunId = null } = {}) {
  return {
    data: {
      status: true,
      result: {
        count: runs.length,
        results: runs,
        pinned_run_id: pinnedRunId,
        offset: 0,
        limit: 500,
        has_more: false,
        next: null,
        metric_defs: [],
      },
    },
  };
}

function renderWithQuery(ui) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>{ui}</QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  axiosGet.mockReset();
  pathsSpy.mockClear();
  tracesSpy.mockClear();
  searchState.params = new URLSearchParams("");
});

describe("fetchExperimentDetail run-catalog fallback for dev V2 responses", () => {
  it("loads canonical runs via datasets/<id>/runs/ when experiments/v2/<id>/ omits runs", async () => {
    const runs = [
      { run_id: RUN_1, label: "R1", name: "Prompt A" },
      { run_id: RUN_2, label: "R2", name: "Prompt B" },
    ];
    axiosGet.mockImplementation(async (url) => {
      if (url === `/model-hub/experiments/v2/${EXP_ID}/`) {
        return devExperimentDetailResponse();
      }
      if (url === `/model-hub/datasets/${DATASET_ID}/runs/`) {
        return datasetRunsResponse(runs);
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    const result = readEnvelope(await fetchExperimentDetail(EXP_ID));
    expect(result.dataset_id).toBe(DATASET_ID);
    expect(result.runs).toEqual(runs);
    expect(result.runs_total).toBe(2);
    expect(result.runs_has_more).toBe(false);
    expect(result.runs_catalog_fallback).toBe(true);
    expect(isDatasetRunsCatalogFallback(result)).toBe(true);
    expect(axiosGet).toHaveBeenCalledWith(
      `/model-hub/datasets/${DATASET_ID}/runs/`,
      expect.objectContaining({
        params: expect.objectContaining({
          experiment_id: EXP_ID,
          include: "config,lineage",
          limit: 500,
          offset: 0,
        }),
      }),
    );
  });

  it("ExperimentPaths loads datasetId, runIds, and baselineId against dev detail payload", async () => {
    const runs = [
      { run_id: RUN_1, label: "R1", name: "Prompt A" },
      { run_id: RUN_2, label: "R2", name: "Prompt B" },
    ];
    axiosGet.mockImplementation(async (url) => {
      if (url === `/model-hub/experiments/v2/${EXP_ID}/`) {
        return devExperimentDetailResponse();
      }
      if (url === `/model-hub/datasets/${DATASET_ID}/runs/`) {
        return datasetRunsResponse(runs, { pinnedRunId: RUN_2 });
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    renderWithQuery(<ExperimentPaths />);

    await waitFor(() => {
      expect(pathsSpy).toHaveBeenLastCalledWith({
        datasetId: DATASET_ID,
        experimentId: EXP_ID,
        runIds: [RUN_1, RUN_2],
        runsLoading: false,
        baselineId: RUN_2,
      });
    });
    expect(screen.getByTestId("paths-view-real-detail")).toHaveTextContent(
      `${DATASET_ID}:${RUN_1},${RUN_2}`,
    );
  });

  it("ExperimentTraces loads the run selector and mounts TracesView against dev detail payload", async () => {
    const runs = [
      { run_id: RUN_1, label: "R1", name: "Prompt A" },
      { run_id: RUN_2, label: "R2", name: "Prompt B" },
    ];
    axiosGet.mockImplementation(async (url) => {
      if (url === `/model-hub/experiments/v2/${EXP_ID}/`) {
        return devExperimentDetailResponse();
      }
      if (url === `/model-hub/datasets/${DATASET_ID}/runs/`) {
        return datasetRunsResponse(runs);
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    renderWithQuery(<ExperimentTraces />);

    await waitFor(() => {
      expect(screen.getByTestId("traces-run-select")).toHaveValue(RUN_1);
    });
    expect(screen.getByTestId("traces-view-real-detail")).toHaveTextContent(
      `${EXP_ID}:${RUN_1}`,
    );
    expect(tracesSpy).toHaveBeenCalledWith({
      experimentId: EXP_ID,
      runId: RUN_1,
    });
  });

  it("still throws CANONICAL_RUN_CATALOG_UNAVAILABLE_MESSAGE when fallback fails or dataset_id is absent", async () => {
    axiosGet.mockResolvedValueOnce(
      devExperimentDetailResponse({ dataset_id: null }),
    );
    await expect(fetchExperimentDetail(EXP_ID)).rejects.toThrow(
      CANONICAL_RUN_CATALOG_UNAVAILABLE_MESSAGE,
    );

    axiosGet.mockResolvedValueOnce(
      devExperimentDetailResponse({
        runs_availability: { available: false, status: 503, reason: "down" },
      }),
    );
    await expect(fetchExperimentDetail(EXP_ID)).rejects.toThrow(
      CANONICAL_RUN_CATALOG_UNAVAILABLE_MESSAGE,
    );

    axiosGet
      .mockResolvedValueOnce(devExperimentDetailResponse())
      .mockRejectedValueOnce(new Error("503 Service Unavailable"));
    await expect(fetchExperimentDetail(EXP_ID)).rejects.toThrow(
      CANONICAL_RUN_CATALOG_UNAVAILABLE_MESSAGE,
    );
  });

  it("ExperimentDataView falls back to ClassicExperimentDataView (grid + Add evaluations) when dev V2 detail omits inline runs", async () => {
    axiosGet.mockImplementation(async (url) => {
      if (url === `/model-hub/experiments/v2/${EXP_ID}/`) {
        return devExperimentDetailResponse();
      }
      if (url === `/model-hub/datasets/${DATASET_ID}/runs/`) {
        return datasetRunsResponse([]);
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    renderWithQuery(<ExperimentDataView />);

    await waitFor(() => {
      expect(
        screen.getByTestId("classic-experiment-data-view"),
      ).toBeInTheDocument();
    });
    expect(
      screen.getByRole("button", { name: /^Add evaluations$/i }),
    ).toBeVisible();
    expect(
      screen.queryByTestId("dsx-run-results-view"),
    ).not.toBeInTheDocument();
  });

  it("ExperimentDataView falls back to ClassicExperimentDataView when experiments/v2/<id>/ returns an empty inline catalog", async () => {
    axiosGet.mockImplementation(async (url) => {
      if (url === `/model-hub/experiments/v2/${EXP_ID}/`) {
        return devExperimentDetailResponse({
          runs: [],
          runs_total: 0,
          runs_has_more: false,
          runs_next: null,
        });
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    const result = readEnvelope(await fetchExperimentDetail(EXP_ID));
    expect(isDatasetRunsCatalogFallback(result)).toBe(false);
    expect(isEmptyInlineRunCatalog(result)).toBe(true);

    renderWithQuery(<ExperimentDataView />);

    await waitFor(() => {
      expect(
        screen.getByTestId("classic-experiment-data-view"),
      ).toBeInTheDocument();
    });
    expect(
      screen.getByRole("button", { name: /^Add evaluations$/i }),
    ).toBeVisible();
    expect(
      screen.queryByTestId("dsx-run-results-view"),
    ).not.toBeInTheDocument();
  });

  it("ExperimentDataView renders RunResultsView when experiments/v2/<id>/ returns inline canonical runs", async () => {
    const runs = [{ run_id: RUN_1, label: "R1", name: "Prompt A" }];
    axiosGet.mockImplementation(async (url) => {
      if (url === `/model-hub/experiments/v2/${EXP_ID}/`) {
        return devExperimentDetailResponse({
          runs,
          runs_total: 1,
          runs_has_more: false,
          runs_next: null,
        });
      }
      if (url === `/model-hub/datasets/${DATASET_ID}/runs/`) {
        return datasetRunsResponse(runs);
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    const result = readEnvelope(await fetchExperimentDetail(EXP_ID));
    expect(isDatasetRunsCatalogFallback(result)).toBe(false);

    renderWithQuery(<ExperimentDataView />);

    await waitFor(() => {
      expect(screen.getByTestId("dsx-run-results-view")).toBeInTheDocument();
    });
    expect(
      screen.queryByTestId("classic-experiment-data-view"),
    ).not.toBeInTheDocument();
  });

  it("ExperimentTraces opens the ?baseline= run when ?run= is absent, keeps ?run= ahead of ?baseline=, and ignores baseline=none", async () => {
    const runs = [
      { run_id: RUN_1, label: "R1", name: "Prompt A" },
      { run_id: RUN_2, label: "R2", name: "Prompt B" },
    ];
    axiosGet.mockImplementation(async (url) => {
      if (url === `/model-hub/experiments/v2/${EXP_ID}/`) {
        return devExperimentDetailResponse({
          runs,
          runs_total: 2,
          runs_has_more: false,
          runs_next: null,
        });
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    searchState.params = new URLSearchParams(`baseline=${RUN_2}`);
    renderWithQuery(<ExperimentTraces />);
    await waitFor(() => {
      expect(screen.getByTestId("traces-view-real-detail")).toHaveTextContent(
        `${EXP_ID}:${RUN_2}`,
      );
    });
    cleanup();

    searchState.params = new URLSearchParams(`run=${RUN_1}&baseline=${RUN_2}`);
    renderWithQuery(<ExperimentTraces />);
    await waitFor(() => {
      expect(screen.getByTestId("traces-view-real-detail")).toHaveTextContent(
        `${EXP_ID}:${RUN_1}`,
      );
    });
    cleanup();

    searchState.params = new URLSearchParams("baseline=none");
    renderWithQuery(<ExperimentTraces />);
    await waitFor(() => {
      expect(screen.getByTestId("traces-view-real-detail")).toHaveTextContent(
        `${EXP_ID}:${RUN_1}`,
      );
    });
  });
});
