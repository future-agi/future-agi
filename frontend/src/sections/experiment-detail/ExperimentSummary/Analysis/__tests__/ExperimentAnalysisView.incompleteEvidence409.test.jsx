// OME-984 / OME-1212: when the analysis endpoint returns 409 with code
// incomplete_run_evidence, Retry cannot succeed. The Summary shows the
// existing incomplete-evidence sentence, names the runs and offers the narrow
// action ONLY when server details name them (never guessing from catalog
// provenance, and never showing raw IDs — A6), and keeps Retry for other errors.
import React from "react";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  renderWithRouter,
  screen,
  within,
} from "src/utils/test-utils";
import {
  INCOMPLETE_EVIDENCE_CODE,
  INCOMPLETE_EVIDENCE_LINE,
  isIncompleteAnalysisEvidence,
} from "src/api/develop/analysisEvidence";
import ExperimentAnalysisView from "../ExperimentAnalysisView";

const hooks = vi.hoisted(() => ({ analysis: vi.fn(), stats: vi.fn() }));
vi.mock("src/api/develop/analysis", async (importOriginal) => ({
  ...(await importOriginal()),
  useRunAnalysis: hooks.analysis,
}));
vi.mock("src/api/develop/experiment-stats", async (importOriginal) => ({
  ...(await importOriginal()),
  useExperimentStats: hooks.stats,
}));

const DATASET = "11111111-1111-4111-8111-111111111111";
const RUN_A = "33333333-3333-4333-8333-333333333333";
const RUN_B = "44444444-4444-4444-8444-444444444444";
const RUN_C = "55555555-5555-4555-8555-555555555555";
const MESSAGE = "Immutable provenance unavailable; use classic results.";

const incompleteConflict = (extra = {}) => ({
  status: false,
  type: "conflict",
  code: INCOMPLETE_EVIDENCE_CODE,
  detail: MESSAGE,
  message: MESSAGE,
  error: MESSAGE,
  result: MESSAGE,
  statusCode: 409,
  transportCode: "ERR_BAD_REQUEST",
  responseHeaders: { "x-request-id": "req-incomplete-1" },
  ...extra,
});

