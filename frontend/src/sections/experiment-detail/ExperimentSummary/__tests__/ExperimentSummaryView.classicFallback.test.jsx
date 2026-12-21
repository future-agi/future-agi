import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { shouldUseClassicSummaryFallback } from "src/api/develop/runs";
import ClassicExperimentSummary from "src/sections/experiment-detail-classic/ClassicExperimentSummary";
import { OTHER_EXPERIMENTS_COPY } from "src/sections/develop-detail/ExperimentTabClassic/otherExperimentsCopy";
import ExperimentSummaryView from "../ExperimentSummaryView";

const http = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: http,
  endpoints: {
    develop: {
      experiment: {
        getExperimentDetails: (id) => `/model-hub/experiments/v2/${id}/`,
        getSummary: (id) => `/model-hub/experiments/v2/${id}/stats/`,
      },
      datasetRuns: {
        list: (datasetId) => `/model-hub/datasets/${datasetId}/runs/`,
      },
    },
  },
}));

vi.mock("../SummaryEvaluators", () => ({ default: () => null }));
/* eslint-disable react/prop-types */
vi.mock("../Analysis/ExperimentAnalysisView", () => ({
  default: ({ runIds, experimentRunCount, snapshotDatasetId }) => (
    <div
      data-testid="dsx-analysis-view"
      data-snapshot-dataset-id={
        snapshotDatasetId === null ? "null" : snapshotDatasetId ?? "undefined"
      }
    >
      {JSON.stringify({ runIds, experimentRunCount })}
    </div>
  ),
}));
vi.mock("../ExperimentSummaryTable", () => ({
  default: ({ rows, columns }) => (
    <div data-testid="classic-summary-table">
      {JSON.stringify({
        rowNames: (rows ?? []).map(
          (r) => r.experiment_dataset_name ?? r.experimentDatasetName,
        ),
        colFields: (columns ?? []).map((c) => c.field),
        rows,
      })}
    </div>
  ),
}));
vi.mock("../ExperimentSummaryChart/SpiderChartExperiment", () => ({
  default: ({ series, metrics }) => (
    <div data-testid="classic-spider-chart">
      {JSON.stringify({
        series: (series ?? []).map((s) => s.label),
        metrics: (metrics ?? []).map((m) => m.name),
      })}
    </div>
  ),
}));
vi.mock("../ExperimentEvaluationChart", () => ({
  default: ({ col }) => <div data-testid="classic-eval-chart">{col?.name}</div>,
}));
vi.mock("../ChooseWinnerDrawer", () => ({ default: () => null }));
vi.mock("src/sections/experiment-detail-classic/ClassicSummaryActions", () => ({
  default: () => <div data-testid="classic-summary-actions" />,
}));
/* eslint-enable react/prop-types */

const EXP_ID = "11111111-1111-4111-8111-111111111111";
const DATASET_ID = "22222222-2222-4222-8222-222222222222";
const SNAPSHOT_ID = "33333333-3333-4333-8333-333333333333";

const clients = [];

const envelope = (result) => ({ data: { status: true, result } });

function renderSummary(element = <ExperimentSummaryView />) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: Infinity } },
  });
  clients.push(client);
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter
        initialEntries={[`/dashboard/develop/experiment/${EXP_ID}/summary`]}
      >
        <Routes>
          <Route
            path="/dashboard/develop/experiment/:experimentId/summary"
            element={element}
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  http.get.mockReset();
});

afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
});

