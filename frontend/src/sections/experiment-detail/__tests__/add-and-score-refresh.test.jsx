// Add and score (and Update and re-score) on a finished experiment: the
// server marks the experiment Running while it scores and leaves every run
// Completed. The Data tab must show the new scores when they land, without a
// reload, and stop reading once the experiment has ended. The header, the
// Data tab, the Evaluations drawer, its confirm and every read are the real
// ones over a stand-in server; only the grid's drawing and the evaluation
// picker are replaced.
/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const EXP = "exp-1";
const DS = "ds-1";
const RUN = "run-1";

const server = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  status: "Completed",
  column: false,
  scored: false,
  picked: null,
}));

vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: server.get, post: server.post },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({ data: [{ datasetId: "ds-1", name: "T" }] }),
}));
vi.mock("src/api/develop/r2", () => ({
  useMatrix: () => ({ data: { rows: [] } }),
  useRunConfigs: () => ({ data: { results: [] } }),
}));
vi.mock("src/api/develop/eval-movement", () => ({
  useEvalMovementRefusal: () => false,
}));
vi.mock("src/sections/common/Access/useDatasetAccess", () => ({
  default: () => ({ can: { view: true, edit: true, run: true }, view: null }),
}));
vi.mock("src/sections/common/Datasets/datasetKind", () => ({
  useDatasetKind: () => ({ kind: "rows" }),
}));
vi.mock("src/sections/common/ux/toast", async (original) => ({
  ...(await original()),
  default: vi.fn(),
  notify: vi.fn(),
}));
vi.mock("src/sections/common/Runs/RunPickerPopover", () => ({
  default: () => null,
}));
vi.mock("../iterate/IterateButton", () => ({
  default: () => null,
  iterateDoorHref: () => "/x",
}));
vi.mock("../DevelopExperimentSelect", async (original) => ({
  ...(await original()),
  default: () => <span>Ticket triage</span>,
}));
vi.mock("../experiment-context", () => ({
  useExperimentDetailContext: () => ({
    evaluateOpen: true,
    setEvaluateOpen: () => {},
  }),
}));
// Not on this path, and pdf.js does not load in jsdom.
vi.mock("src/components/PdfDocumentPreview", () => ({ default: () => null }));
vi.mock(
  "src/sections/experiment-detail-classic/ExperimentData/ClassicExperimentDataView",
  () => ({ default: () => null }),
);
// The grid's drawing: the real results read, one line per row.
vi.mock("../results/RunResultsView", async () => {
  const { useRunResults } = await import("src/api/develop/run-results");
  return {
    default: function Grid({ datasetId, runIds }) {
      const { data } = useRunResults(datasetId, { runIds });
      return (
        <div data-testid="grid">
          {(data?.rows ?? []).map((r) => r.score).join()}
        </div>
      );
    },
  };
});
vi.mock("src/sections/common/EvalPicker", () => ({
  EvalPickerDrawer: ({ onEvalAdded }) => (
    <button
      type="button"
      onClick={() => {
        Promise.resolve(onEvalAdded?.(server.picked)).catch(() => {});
      }}
    >
      Pick evaluation
    </button>
  ),
}));
vi.mock(
  "src/sections/common/EvaluationDrawer/EvaluationsSelectionGrid",
  () => ({
    default: () => null,
  }),
);
vi.mock("src/sections/common/EvaluationDrawer/EvaluationMappingForm", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/EvaluationDrawer/CustomEvalsForm", () => ({
  default: () => null,
}));

import { endpoints } from "src/utils/axios";
import ExperimentRow from "../ExperimentRow";
import ExperimentDataView from "../ExperimentData/ExperimentDataView";

const DETAIL_URL = endpoints.develop.experiment.getExperimentDetails(EXP);
const RESULTS_URL = endpoints.develop.datasetRuns.results(DS);

const ok = (result) => ({ data: { status: true, result } });
// The run ended long ago and stays Completed while its outputs are scored.
const run = {
  run_id: RUN,
  experiment_id: EXP,
  label: "#1A",
  status: "Completed",
  completed_at: "2026-01-01T00:00:00Z",
  progress: { total: 1, done: 1, errors: 0, status: "Completed" },
};
const detail = () =>
  ok({
    id: EXP,
    name: "Ticket triage",
    dataset_id: DS,
    status: server.status,
    runs: [run],
    runs_total: 1,
    runs_has_more: false,
  });
