import React from "react";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { SnackbarProvider } from "notistack";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { palette } from "src/theme/palette";
import { handleError } from "src/utils/queryErrorHandler";
import { afterEach, expect, it, vi } from "vitest";
import MatrixView from "../matrix/MatrixView";
import RunResultsView from "../results/RunResultsView";

const { get, enqueueSnackbar } = vi.hoisted(() => ({
  get: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get },
}));
vi.mock("notistack", async (original) => ({
  ...(await original()),
  enqueueSnackbar,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const DATASET = "241c0000-0000-4000-8000-000000000010";
const ROW = "241c0000-0000-4000-8000-000000000020";
const RUNS = [1, 2].map((n) => ({
  run_id: `241c0000-0000-4000-8000-00000000000${n}`,
  label: `#${n}`,
  name: `Prompt ${n}`,
  kind: "execution",
  status: "completed",
  comparison_group: "shared-plan",
  trials: 1,
}));
const RUN_IDS = RUNS.map((r) => r.run_id);
const [BASELINE, CANDIDATE] = RUN_IDS;
const BASE_URL = `/model-hub/datasets/${DATASET}`;
const R1_URL = `${BASE_URL}/runs/`;
const R3_URL = `${BASE_URL}/results/`;
const ROOT_URL = `${R3_URL}analysis/`;
const ROOT_PARAMS = {
  runs: RUN_IDS.join(","),
  baseline: BASELINE,
  include: "root_causes",
};
const ROOT_KEY = ["develop", "analysis", DATASET, "root_causes", ROOT_PARAMS];
const CONFLICT =
  "Immutable run evidence is incomplete or incompatible with analysis.";
const REFUSAL = { statusCode: 409, detail: CONFLICT, result: CONFLICT };
const LEGACY_TOAST = [CONFLICT, { variant: "error" }];
const INLINE =
  "Analysis isn't available for these runs: their recorded evidence is incomplete.";
const CAUSE = "Skipped the parcel lookup";
const CAUSES = {
  root_causes: [
    {
      id: "parcel-lookup",
      run_id: CANDIDATE,
      baseline_run_id: BASELINE,
      title: CAUSE,
      rows: [{ row_id: ROW }],
    },
  ],
};
const theme = createTheme({ palette: palette("light") });
const auth = { user: { name: "Reviewer" }, role: "viewer" };
const noop = () => {};
const reply = (result) => ({ data: { status: true, result } });
const metric = {
  key: "eval:resolution",
  name: "Resolution",
  kind: "eval",
  output_type: "pass_fail",
  primary: true,
};
const summary = { runs: RUNS, metrics: [metric], examples_total: 1 };
const common = {
  summary,
  total: 1,
  pagination: { page: 0, has_more: false },
  scope: { complete: true },
};
const row = {
  example_id: ROW,
  row_order: 1,
  inputs: { prompt: "Where is my parcel?" },
  metadata: {},
  results: Object.fromEntries(
    RUN_IDS.map((id, i) => [
      id,
      {
        id: `result-${i}`,
        status: "completed",
        output: `Recorded answer ${i + 1}`,
        trials_detail: [{ trial: 1, outcome: i === 0 ? "pass" : "fail" }],
        scores: { [metric.key]: { value: 1 - i } },
      },
    ]),
  ),
};
const matrixReply = () =>
  reply({
    ...common,
    rows: [
      {
        row_id: ROW,
        n: 1,
        label: "Parcel status",
        cells: Object.fromEntries(
          RUN_IDS.map((id, i) => [
            id,
            {
              trials: [1 - i],
              trial_numbers: [1],
              trace_summary: [{ status: "completed" }],
              scores: {},
            },
          ]),
        ),
      },
    ],
    columns: Object.fromEntries(
      RUN_IDS.map((id) => [
        id,
        {
          trials: 1,
          status: "completed",
          trial_count_source: "immutable_plan",
        },
      ]),
    ),
  });

function gate() {
  let resolve;
  const promise = new Promise((done) => {
    resolve = done;
  });
  return { promise, release: () => act(async () => resolve()) };
}

const calls = (url, match) =>
  get.mock.calls.flatMap(([path, { params = {} } = {}]) =>
    path === url && match(params) ? [params] : [],
  );
const rootCalls = () => calls(ROOT_URL, () => true);
const matrixCalls = () => calls(R3_URL, (params) => params.shape === "matrix");
const configCalls = () =>
  calls(R1_URL, (params) => params.include === "metrics,config,lineage");
const drawer = () => screen.queryByTestId("result-drawer-overlay");
const matrixScope = () => within(screen.getByTestId("matrix-host"));
const dataScope = () => within(screen.getByTestId("data-host"));

let dispose;
afterEach(() => {
  cleanup();
  dispose?.();
  dispose = undefined;
  get.mockReset();
  enqueueSnackbar.mockClear();
});

function setup({ readRoot, readMatrix = matrixReply, fullRow }) {
  const cache = new QueryCache({ onError: handleError });
  const client = new QueryClient({
    queryCache: cache,
    defaultOptions: {
      queries: {
        staleTime: 5000,
        gcTime: 60000,
        refetchOnWindowFocus: true,
        refetchOnMount: true,
        refetchOnReconnect: true,
        retry: 1,
        // Avoid spending a second per intentional refusal in this suite.
        retryDelay: 0,
      },
    },
  });
  const query = () => cache.find({ queryKey: ROOT_KEY, exact: true });
  const attempts = [];
  const terminal = [];
  const reportable = [];
  const unhandled = vi.fn();
  const unexpected = [];
  const unsubscribe = cache.subscribe((event) => {
    if (event.type !== "updated" || event.action.type !== "error") return;
    if (event.query !== query()) return;
    terminal.push(event.action.error);
    // The fixture has a result and is not a workspace or mixed-run refusal.
    // Measure reportability at settlement, independently of the snackbar spy.
    if (!event.query.options.meta?.errorHandled)
      reportable.push(event.action.error);
  });
  window.addEventListener("unhandledrejection", unhandled);
  dispose = () => {
    unsubscribe();
    window.removeEventListener("unhandledrejection", unhandled);
    client.clear();
  };

  get.mockImplementation(async (url, { params = {} } = {}) => {
    if (url === ROOT_URL && params.include === "root_causes") {
      const flight = query();
      attempts.push({ index: flight?.state.fetchFailureCount, query: flight });
      return readRoot(attempts.length);
    }
    if (url === R1_URL) return reply({ results: RUNS, count: RUNS.length });
    if (url === R3_URL) {
      if (params.shape === "matrix") return readMatrix(matrixCalls().length);
      if (params.example_id === ROW && params.full) await fullRow?.promise;
      return reply({ ...common, rows: [row] });
    }
    if (url.endsWith("/capabilities/")) return { data: { features: {} } };
    if (url.endsWith("/get-datasets-names/")) return reply([]);
    // Supporting reads use their real hooks and empty, successful responses.
    if (url === "/model-hub/annotation-queues/")
      return { data: { results: [] } };
    if (
      url === "/model-hub/r3/saved-views/" ||
      url === `${BASE_URL}/result-reviews/`
    )
      return reply({ results: [] });
    if (url === `/model-hub/dataset/columns/${DATASET}/`)
      return reply({ columns: [] });
    if (url === `${BASE_URL}/best-of/`) return reply({});
    unexpected.push([url, params]);
    throw new Error(`Unexpected GET: ${url}`);
  });

  function views({ data = false, matrix = false, open = false } = {}) {
    const router = (tab, rowLink = false) => {
      const params = new URLSearchParams({
        runs: ROOT_PARAMS.runs,
        baseline: BASELINE,
        cand: CANDIDATE,
        ...(rowLink ? { row: ROW, run: CANDIDATE } : {}),
      });
      return [`/dashboard/develop/${DATASET}/compare/${tab}?${params}`];
    };
    const props = {
      mode: "compare",
      datasetId: DATASET,
      runIds: RUN_IDS,
      baselineId: BASELINE,
    };
    return (
      <ThemeProvider theme={theme}>
        <QueryClientProvider client={client}>
          <AuthContext.Provider value={auth}>
            <SnackbarProvider>
              {data && (
                <MemoryRouter key="data" initialEntries={router("data")}>
                  <section data-testid="data-host">
                    <RunResultsView {...props} onBaselineChange={noop} />
                  </section>
                </MemoryRouter>
              )}
              {matrix && (
                <MemoryRouter
                  key="matrix"
                  initialEntries={router("matrix", open)}
                >
                  <section data-testid="matrix-host">
                    <MatrixView {...props} />
                  </section>
                </MemoryRouter>
              )}
            </SnackbarProvider>
          </AuthContext.Provider>
        </QueryClientProvider>
      </ThemeProvider>
    );
  }

  const counts = () => ({
    gets: rootCalls().length,
    terminal: terminal.length,
    reportable: reportable.length,
    toasts: enqueueSnackbar.mock.calls.length,
    unhandled: unhandled.mock.calls.length,
  });
  const expectRoot = ({ gets, errors = 0, reports = 0, toasts = [] }) => {
    expect(rootCalls()).toEqual(Array(gets).fill(ROOT_PARAMS));
    expect(attempts.every((a) => a.query && a.query === query())).toBe(true);
    expect(attempts.map((a) => a.index)).toEqual(
      Array.from({ length: gets }, (_, i) => i),
    );
    expect(unexpected).toEqual([]);
    expect(counts()).toEqual({
      gets,
      terminal: errors,
      reportable: reports,
      toasts: toasts.length,
      unhandled: 0,
    });
    expect(terminal).toEqual(Array(errors).fill(REFUSAL));
    expect(reportable).toEqual(Array(reports).fill(REFUSAL));
    expect(enqueueSnackbar.mock.calls).toEqual(toasts);
  };
  const settled = (status) =>
    waitFor(() =>
      expect(query()?.state).toMatchObject({ status, fetchStatus: "idle" }),
    );
  return { views, expectRoot, settled, query, counts };
}

function heldRoot(first, { recovers = false, retry } = {}) {
  return async (attempt) => {
    if (attempt === 1) await first.promise;
    if (attempt === 2) await retry?.promise;
    if (attempt > 1 && recovers) return reply(CAUSES);
    throw REFUSAL;
  };
}

async function openRealDrawer() {
  expect(await screen.findByTestId("result-drawer-overlay")).toBeVisible();
  await waitFor(() =>
    expect(calls(R3_URL, (p) => p.example_id === ROW && p.full)).toHaveLength(
      1,
    ),
  );
}

async function expectMatrixCause() {
  fireEvent.click(await matrixScope().findByTestId("matrix-why"));
  fireEvent.click(await screen.findByRole("menuitem", { name: /^Explain/ }));
  expect(await screen.findByTestId("matrix-why-panel")).toHaveTextContent(
    /skipped the parcel lookup/i,
  );
}

it("G-b(1) / a10 guard: an open Matrix drawer retries a refusal and keeps its exact toast", async () => {
  const first = gate();
  const retry = gate();
  const fullRow = gate();
  const test = setup({ readRoot: heldRoot(first, { retry }), fullRow });
  render(test.views({ matrix: true, open: true }));
  await openRealDrawer();
  test.expectRoot({ gets: 1 });
  await first.release();
  await waitFor(() => expect(rootCalls()).toHaveLength(2));
  // Let the real drawer finish its full-row read while the automatic retry
  // is pending. This is the BASE drawer-reporting path; a later background
  // write can take over reporting, as exercised by the overlap case below.
  await fullRow.release();
  expect(
    await within(drawer()).findByText("Row 1", { exact: true }),
  ).toBeVisible();
  await retry.release();
  await test.settled("error");
  test.expectRoot({ gets: 2, errors: 1, reports: 1, toasts: [LEGACY_TOAST] });
  expect(screen.queryByText(INLINE)).not.toBeInTheDocument();
});

it("G-b(2) guard: an open Matrix drawer shows causes after its automatic retry", async () => {
  const first = gate();
  const test = setup({ readRoot: heldRoot(first, { recovers: true }) });
  render(test.views({ matrix: true, open: true }));
  await openRealDrawer();
  await first.release();
  await test.settled("success");
  await expectMatrixCause();
  test.expectRoot({ gets: 2 });
});

it("a10 guard: the closed Matrix drawer leaves a background refusal quiet", async () => {
  const first = gate();
  const test = setup({ readRoot: heldRoot(first) });
  render(test.views({ matrix: true }));
  expect(await screen.findByTestId("matrix-grid-scroller")).toBeVisible();
  expect(drawer()).not.toBeInTheDocument();
  await first.release();
  await test.settled("error");
  test.expectRoot({ gets: 2, errors: 1 });
  expect(screen.queryByText(INLINE)).not.toBeInTheDocument();
});

it("G-b / a9 guard: the Matrix Retry button reads the grid, not root causes", async () => {
  const test = setup({
    readRoot: async () => reply(CAUSES),
    readMatrix: (attempt) => {
      if (attempt <= 2)
        throw { statusCode: 503, result: "Matrix unavailable." };
      return matrixReply();
    },
  });
  render(test.views({ matrix: true, open: true }));
  expect(await screen.findByText("Couldn’t load the matrix.")).toBeVisible();
  const retry = screen.getByRole("button", { name: "Retry", exact: true });
  const failed = matrixCalls();
  expect(failed).toHaveLength(2);
  expect(drawer()).not.toBeInTheDocument();
  fireEvent.click(retry);
  expect(await screen.findByTestId("matrix-grid-scroller")).toBeVisible();
  await openRealDrawer();
  expect(matrixCalls()).toEqual([...failed, failed[0]]);
  expect(
    screen.queryByRole("button", { name: "Retry", exact: true }),
  ).not.toBeInTheDocument();
  await test.settled("success");
  test.expectRoot({ gets: 1 });
});

async function joinWithOpenDrawer(test) {
  const mounted = render(test.views({ data: true }));
  await waitFor(() => expect(rootCalls()).toEqual([ROOT_PARAMS]));
  // Data's real R1 and R3 readers fill the caches while its R5 GET is held.
  expect(await dataScope().findByTestId("results-verdict")).toBeVisible();
  // R1 may be read again when a second reader mounts after it went stale.
  await waitFor(() => expect(configCalls().length).toBeGreaterThanOrEqual(1));
  expect(drawer()).not.toBeInTheDocument();
  const flight = test.query();
  mounted.rerender(test.views({ data: true, matrix: true, open: true }));
  await openRealDrawer();
  // Let the Data verdict and the closed Data drawer rerender with Matrix joined.
  mounted.rerender(test.views({ data: true, matrix: true, open: true }));
  expect(test.query()).toBe(flight);
  expect(flight.state.fetchStatus).toBe("fetching");
  // R3 may be read again by the Matrix tab when Data's copy went stale.
  expect(matrixCalls().length).toBeGreaterThanOrEqual(1);
  test.expectRoot({ gets: 1 });
}

it("G-b(3) / a8 new-feature: Data and an already-open Matrix drawer share a refusing flight", async () => {
  const first = gate();
  const test = setup({ readRoot: heldRoot(first) });
  await joinWithOpenDrawer(test);
  await first.release();
  await test.settled("error");
  expect(matrixScope().queryByText(INLINE)).not.toBeInTheDocument();
  test.expectRoot({ gets: 2, errors: 1, reports: 1, toasts: [LEGACY_TOAST] });
});

it("G-b(3) / a9 new-feature: Data and an already-open Matrix drawer share the recovered causes", async () => {
  const first = gate();
  const test = setup({ readRoot: heldRoot(first, { recovers: true }) });
  await joinWithOpenDrawer(test);
  await first.release();
  await test.settled("success");
  fireEvent.click(await dataScope().findByTestId("results-see-why"));
  expect(await screen.findByTestId("results-why-fails")).toHaveTextContent(
    /skipped the parcel lookup/i,
  );
  fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
  await waitFor(() =>
    expect(screen.queryByTestId("results-why-fails")).not.toBeInTheDocument(),
  );
  await expectMatrixCause();
  test.expectRoot({ gets: 2 });
});

it("G-b(3) RED: a refusal before the Matrix drawer commits belongs to Data and is not fetched again", async () => {
  const first = gate();
  const coldMatrix = gate();
  const test = setup({
    readRoot: heldRoot(first),
    readMatrix: async () => {
      await coldMatrix.promise;
      return matrixReply();
    },
  });
  const mounted = render(test.views({ data: true }));
  await waitFor(() => expect(rootCalls()).toEqual([ROOT_PARAMS]));
  mounted.rerender(test.views({ data: true, matrix: true, open: true }));
  expect(await matrixScope().findByTestId("matrix-loading")).toBeVisible();
  expect(drawer()).not.toBeInTheDocument();
  test.expectRoot({ gets: 1 });

  await first.release();
  await test.settled("error");
  const beforeDrawer = {
    ...test.counts(),
    dataLine: Boolean(dataScope().queryByText(INLINE)),
  };
  expect(drawer()).not.toBeInTheDocument();

  await coldMatrix.release();
  await openRealDrawer();
  await test.settled("error");
  const afterDrawer = {
    ...test.counts(),
    dataLine: Boolean(dataScope().queryByText(INLINE)),
  };
  const ownedByData = {
    gets: 1,
    terminal: 1,
    reportable: 0,
    toasts: 0,
    unhandled: 0,
    dataLine: true,
  };
  expect({ beforeDrawer, afterDrawer }).toEqual({
    beforeDrawer: ownedByData,
    afterDrawer: ownedByData,
  });
  test.expectRoot({ gets: 1, errors: 1 });
  expect(matrixScope().queryByText(INLINE)).not.toBeInTheDocument();
});