let refetch;
function failWith(error) {
  hooks.analysis.mockReturnValue({
    data: undefined,
    isLoading: false,
    isFetching: false,
    isError: true,
    error,
    refetch,
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  refetch = vi.fn();
  hooks.stats.mockReturnValue({
    data: undefined,
    isPending: false,
    isLoading: false,
    isError: false,
    refetch: vi.fn(),
  });
});
afterEach(cleanup);

function renderSummary({
  mode = "compare",
  runIds = [RUN_A, RUN_B],
  runs,
  onNarrowRuns,
} = {}) {
  const path =
    mode === "compare"
      ? "/dashboard/develop/:dataset/compare/summary"
      : "/dashboard/develop/experiment/:experimentId/summary";
  const route =
    mode === "compare"
      ? `/dashboard/develop/${DATASET}/compare/summary`
      : "/dashboard/develop/experiment/E1/summary";
  return renderWithRouter(
    <Routes>
      <Route
        path={path}
        element={
          <ExperimentAnalysisView
            datasetId={DATASET}
            runIds={runIds}
            baselineId={RUN_A}
            mode={mode}
            runs={runs}
            onNarrowRuns={onNarrowRuns}
          />
        }
      />
    </Routes>,
    { route },
  );
}

describe("incomplete run evidence 409 handling", () => {
  it("names the runs lacking complete evidence with the narrow action and no Retry", () => {
    const onNarrowRuns = vi.fn();
    failWith(
      incompleteConflict({
        details: {
          incomplete_run_ids: [RUN_B],
          incomplete_runs: ["Legacy run (#2)"],
        },
      }),
    );
    renderSummary({
      runIds: [RUN_A, RUN_B, RUN_C],
      runs: [
        { run_id: RUN_A, label: "#1", name: "Baseline" },
        { run_id: RUN_B, label: "#2", name: "Legacy run" },
        { run_id: RUN_C, label: "#3", name: "Candidate" },
      ],
      onNarrowRuns,
    });

    const card = screen.getByTestId("summary-refusal");
    expect(within(card).getByText(INCOMPLETE_EVIDENCE_LINE)).toBeVisible();
    expect(
      within(card).getByText("Runs without complete evidence: Legacy run (#2)."),
    ).toBeVisible();
    expect(card.textContent).not.toContain("can not be compared yet");
    expect(card.textContent).not.toContain(RUN_B);
    expect(screen.queryByRole("button", { name: /Retry/ })).toBeNull();

    const narrow = within(card).getByRole("button", {
      name: "Compare runs with complete evidence",
    });
    fireEvent.click(narrow);
    expect(onNarrowRuns).toHaveBeenCalledWith([RUN_A, RUN_C]);
  });

  it("maps server incomplete run ids to human labels from the runs prop without showing raw ids", () => {
    failWith(
      incompleteConflict({
        details: {
          incomplete_run_ids: [RUN_B, RUN_C],
        },
      }),
    );
    renderSummary({
      runIds: [RUN_A, RUN_B, RUN_C],
      runs: [
        { run_id: RUN_A, label: "#1", name: "Good run" },
        { run_id: RUN_B, label: "#2", name: "Older run" },
        { run_id: RUN_C, label: RUN_C, name: RUN_C },
      ],
    });

    const card = screen.getByTestId("summary-refusal");
    expect(within(card).getByText(INCOMPLETE_EVIDENCE_LINE)).toBeVisible();
    expect(
      within(card).getByText("Runs without complete evidence: Older run (#2)."),
    ).toBeVisible();
    expect(card.textContent).not.toContain(RUN_B);
    expect(card.textContent).not.toContain(RUN_C);
    expect(screen.queryByRole("button", { name: /Retry/ })).toBeNull();
  });

  it("shows only the existing incomplete-evidence sentence with no narrow action when the server sends no details", () => {
    const onNarrowRuns = vi.fn();
    failWith(incompleteConflict());
    renderSummary({
      mode: "compare",
      runIds: [RUN_A, RUN_B, RUN_C],
      runs: [
        { run_id: RUN_A, label: "#1", name: "Baseline" },
        {
          run_id: RUN_B,
          label: "#2",
          name: "Classic import",
          availability: {
            provenance: "Immutable run plan unavailable; open classic results.",
          },
        },
        { run_id: RUN_C, label: "#3", name: "Candidate" },
      ],
      onNarrowRuns,
    });

    const card = screen.getByTestId("summary-refusal");
    expect(within(card).getByText(INCOMPLETE_EVIDENCE_LINE)).toBeVisible();
    expect(card.textContent).not.toContain("Runs without complete evidence:");
    expect(card.textContent).not.toContain("Classic import");
    expect(card.textContent).not.toContain("can not be compared yet");
    expect(card.textContent).not.toContain("one or more selected runs");
    expect(
      screen.queryByRole("button", {
        name: "Compare runs with complete evidence",
      }),
    ).toBeNull();
    expect(screen.queryByRole("button", { name: /Retry/ })).toBeNull();
  });

  it("shows the no-Retry incomplete-evidence refusal on Experiment Summary for incomplete_run_evidence 409", () => {
    failWith(
      incompleteConflict({
        details: {
          incomplete_run_ids: [RUN_B],
          incomplete_runs: ["Legacy run (#2)"],
        },
      }),
    );
    renderSummary({
      mode: "experiment",
      runs: [
        { run_id: RUN_A, label: "#1", name: "Baseline" },
        { run_id: RUN_B, label: "#2", name: "Legacy run" },
      ],
    });

    const card = screen.getByTestId("summary-refusal");
    expect(within(card).getByText(INCOMPLETE_EVIDENCE_LINE)).toBeVisible();
    expect(
      within(card).getByText("Runs without complete evidence: Legacy run (#2)."),
    ).toBeVisible();
    expect(screen.queryByTestId("summary-error")).toBeNull();
    expect(screen.queryByRole("button", { name: /Retry/ })).toBeNull();
  });

  it("keeps Retry for other errors on Compare Summary and Experiment Summary", () => {
    failWith({
      statusCode: 503,
      code: "service_unavailable",
      detail: "Analysis evidence is temporarily unavailable. Retry later.",
      message: "Analysis evidence is temporarily unavailable. Retry later.",
      responseHeaders: { "x-request-id": "req-503-1" },
    });
    const compareView = renderSummary({ mode: "compare" });
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(refetch).toHaveBeenCalledTimes(1);
    compareView.unmount();

    failWith({
      statusCode: 409,
      code: "error",
      detail: "Run is not on the selected dataset",
      message: "Run is not on the selected dataset",
      responseHeaders: { "x-request-id": "req-409-other" },
    });
    renderSummary({ mode: "experiment" });
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(refetch).toHaveBeenCalledTimes(2);
  });

  it("does not widen isIncompleteAnalysisEvidence beyond its previous message check", () => {
    expect(
      isIncompleteAnalysisEvidence({
        statusCode: 409,
        message:
          "Immutable run evidence is incomplete or incompatible with analysis.",
      }),
    ).toBe(true);
    expect(
      isIncompleteAnalysisEvidence({
        statusCode: 409,
        code: INCOMPLETE_EVIDENCE_CODE,
        message: "Immutable provenance unavailable; use classic results.",
      }),
    ).toBe(false);
    expect(
      isIncompleteAnalysisEvidence({
        response: {
          status: 409,
          data: {
            code: INCOMPLETE_EVIDENCE_CODE,
            message:
              "Immutable run evidence is incomplete or incompatible with analysis.",
          },
        },
      }),
    ).toBe(false);
  });
});