describe("ExperimentSummaryView classic fallback for wizard-created V2 experiments", () => {
  it("routes empty inline canonical catalogs with a snapshot_dataset_id to ClassicExperimentSummary and displays classic stats rows", async () => {
    const wizardDetail = {
      id: EXP_ID,
      name: "Wizard V2 Experiment",
      dataset_id: DATASET_ID,
      snapshot_dataset_id: SNAPSHOT_ID,
      status: "Completed",
      runs: [],
      runs_total: 0,
      runs_has_more: false,
      runs_next: null,
      runs_availability: { available: true },
    };
    const statsPayload = {
      column_config: [
        {
          name: "Accuracy",
          status: "Completed",
          output_type: "score",
          eval_template_id: "eval-1",
        },
      ],
      table_data: [
        {
          dataset_id: "edt-1",
          experiment_dataset_name: "Prompt A-gpt-4o-mini",
          average_response_time: 1.25,
          prompt_token: 120,
          completion_token: 45,
          total_token: 165,
          Accuracy: 87.5,
          rank: null,
        },
        {
          dataset_id: "edt-2",
          experiment_dataset_name: "Prompt B-gpt-4o",
          average_response_time: 1.8,
          prompt_token: 130,
          completion_token: 60,
          total_token: 190,
          Accuracy: 92.0,
          rank: null,
        },
      ],
      metadata: { is_winner_chosen: false },
    };

    expect(shouldUseClassicSummaryFallback(wizardDetail)).toBe(true);

    http.get.mockImplementation(async (url) => {
      if (url === `/model-hub/experiments/v2/${EXP_ID}/`) {
        return envelope(wizardDetail);
      }
      if (url === `/model-hub/experiments/v2/${EXP_ID}/stats/`) {
        return envelope(statsPayload);
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    renderSummary();

    const table = await screen.findByTestId("classic-summary-table");
    const parsed = JSON.parse(table.textContent);
    expect(parsed.rowNames).toEqual([
      "Prompt A-gpt-4o-mini",
      "Prompt B-gpt-4o",
    ]);
    expect(parsed.rows[0].Accuracy).toBe(87.5);
    expect(parsed.rows[1].Accuracy).toBe(92.0);
    expect(screen.getByTestId("classic-spider-chart")).toBeInTheDocument();
    expect(screen.getByTestId("classic-eval-chart")).toHaveTextContent(
      "Accuracy",
    );
    expect(screen.queryByTestId("dsx-analysis-view")).not.toBeInTheDocument();
  });

  it("keeps V2 ExperimentAnalysisView when experiments/v2/<id>/ returns canonical ExperimentRun rows", async () => {
    const canonicalDetail = {
      id: EXP_ID,
      name: "Canonical V2 Experiment",
      dataset_id: DATASET_ID,
      snapshot_dataset_id: SNAPSHOT_ID,
      status: "Completed",
      runs: [{ run_id: "run-1", label: "#1" }],
      runs_total: 1,
      runs_has_more: false,
      runs_next: null,
      runs_availability: { available: true },
    };

    expect(shouldUseClassicSummaryFallback(canonicalDetail)).toBe(false);

    http.get.mockImplementation(async (url) => {
      if (url === `/model-hub/experiments/v2/${EXP_ID}/`) {
        return envelope(canonicalDetail);
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    renderSummary();

    const analysis = await screen.findByTestId("dsx-analysis-view");
    expect(analysis).toHaveAttribute("data-snapshot-dataset-id", SNAPSHOT_ID);
    expect(JSON.parse(analysis.textContent)).toEqual({
      runIds: ["run-1"],
      experimentRunCount: 1,
    });
    expect(
      screen.queryByTestId("classic-summary-table"),
    ).not.toBeInTheDocument();
  });

  it("keeps ExperimentAnalysisView for snapshot-less empty DSX experiments instead of requesting v2 stats", async () => {
    const emptyExternalDetail = {
      id: EXP_ID,
      name: "External Empty Experiment",
      dataset_id: DATASET_ID,
      snapshot_dataset_id: null,
      status: "NotStarted",
      runs: [],
      runs_total: 0,
      runs_has_more: false,
      runs_next: null,
      runs_availability: { available: true },
    };

    expect(shouldUseClassicSummaryFallback(emptyExternalDetail)).toBe(false);

    http.get.mockImplementation(async (url) => {
      if (url === `/model-hub/experiments/v2/${EXP_ID}/`) {
        return envelope(emptyExternalDetail);
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    renderSummary();

    const analysis = await screen.findByTestId("dsx-analysis-view");
    expect(analysis).toHaveAttribute("data-snapshot-dataset-id", "null");
    expect(JSON.parse(analysis.textContent)).toEqual({
      runIds: [],
      experimentRunCount: 0,
    });
    expect(
      screen.queryByTestId("classic-summary-table"),
    ).not.toBeInTheDocument();
  });

  it("passes snapshotDatasetId=null to ExperimentAnalysisView for snapshot-less experiments with canonical runs", async () => {
    const snapshotlessCanonicalDetail = {
      id: EXP_ID,
      name: "External Multi-Run Experiment",
      dataset_id: DATASET_ID,
      snapshot_dataset_id: null,
      status: "Completed",
      runs: [
        { run_id: "run-1", label: "#1" },
        { run_id: "run-2", label: "#2" },
      ],
      runs_total: 2,
      runs_has_more: false,
      runs_next: null,
      runs_availability: { available: true },
    };

    http.get.mockImplementation(async (url) => {
      if (url === `/model-hub/experiments/v2/${EXP_ID}/`) {
        return envelope(snapshotlessCanonicalDetail);
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    renderSummary();

    const analysis = await screen.findByTestId("dsx-analysis-view");
    expect(analysis).toHaveAttribute("data-snapshot-dataset-id", "null");
    expect(JSON.parse(analysis.textContent)).toEqual({
      runIds: ["run-1", "run-2"],
      experimentRunCount: 2,
    });
  });

  it("waits for experiment detail before requesting v2 stats in ClassicExperimentSummary", async () => {
    let resolveDetail;
    const pendingDetail = new Promise((resolve) => {
      resolveDetail = resolve;
    });
    const detailWithSnapshot = {
      id: EXP_ID,
      name: "Wizard V2 Experiment",
      dataset_id: DATASET_ID,
      snapshot_dataset_id: SNAPSHOT_ID,
      status: "Completed",
      runs: [],
      runs_total: 0,
      runs_has_more: false,
      runs_next: null,
    };
    const statsPayload = {
      column_config: [{ name: "Accuracy", output_type: "score" }],
      table_data: [
        {
          dataset_id: "edt-1",
          experiment_dataset_name: "Prompt A-gpt-4o-mini",
          Accuracy: 87.5,
        },
      ],
      metadata: { is_winner_chosen: false },
    };

    http.get.mockImplementation((url) => {
      if (url === `/model-hub/experiments/v2/${EXP_ID}/`) {
        return pendingDetail;
      }
      if (url === `/model-hub/experiments/v2/${EXP_ID}/stats/`) {
        return Promise.resolve(envelope(statsPayload));
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    renderSummary(<ClassicExperimentSummary />);

    await waitFor(() =>
      expect(http.get).toHaveBeenCalledWith(
        `/model-hub/experiments/v2/${EXP_ID}/`,
        expect.objectContaining({ signal: expect.anything() }),
      ),
    );
    expect(
      http.get.mock.calls.filter(
        ([url]) => url === `/model-hub/experiments/v2/${EXP_ID}/stats/`,
      ),
    ).toHaveLength(0);

    await act(async () => {
      resolveDetail(envelope(detailWithSnapshot));
    });

    const table = await screen.findByTestId("classic-summary-table");
    expect(JSON.parse(table.textContent).rowNames).toEqual([
      "Prompt A-gpt-4o-mini",
    ]);
  });

  it("shows no-summary text and skips v2 stats in ClassicExperimentSummary when snapshot_dataset_id is null", async () => {
    const detailWithoutSnapshot = {
      id: EXP_ID,
      name: "Sample Experiment",
      dataset_id: DATASET_ID,
      snapshot_dataset_id: null,
      status: "Completed",
      runs: [],
      runs_total: 0,
      runs_has_more: false,
      runs_next: null,
    };

    http.get.mockImplementation(async (url) => {
      if (url === `/model-hub/experiments/v2/${EXP_ID}/`) {
        return envelope(detailWithoutSnapshot);
      }
      throw new Error(`Unexpected GET ${url}`);
    });

    renderSummary(<ClassicExperimentSummary />);

    const notice = await screen.findByTestId("summary-not-available");
    expect(notice).toHaveTextContent(OTHER_EXPERIMENTS_COPY.summaryNotAvailable);
    expect(http.get.mock.calls.map(([url]) => url)).toEqual([
      `/model-hub/experiments/v2/${EXP_ID}/`,
    ]);
  });
});