const cell = () => {
  if (!server.column) return "no column";
  return server.scored ? "Passed" : "Not scored";
};
const results = (score = cell()) =>
  ok({
    total: 1,
    rows: [{ example_id: "row-1", score }],
    pagination: { page: 0, has_more: false, next: null },
    scope: { complete: true, selection_id: "s" },
    summary: { runs: [run] },
  });
const readsOf = (url) =>
  server.get.mock.calls.filter(([called]) => called === url).length;
const wait = (ms) =>
  new Promise((resolve) => {
    setTimeout(resolve, ms);
  });

let client;
beforeEach(() => {
  Object.assign(server, { status: "Completed", column: false, scored: false });
  server.picked = {
    name: "quality",
    templateId: "t-1",
    bindingPayload: { name: "quality", template_id: "t-1", config: {} },
  };
  server.get.mockReset().mockImplementation(async (url) => {
    if (url === DETAIL_URL) return detail();
    if (url === RESULTS_URL) return results();
    if (url === endpoints.develop.datasetRuns.list(DS))
      return ok({ count: 0, results: [], offset: 0, has_more: false });
    return ok({ evals: [] });
  });
  // As the server: the experiment is Running before the request answers.
  server.post.mockReset().mockImplementation(async () => {
    Object.assign(server, { status: "Running", column: true });
    return ok({ message: "Evaluation added successfully", eval_id: "e-1" });
  });
});
afterEach(() => {
  cleanup();
  client.clear();
});

async function scoreFromDrawer(confirm) {
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 5000 } },
  });
  render(
    <ThemeProvider
      theme={createTheme({
        palette: palette("light"),
        customShadows: { drawer: "none" },
      })}
    >
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={[`/experiment/${EXP}/data`]}>
          <Routes>
            <Route
              path="/experiment/:experimentId/data"
              element={
                <>
                  <ExperimentRow />
                  <ExperimentDataView />
                </>
              }
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  );
  await waitFor(() =>
    expect(screen.getByTestId("grid")).toHaveTextContent("no column"),
  );
  fireEvent.click(screen.getByText("Pick evaluation"));
  fireEvent.click(await screen.findByRole("button", { name: confirm }));
  await waitFor(() => expect(server.post).toHaveBeenCalledTimes(1));
}

it.each([
  ["Add and score", {}, endpoints.develop.experiment.addEval(EXP)],
  [
    "Update and re-score",
    { userEvalId: "e-1" },
    endpoints.develop.eval.editEval(DS, "e-1"),
  ],
])(
  "%s shows the scores when they land, then stops reading",
  async (confirm, extra, url) => {
    Object.assign(server.picked, extra);
    await scoreFromDrawer(confirm);
    expect(server.post.mock.calls[0][0]).toBe(url);
    // The new column shows at once, still without a score.
    await waitFor(() =>
      expect(screen.getByTestId("grid")).toHaveTextContent("Not scored"),
    );

    Object.assign(server, { status: "Completed", scored: true });
    await waitFor(
      () => expect(screen.getByTestId("grid")).toHaveTextContent("Passed"),
      { timeout: 6000 },
    );

    const reads = [readsOf(RESULTS_URL), readsOf(DETAIL_URL)];
    await wait(2500);
    expect([readsOf(RESULTS_URL), readsOf(DETAIL_URL)]).toEqual(reads);
  },
);

it("shows partial scores while the experiment is still scoring", async () => {
  await scoreFromDrawer("Add and score");
  await waitFor(() =>
    expect(screen.getByTestId("grid")).toHaveTextContent("Not scored"),
  );

  server.scored = true;
  await waitFor(
    () => expect(screen.getByTestId("grid")).toHaveTextContent("Passed"),
    { timeout: 6000 },
  );
  expect(server.status).toBe("Running");
});

it("shows the scores of an evaluator that ends before the status is read", async () => {
  // The results are read before the scores land and the detail after: it
  // never says Running, so nothing polls.
  const answer = server.get.getMockImplementation();
  server.get.mockImplementation(async (url) => {
    if (url === DETAIL_URL && server.column) {
      await wait(50);
      Object.assign(server, { status: "Completed", scored: true });
    }
    return answer(url);
  });
  await scoreFromDrawer("Add and score");

  await waitFor(() =>
    expect(screen.getByTestId("grid")).toHaveTextContent("Passed"),
  );
});
