// OME-146 R3: a 409 on the Compare Summary read is a refusal, not a failure.
// It leads with one plain reason line from the response, keeps "Error 409"
// and the request ID below it for support, and offers Retry only when the
// response says a retry can succeed. Other errors keep their error panel.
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
const LEAD = "These runs can not be compared yet:";

// What the shared API client rejects with: the response body spread onto
// the error, plus its status and the browser-readable request ID.
const rejected = (statusCode, body) => ({
  ...body,
  statusCode,
  transportCode: statusCode >= 500 ? "ERR_BAD_RESPONSE" : "ERR_BAD_REQUEST",
  responseHeaders: { "x-request-id": "req-409-7" },
});

const envelope = (patch = {}) => ({
  type: "refusal",
  kind: "input",
  code: "RUNS_NOT_COMPARABLE",
  cause: "Run #2 has no evaluator in common with the baseline.",
  next: "Pick runs scored by the same evaluator.",
  ...patch,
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

function renderCompareSummary() {
  return renderWithRouter(
    <Routes>
      <Route
        path="/dashboard/develop/:dataset/compare/summary"
        element={
          <ExperimentAnalysisView
            datasetId={DATASET}
            runIds={[RUN_A, RUN_B]}
            baselineId={RUN_A}
            mode="compare"
          />
        }
      />
    </Routes>,
    { route: `/dashboard/develop/${DATASET}/compare/summary` },
  );
}

const retryButton = () => screen.queryByRole("button", { name: /Retry/ });

describe("OME-146 R3 Compare Summary 409 refusal", () => {
  it("leads with the envelope cause, shows the next step, then Error 409 and the request ID, with no Retry", () => {
    const message = "Runs are not comparable.";
    failWith(rejected(409, { message, detail: message, error: envelope() }));
    renderCompareSummary();

    const card = screen.getByTestId("summary-refusal");
    const reason = within(card).getByText(
      `${LEAD} run #2 has no evaluator in common with the baseline.`,
    );
    const next = within(card).getByText(
      "Pick runs scored by the same evaluator.",
    );
    const support = within(card).getByText("Error 409 · Request ID req-409-7");
    // Reason first, then the next step, then the support line.
    expect(
      reason.compareDocumentPosition(next) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      next.compareDocumentPosition(support) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    // A neutral refusal card, not the error panel and its warning icon.
    expect(screen.queryByTestId("summary-error")).toBeNull();
    expect(screen.queryByTestId("summary-error-icon")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByText("These runs can't be compared")).toBeNull();
    expect(retryButton()).toBeNull();
  });

  it("reads the envelope from an axios response body too", () => {
    failWith({
      statusCode: 409,
      response: {
        status: 409,
        data: { error: envelope({ cause: "Mixed dataset versions." }) },
        headers: { "x-request-id": "req-axios" },
      },
    });
    renderCompareSummary();

    const card = screen.getByTestId("summary-refusal");
    expect(
      within(card).getByText(`${LEAD} mixed dataset versions.`),
    ).toBeVisible();
    expect(
      within(card).getByText("Error 409 · Request ID req-axios"),
    ).toBeVisible();
    expect(retryButton()).toBeNull();
  });

  it("uses the legacy detail as the reason when there is no envelope, with no Retry", () => {
    const detail = "These runs share no evaluator.";
    failWith(rejected(409, { detail, message: detail, result: detail }));
    renderCompareSummary();

    const card = screen.getByTestId("summary-refusal");
    expect(
      within(card).getByText(`${LEAD} these runs share no evaluator.`),
    ).toBeVisible();
    expect(
      within(card).getByText("Error 409 · Request ID req-409-7"),
    ).toBeVisible();
    expect(screen.queryByTestId("summary-error")).toBeNull();
    expect(retryButton()).toBeNull();
  });

  it("keeps the incomplete-evidence refusal deterministic, with no Retry", () => {
    const detail =
      "Immutable run evidence is incomplete or incompatible with analysis.";
    failWith(rejected(409, { detail, message: detail, result: detail }));
    renderCompareSummary();

    const card = screen.getByTestId("summary-refusal");
    expect(within(card).getByText(new RegExp(`^${LEAD}`))).toBeVisible();
    expect(retryButton()).toBeNull();
  });

  it("offers Retry when the envelope says a retry can succeed", () => {
    failWith(
      rejected(409, {
        error: envelope({
          code: "RUNS_STILL_SETTLING",
          cause: "Run #2 is still being scored.",
          next: "Retry in a moment.",
          retryable: true,
        }),
      }),
    );
    renderCompareSummary();

    const card = screen.getByTestId("summary-refusal");
    expect(
      within(card).getByText(`${LEAD} run #2 is still being scored.`),
    ).toBeVisible();
    fireEvent.click(within(card).getByRole("button", { name: /Retry/ }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it("shows a cause or next with internal detail as the fallback sentences", () => {
    failWith(
      rejected(409, {
        error: envelope({
          code: "EXPERIMENT_RUNS_NOT_COMPARABLE",
          cause: "DB::Exception: SELECT run_id FROM evals failed.",
          next: "Traceback (most recent call last): KeyError",
        }),
      }),
    );
    renderCompareSummary();

    const card = screen.getByTestId("summary-refusal");
    expect(
      within(card).getByText(
        `${LEAD} the recorded results for these runs are incomplete or cannot be lined up.`,
      ),
    ).toBeVisible();
    expect(
      within(card).getByText(
        "Pick runs that share the same dataset version, trial plan and evaluators, then compare them again.",
      ),
    ).toBeVisible();
    expect(screen.queryByText(/DB::|SELECT|Traceback/)).toBeNull();
  });

  it("keeps a showable legacy detail when the envelope cause is over the cap", () => {
    const detail = "These runs share no evaluator.";
    failWith(
      rejected(409, {
        detail,
        error: envelope({ cause: "r".repeat(241) }),
      }),
    );
    renderCompareSummary();

    const card = screen.getByTestId("summary-refusal");
    expect(
      within(card).getByText(`${LEAD} these runs share no evaluator.`),
    ).toBeVisible();
  });

  it("shows the fallback reason for a legacy detail with query text", () => {
    const detail = "Refused: SELECT * FROM model_hub_experiment";
    failWith(rejected(409, { detail, message: detail, result: detail }));
    renderCompareSummary();

    const card = screen.getByTestId("summary-refusal");
    expect(
      within(card).getByText(
        `${LEAD} the recorded results for these runs are incomplete or cannot be lined up.`,
      ),
    ).toBeVisible();
    expect(screen.queryByText(/SELECT/)).toBeNull();
  });

  it("keeps the 503 error panel and its Retry unchanged", () => {
    const message = "Service unavailable.";
    failWith(rejected(503, { message, detail: message }));
    renderCompareSummary();

    expect(screen.queryByTestId("summary-refusal")).toBeNull();
    const panel = screen.getByTestId("summary-error");
    expect(within(panel).getByText("Temporarily unavailable")).toBeVisible();
    expect(
      within(panel).getByText(
        "The analysis could not be read just now. Retry in a moment.",
      ),
    ).toBeVisible();
    expect(screen.getByTestId("summary-error-icon")).toBeInTheDocument();
    fireEvent.click(within(panel).getByRole("button", { name: "Retry" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });
});
