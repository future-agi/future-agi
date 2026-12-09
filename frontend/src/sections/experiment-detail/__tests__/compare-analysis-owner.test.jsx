import React, { Profiler } from "react";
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
import * as notistack from "notistack";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { matrixKey, runConfigsKey } from "src/api/develop/r2";
import { runResultsGridQuery } from "src/api/develop/run-results";
import { datasetRunsKey } from "src/api/develop/runs";
import { palette } from "src/theme/palette";
import axios, { endpoints } from "src/utils/axios";
import { handleError } from "src/utils/queryErrorHandler";
import CompareWrapperView from "../CompareWrapperView";

const DATASET = "241c0000-0000-4000-8000-000000000010";
const ROW_IDS = [
  "241c0000-0000-4000-8000-000000000020",
  "241c0000-0000-4000-8000-000000000021",
];
const RUN_IDS = [1, 2, 3].map((n) => `241c0000-0000-4000-8000-00000000000${n}`);
const [BASELINE, CANDIDATE] = RUN_IDS;
const ANALYSIS_URL = `/model-hub/datasets/${DATASET}/results/analysis/`;
const RUNS_URL = `/model-hub/datasets/${DATASET}/runs/`;
const RESULTS_URL = `/model-hub/datasets/${DATASET}/results/`;
const ANALYSIS_PREFIX = ["develop", "analysis", DATASET];
const CONFLICT =
  "Immutable run evidence is incomplete or incompatible with analysis.";
const OTHER_CONFLICT = "These runs share no evaluator.";
const NOTICE =
  "Analysis isn't available for these runs: their recorded evidence is incomplete.";
const NEUTRAL = "Recorded results are shown below.";
const widths = [360, 390, 1440];
const theme = createTheme({ palette: palette("light") });
const auth = { user: { name: "Reviewer" }, role: "viewer" };
const reply = (result) => ({ data: { status: true, result } });
const refusal = (statusCode, message) => ({
  statusCode,
  message,
  result: message,
});
const evidenceError = refusal(409, CONFLICT);
const unrelatedError = refusal(409, OTHER_CONFLICT);
const causes = (title) =>
  reply({
    root_causes: [
      {
        id: "resolution-finding",
        run_id: CANDIDATE,
        baseline_run_id: BASELINE,
        title,
        rows: [{ row_id: ROW_IDS[0] }],
      },
    ],
  });

function gate() {
  let release;
  const promise = new Promise((resolve) => {
    release = resolve;
  });
  return { promise, release };
}

let client;
let unhandledListener;
afterEach(() => {
  cleanup();
  client?.clear();
  window.removeEventListener("unhandledrejection", unhandledListener);
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function setup(
  width,
  {
    threeRuns = false,
    retest = false,
    live = false,
    ship = false,
    holdMatrix,
    holdConfigs,
    readRoot = async () => {
      throw evidenceError;
    },
    readCandidate = async () => {
      throw unrelatedError;
    },
  } = {},
) {
  vi.stubGlobal("innerWidth", width);
  vi.spyOn(window, "matchMedia").mockImplementation((media) => ({
    media,
    matches: [...media.matchAll(/\((min|max)-width:\s*([\d.]+)px\)/g)].every(
      ([, bound, px]) => (bound === "min" ? width >= +px : width <= +px),
    ),
    addListener() {},
    removeListener() {},
    addEventListener() {},
    removeEventListener() {},
  }));
  const enqueue = vi.spyOn(notistack, "enqueueSnackbar");
  const unhandled = [];
  unhandledListener = (event) => unhandled.push(event.reason);
  window.addEventListener("unhandledrejection", unhandledListener);

  const ids = RUN_IDS.slice(0, threeRuns ? 3 : 2);
  const params = { runs: ids.join(","), baseline: BASELINE };
  const rootParams = { ...params, include: "root_causes" };
  const rootKey = [...ANALYSIS_PREFIX, "root_causes", rootParams];
  const candidateKey = [...ANALYSIS_PREFIX, params];
  const metric = {
    key: "eval:resolution",
    name: "Resolution",
    kind: "eval",
    output_type: "pass_fail",
    primary: true,
  };
  const runs = ids.map((id, i) => ({
    run_id: id,
    label: `#${i + 1}`,
    name: `Prompt ${i + 1}`,
    kind: "execution",
    status: "Completed",
    comparison_group: "shared-plan",
    trials: 1,
  }));
  const summary = {
    runs: runs.map((run, i) =>
      live && i === 1
        ? {
            ...run,
            status: "Running",
            progress: { scored: 1, done: 1, total: 2, status: "Running" },
          }
        : run,
    ),
    metrics: [metric],
    examples_total: ROW_IDS.length,
  };
  const outcome = (rowIndex, runIndex) =>
    Number(ship ? runIndex !== 1 : rowIndex === runIndex % 2);
  const rows = ROW_IDS.map((example_id, j) => ({
    example_id,
    row_order: j + 1,
    inputs: {
      prompt: j === 0 ? "Where is my parcel?" : "Can I track my delivery?",
    },
    metadata: {},
    ...(retest && j === 0
      ? { production: { outcome: "fail", criterion: "Resolution" } }
      : {}),
    results: Object.fromEntries(
      ids.map((id, i) => [
        id,
        {
          id: `result-${j}-${i}`,
          status: "completed",
          output: `Answer ${j + 1}.${i + 1}`,
          scores: { [metric.key]: { value: outcome(j, i) } },
        },
      ]),
    ),
  }));
  const common = {
    summary,
    total: rows.length,
    pagination: { page: 0, has_more: false },
    scope: { complete: true },
  };
  const matrixParams = {
    ...params,
    shape: "matrix",
    page: 0,
    page_size: 500,
    measure: "pass_at_1",
  };
  const verdictKey = matrixKey(DATASET, matrixParams);
  const matrixReply = reply({
    ...common,
    summary: { ...summary, runs },
    rows: rows.map((row, j) => ({
      row_id: row.example_id,
      n: j + 1,
      label: `Parcel row ${j + 1}`,
      cells: Object.fromEntries(
        ids.map((id, i) => [
          id,
          {
            trials: [outcome(j, i)],
            trial_numbers: [1],
            trace_summary: [{ status: "completed" }],
            scores: {},
          },
        ]),
      ),
    })),
    columns: Object.fromEntries(
      ids.map((id) => [
        id,
        {
          trials: 1,
          status: "Completed",
          trial_count_source: "immutable_plan",
        },
      ]),
    ),
  });
  const runReply = reply({
    results: runs,
    count: runs.length,
    offset: 0,
    has_more: false,
  });
  const gridReply = reply({ ...common, rows });
  const gridKey = runResultsGridQuery(DATASET, {
    runIds: ids,
    baselineId: BASELINE,
    pills: [],
    sort: "regressed", // Compare Data default with multiple runs and a baseline.
  }).queryKey;
  const unexpected = [];
  const get = vi
    .spyOn(axios, "get")
    .mockImplementation(async (url, { params: request = {} } = {}) => {
      if (url === ANALYSIS_URL) {
        if (request.include === "root_causes") return readRoot(request);
        if (!request.include) return readCandidate(request);
      }
      if (url === RUNS_URL) {
        if (request.include === "metrics,config,lineage")
          await holdConfigs?.promise;
        return runReply;
      }
      if (url === RESULTS_URL) {
        if (request.shape === "matrix") {
          await holdMatrix?.promise;
          return matrixReply;
        }
        if (request.example_id)
          return reply({
            rows: rows.filter((row) => row.example_id === request.example_id),
          });
        return gridReply;
      }
      if (url === endpoints.develop.getDatasetList())
        return reply({ datasets: [] });
      if (url === endpoints.develop.getDatasetColumns(DATASET))
        return reply({ columns: [] });
      if (url === endpoints.develop.getJsonColumnSchema(DATASET))
        return reply({});
      if (url === endpoints.gateway.capabilities)
        return { data: { features: {} } };
      if (url === "/model-hub/annotation-queues/")
        return { data: { results: [] } };
      if (
        url === endpoints.develop.r3.savedViews ||
        url === endpoints.develop.datasetRuns.resultReviews(DATASET)
      )
        return reply({ results: [] });
      if (url === endpoints.develop.w5.bestOf(DATASET)) return reply({});
      unexpected.push([url, request]);
      throw new Error(`Unexpected fixture GET: ${url}`);
    });

  const queryCache = new QueryCache({ onError: handleError });
  client = new QueryClient({
    queryCache,
    defaultOptions: {
      queries: {
        staleTime: 5000,
        gcTime: 60000,
        refetchOnMount: true,
        refetchOnWindowFocus: true,
        refetchOnReconnect: true,
        retry: 1,
        retryDelay: 0, // Keep the app's retry count, without waiting a second per case.
      },
    },
  });
  const settlements = [];
  const ownerEvents = [];
  queryCache.subscribe((event) => {
    const { query } = event;
    if (
      query.queryKey[0] !== "develop" ||
      query.queryKey[1] !== "analysis" ||
      query.queryKey[2] !== DATASET
    )
      return;
    if (event.type === "updated" && event.action.type === "error") {
      // One terminal cache dispatch, not one observer notification or enqueue.
      settlements.push({
        key: query.queryKey,
        error: event.action.error,
        handled: Boolean(query.meta?.errorHandled),
      });
    }
    if (
      query.queryKey[3] === "root_causes" &&
      query.queryKey[4]?.runs === params.runs &&
      (event.type === "observerAdded" || event.type === "observerRemoved")
    ) {
      ownerEvents.push(event.type);
    }
  });
  const analysisGets = () =>
    get.mock.calls
      .filter(([url]) => url === ANALYSIS_URL)
      .map(([, opts]) => opts.params);
  const rootGets = () =>
    analysisGets().filter((request) => request.include === "root_causes");
  const rootSettlements = (handled) =>
    settlements.filter(
      (s) => s.key[3] === "root_causes" && s.handled === handled,
    );
  const rootQueries = () =>
    queryCache.findAll({ queryKey: [...ANALYSIS_PREFIX, "root_causes"] });
  const rootQuery = () => queryCache.find({ queryKey: rootKey, exact: true });
  const assertFixture = () => expect(unexpected).toEqual([]);
  const seedGrid = () => client.setQueryData(gridKey, gridReply);
  const seedVerdict = () => client.setQueryData(verdictKey, matrixReply);
  const seedWarm = () => {
    seedGrid();
    seedVerdict();
    client.setQueryData([...datasetRunsKey(DATASET), { limit: 500 }], runReply);
    client.setQueryData(
      runConfigsKey(DATASET, { limit: 500, include: "metrics,config,lineage" }),
      runReply,
    );
    // Candidate is explicit, so this exact key is warm but cannot demand a GET.
    client.setQueryData(candidateKey, {
      baseline_run_id: BASELINE,
      candidate_run_id: CANDIDATE,
    });
  };
  return {
    params,
    rootParams,
    rootKey,
    rootQuery,
    rootQueries,
    candidateKey,
    verdictKey,
    enqueue,
    unhandled,
    settlements,
    ownerEvents,
    analysisGets,
    rootGets,
    rootSettlements,
    assertFixture,
    seedGrid,
    seedVerdict,
    seedWarm,
  };
}

function openData(
  fixture,
  { drawer = false, explicitCandidate = true, onCommit } = {},
) {
  let navigate;
  function DataRoute() {
    navigate = useNavigate();
    return <CompareWrapperView tab="data" />;
  }
  const path = `/dashboard/develop/${DATASET}/compare/data`;
  const search = (showRow) =>
    new URLSearchParams({
      ...fixture.params,
      ...(explicitCandidate ? { cand: CANDIDATE } : {}),
      ...(showRow ? { row: ROW_IDS[0], run: CANDIDATE } : {}),
    }).toString();
  const view = render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        <AuthContext.Provider value={auth}>
          <notistack.SnackbarProvider>
            <MemoryRouter initialEntries={[`${path}?${search(drawer)}`]}>
              <Routes>
                <Route
                  path="/dashboard/develop/:dataset/compare/data"
                  element={
                    <Profiler
                      id="compare-data"
                      onRender={onCommit ?? (() => {})}
                    >
                      <DataRoute />
                    </Profiler>
                  }
                />
              </Routes>
            </MemoryRouter>
          </notistack.SnackbarProvider>
        </AuthContext.Provider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
  return {
    ...view,
    setDrawer: (showRow) => act(() => navigate(`${path}?${search(showRow)}`)),
  };
}

async function drawerReady() {
  await waitFor(() => {
    const drawer = screen.getByTestId("result-drawer-overlay");
    expect(drawer).toBeVisible();
    expect(within(drawer).getAllByText("Answer 1.2").length).toBeGreaterThan(0);
  });
}

async function settled(fixture, status) {
  await waitFor(() => {
    expect(fixture.rootQuery()?.state).toMatchObject({
      status,
      fetchStatus: "idle",
    });
    expect(client.isFetching({ queryKey: ANALYSIS_PREFIX })).toBe(0);
  });
}

function expectInlineOnly(fixture) {
  const notices = screen.queryAllByText(NOTICE);
  expect.soft(notices, "one inline evidence refusal").toHaveLength(1);
  if (notices.length === 1) {
    expect.soft(notices[0]).toBeVisible();
    expect.soft(notices[0].closest('[role="status"]')).not.toBeNull();
  }
  expect.soft(fixture.enqueue.mock.calls).toEqual([]);
  expect.soft(fixture.unhandled).toEqual([]);
}

function expectHandled(fixture) {
  expect.soft(fixture.rootGets()).toEqual([fixture.rootParams]);
  expect
    .soft(fixture.rootSettlements(true))
    .toEqual([{ key: fixture.rootKey, error: evidenceError, handled: true }]);
  expect.soft(fixture.rootSettlements(false)).toEqual([]);
  expectInlineOnly(fixture);
}

const warmCases = widths.flatMap((width) => [
  [width, "clean cache", false],
  [width, "cached refusal", true],
]);
it.each(warmCases)(
  "a5 warm production re-test at %ipx with %s",
  async (width, _label, cachedRefusal) => {
    const f = setup(width, {
      retest: true,
      readRoot: async () => {
        throw unrelatedError;
      },
    });
    f.seedWarm();
    if (cachedRefusal) {
      // Leave a real prior terminal cache error on this exact key, but don't include
      // that earlier flight in the measurements for the closed-drawer mount.
      await expect(
        client.fetchQuery({
          queryKey: f.rootKey,
          retry: false,
          queryFn: () => Promise.reject(evidenceError),
        }),
      ).rejects.toBe(evidenceError);
      f.settlements.length = 0;
      f.enqueue.mockClear();
    }
    const commits = [];
    openData(f, {
      onCommit: () => {
        commits.push({
          retest: Boolean(screen.queryByTestId("results-retest")),
          why: Boolean(screen.queryByTestId("results-see-why")),
        });
      },
    });
    expect(commits[0]).toEqual({ retest: true, why: false });
    expect(screen.getByTestId("results-retest")).toHaveTextContent(
      "Re-test of 1 production failure: 0 now pass · 1 still fail (Resolution)",
    );
    expect(
      screen.queryByTestId("result-drawer-overlay"),
    ).not.toBeInTheDocument();
    await act(async () => {
      await client.invalidateQueries({ queryKey: f.verdictKey, exact: true });
    });
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expect(screen.queryByTestId("results-see-why")).not.toBeInTheDocument();
    expect(screen.queryByText(NOTICE)).not.toBeInTheDocument();
    expect(screen.queryByText("Loading analysis…")).not.toBeInTheDocument();
    expect(f.analysisGets()).toEqual([]);
    expect(f.settlements).toEqual([]);
    expect(f.enqueue.mock.calls).toEqual([]);
    expect(f.unhandled).toEqual([]);
    f.assertFixture();
  },
);

it.each(widths)(
  "a6 unrelated conflict shares one retry with the open row drawer at %ipx",
  async (width) => {
    const pending = gate();
    const f = setup(width, {
      readRoot: async () => {
        await pending.promise;
        throw unrelatedError;
      },
    });
    f.seedWarm();
    openData(f, { drawer: true });
    await drawerReady();
    expect(screen.getByTestId("results-see-why")).toBeVisible();
    expect(f.rootGets()).toEqual([f.rootParams]);
    pending.release();
    await settled(f, "error");
    expect(f.rootGets()).toEqual([f.rootParams, f.rootParams]);
    expect(f.rootQuery().state).toMatchObject({
      fetchFailureCount: 2,
      error: unrelatedError,
    });
    expect(f.rootSettlements(false)).toEqual([
      { key: f.rootKey, handled: false, error: unrelatedError },
    ]);
    expect(f.rootSettlements(true)).toEqual([]);
    expect(f.enqueue.mock.calls).toEqual([
      ["These runs share no evaluator.", { variant: "error" }],
    ]);
    expect(screen.queryByText(NOTICE)).not.toBeInTheDocument();
    expect(f.unhandled).toEqual([]);
    f.assertFixture();
  },
);

it.each(widths)(
  "a7 exact conflict settles once with the open row drawer at %ipx",
  async (width) => {
    const pending = gate();
    const f = setup(width, {
      readRoot: async () => {
        await pending.promise;
        throw evidenceError;
      },
    });
    f.seedWarm();
    openData(f, { drawer: true });
    await drawerReady();
    expect(screen.getByTestId("results-see-why")).toBeVisible();
    expect(f.rootQuery()?.state.fetchStatus).toBe("fetching");
    expect(f.rootGets()).toEqual([f.rootParams]);
    const inFlightObservers = f.rootQuery().getObserversCount();
    pending.release();
    await settled(f, "error");
    f.assertFixture();
    expect
      .soft(
        f
          .rootQueries()
          .filter((q) => q.isActive())
          .map((q) => q.queryKey),
      )
      .toEqual([f.rootKey]);
    expectHandled(f);
    expect.soft(inFlightObservers).toBe(1);
  },
);

it.each(widths)(
  "a7 late row drawer attaches without refetching the settled key at %ipx",
  async (width) => {
    const f = setup(width);
    f.seedWarm();
    const view = openData(f);
    await settled(f, "error");
    const original = f.rootQuery();
    const callsBeforeOpen = f.rootGets().slice();
    view.setDrawer(true);
    await drawerReady();
    await settled(f, "error");
    f.assertFixture();
    expect(f.rootQuery()).toBe(original);
    expect.soft(f.rootGets()).toEqual(callsBeforeOpen);
    expectHandled(f);
    expect.soft(original.getObserversCount()).toBe(1);
  },
);

it.each([360, 390, 1440])(
  "a1 the open row starts below the inline line so Back, the title and the line stay in view at %ipx",
  async (width) => {
    const LINE_BOTTOM = 369;
    const rect = HTMLElement.prototype.getBoundingClientRect;
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
      function measured() {
        if (this.dataset?.testid === "compare-analysis-status")
          return {
            x: 0,
            y: 300,
            top: 300,
            left: 0,
            right: width,
            bottom: LINE_BOTTOM,
            width,
            height: LINE_BOTTOM - 300,
            toJSON() {},
          };
        return rect.call(this);
      },
    );
    const f = setup(width);
    f.seedWarm();
    openData(f, { drawer: true });
    await drawerReady();
    await settled(f, "error");
    expectInlineOnly(f);
    await waitFor(() =>
      expect(
        getComputedStyle(screen.getByTestId("result-drawer-overlay")).top,
      ).toBe(`${LINE_BOTTOM}px`),
    );
    const sheet = screen.queryByTestId("row-panel-sheet");
    if (width < 600) {
      // The phone sheet is the layer the reader sees: it starts at the
      // line's bottom too, never over the page's Back, title and line.
      expect(sheet).not.toBeNull();
      expect(getComputedStyle(sheet).position).toBe("fixed");
      expect(getComputedStyle(sheet).top).toBe(`${LINE_BOTTOM}px`);
      expect(getComputedStyle(sheet).bottom).toBe("0px");
      expect(
        within(sheet).getByRole("button", { name: "Back to rows" }),
      ).toBeVisible();
    } else {
      expect(sheet).toBeNull();
    }
    expect(screen.getByRole("button", { name: "Back" })).toBeVisible();
  },
);

const nonmatches = [
  [
    "unrelated conflict",
    unrelatedError,
    [["These runs share no evaluator.", { variant: "error" }]],
  ],
  [
    "evidence phrase at 503",
    refusal(503, CONFLICT),
    [["Something went wrong", { variant: "error" }]],
  ],
  [
    "mixed-plan refusal",
    refusal(
      409,
      "Runs require the same immutable version, trial plan and evaluator bindings; mixed comparison is not supported.",
    ),
    [
      [
        "These runs can't be lined up row by row: they use different dataset versions, trial plans or evaluators. Compare runs that share all three.",
        {
          variant: "error",
          key: "results-mixed-runs-refusal",
          preventDuplicate: true,
        },
      ],
    ],
  ],
  [
    "network loss",
    {
      statusCode: undefined,
      message: "Network Error",
      transportCode: "ERR_NETWORK",
    },
    [],
  ],
  [
    "ordinary 500",
    refusal(500, "Internal Server Error"),
    [["Something went wrong", { variant: "error" }]],
  ],
  [
    "ordinary 400",
    refusal(400, "Invalid analysis scope."),
    [["Invalid analysis scope.", { variant: "error" }]],
  ],
];
const nonmatchCases = widths.flatMap((width) =>
  nonmatches.map((testCase) => [width, ...testCase]),
);
it.each(nonmatchCases)(
  "a11 at %ipx preserves Data drawer and candidate parity on %s",
  async (width, _label, error, enqueueArgs) => {
    const pending = gate();
    // Keep the route truly no-cand until settlement: the wrapper writes a
    // default cand after the run configs arrive, disabling the candidate read.
    const configs = gate();
    const reject = async () => {
      await pending.promise;
      throw error;
    };
    const f = setup(width, {
      threeRuns: true,
      holdConfigs: configs,
      readRoot: reject,
      readCandidate: reject,
    });
    f.seedGrid();
    f.seedVerdict();
    openData(f, { drawer: true, explicitCandidate: false });
    await drawerReady();
    await waitFor(() =>
      expect(f.analysisGets()).toEqual(
        expect.arrayContaining([f.params, f.rootParams]),
      ),
    );
    pending.release();
    await settled(f, "error");
    const candidate = client
      .getQueryCache()
      .find({ queryKey: f.candidateKey, exact: true });
    expect(candidate.state).toMatchObject({
      status: "error",
      fetchStatus: "idle",
      fetchFailureCount: 2,
      error,
    });
    expect(candidate.meta).toEqual({ errorHandled: true });
    expect(candidate.getObserversCount()).toBeGreaterThanOrEqual(3);
    expect(f.analysisGets().filter((p) => !p.include)).toEqual([
      f.params,
      f.params,
    ]);
    expect(f.rootGets()).toEqual([f.rootParams, f.rootParams]);
    expect(f.rootQuery().state).toMatchObject({ fetchFailureCount: 2, error });
    expect(f.rootSettlements(false)).toEqual([
      { key: f.rootKey, handled: false, error },
    ]);
    expect(f.rootSettlements(true)).toEqual([]);
    expect(f.settlements.filter((s) => s.key[3] !== "root_causes")).toEqual([
      { key: f.candidateKey, handled: true, error },
    ]);
    expect(f.enqueue.mock.calls).toEqual(enqueueArgs);
    expect(screen.queryByText(NOTICE)).not.toBeInTheDocument();
    expect(f.unhandled).toEqual([]);
    configs.release();
    await waitFor(() => expect(client.isFetching()).toBe(0));
    f.assertFixture();
  },
);

it.each([360, 390, 768, 1440])(
  "F162 Matrix 200 cannot supply a verdict after refused Data evidence at %ipx",
  async (width) => {
    const f = setup(width);
    f.seedGrid();
    openData(f);
    await settled(f, "error");
    await waitFor(() =>
      expect(client.getQueryState(f.verdictKey)?.status).toBe("success"),
    );
    f.assertFixture();
    expect
      .soft(screen.queryAllByText(NEUTRAL), "neutral results label")
      .toHaveLength(1);
    expect
      .soft(screen.getByTestId("results-head"))
      .not.toHaveTextContent(
        /Too close to call|±0\.0 pts|within noise|confidence|\bship\b/i,
      );
    expectInlineOnly(f);
    expect(screen.getByRole("button", { name: "Back" })).toBeVisible();
    const attempts = f.rootGets().slice();
    await act(async () => {
      await client.invalidateQueries({ queryKey: f.verdictKey, exact: true });
    });
    expect(f.rootGets()).toEqual(attempts);
    expect
      .soft(
        screen.queryAllByText(NEUTRAL),
        "neutral label after Matrix refresh",
      )
      .toHaveLength(1);
  },
);

it("F162 COMPLETE control keeps its Matrix verdict", async () => {
  const f = setup(1440, {
    readRoot: async () => causes("Parcel tracking response omitted"),
  });
  openData(f);
  await settled(f, "success");
  expect(await screen.findByTestId("results-verdict")).toHaveTextContent(
    /Too close to call.*within noise/i,
  );
  expect(screen.queryByText(NEUTRAL)).not.toBeInTheDocument();
  expect(screen.queryByText(NOTICE)).not.toBeInTheDocument();
  expect(f.enqueue.mock.calls).toEqual([]);
  f.assertFixture();
});

it("a7 L-04 pending verdict can arrive without replacing the in-flight Why reader", async () => {
  const matrix = gate();
  const root = gate();
  const f = setup(390, {
    holdMatrix: matrix,
    readRoot: async () => {
      await root.promise;
      throw evidenceError;
    },
  });
  f.seedGrid();
  openData(f);
  await waitFor(() => expect(f.rootGets()).toEqual([f.rootParams]));
  expect(screen.queryByTestId("results-verdict")).not.toBeInTheDocument();
  const before = f.ownerEvents.slice();
  const shared = f.rootQuery();
  matrix.release();
  expect(await screen.findByTestId("results-verdict")).toBeVisible();
  expect(f.rootGets()).toEqual([f.rootParams]);
  root.release();
  await settled(f, "error");
  f.assertFixture();
  expect(f.rootQuery()).toBe(shared);
  expect.soft(f.ownerEvents).toEqual(before);
  expectHandled(f);
});

it("a7 L-04 closing the final eligible drawer preserves the pending refusal's handling", async () => {
  const root = gate();
  const f = setup(360, {
    retest: true,
    readRoot: async () => {
      await root.promise;
      throw evidenceError;
    },
  });
  f.seedWarm();
  const view = openData(f, { drawer: true });
  await drawerReady();
  expect(screen.getByTestId("results-retest")).toBeVisible();
  expect(f.rootGets()).toEqual([f.rootParams]);
  view.setDrawer(false);
  await waitFor(() => expect(f.rootQuery().isActive()).toBe(false));
  root.release();
  await settled(f, "error");
  f.assertFixture();
  expect.soft(f.rootGets()).toEqual([f.rootParams]);
  expect
    .soft(f.rootSettlements(true))
    .toEqual([{ key: f.rootKey, error: evidenceError, handled: true }]);
  expect.soft(f.rootSettlements(false)).toEqual([]);
  expect.soft(f.enqueue.mock.calls).toEqual([]);
  expect(screen.queryByText(NOTICE)).not.toBeInTheDocument();
  expect(f.unhandled).toEqual([]);
});

it("F162 L-01/L-04/L-58 replaces a paused verdict and stale causes, then recovers on the same key", async () => {
  const pending = gate();
  let recover = false;
  const f = setup(390, {
    threeRuns: true,
    live: true,
    ship: true,
    readRoot: async () => {
      await pending.promise;
      if (recover) return causes("Fresh parcel tracking explanation");
      throw evidenceError;
    },
  });
  f.seedWarm();
  client.setQueryData(f.rootKey, causes("Stale parcel tracking explanation"));
  openData(f, { drawer: true });
  await drawerReady();
  fireEvent.click(screen.getByTestId("results-live-pause"));
  expect(screen.getByTestId("results-live")).toHaveAttribute(
    "data-paused",
    "true",
  );
  expect(screen.getByTestId("drawer-why")).toHaveTextContent(
    /stale parcel tracking explanation/i,
  );
  expect(screen.getByTestId("results-ship-line")).toHaveTextContent(
    /don't ship/i,
  );
  expect(screen.getByTestId("verdict-more")).toBeVisible();
  expect(f.rootGets()).toEqual([]);
  const original = f.rootQuery();
  const before = f.ownerEvents.slice();
  // Invalidation is the app's normal refresh entry point, not a second reader.
  const rejection = client.invalidateQueries({
    queryKey: f.rootKey,
    exact: true,
  });
  await waitFor(() => expect(f.rootGets()).toEqual([f.rootParams]));
  await act(async () => {
    pending.release();
    await rejection;
  });
  await settled(f, "error");
  expectHandled(f);
  expect
    .soft(screen.queryAllByText(NEUTRAL), "neutral results label")
    .toHaveLength(1);
  expect
    .soft(screen.queryByText(/stale parcel tracking explanation/i))
    .not.toBeInTheDocument();
  expect
    .soft(screen.queryByTestId("results-ship-line"))
    .not.toBeInTheDocument();
  expect.soft(screen.queryByTestId("verdict-more")).not.toBeInTheDocument();
  expect.soft(original.getObserversCount()).toBe(1);

  recover = true;
  const attemptsBeforeRecovery = f.rootGets().length;
  await act(async () => {
    await client.invalidateQueries({ queryKey: f.rootKey, exact: true });
  });
  await settled(f, "success");
  await waitFor(() =>
    expect(screen.getByTestId("drawer-why")).toHaveTextContent(
      /fresh parcel tracking explanation/i,
    ),
  );
  expect(f.rootGets().slice(attemptsBeforeRecovery)).toEqual([f.rootParams]);
  expect(f.rootQuery()).toBe(original);
  expect(f.ownerEvents).toEqual(before);
  expect(screen.getByTestId("results-live")).toHaveAttribute(
    "data-paused",
    "true",
  );
  expect(screen.getByTestId("results-ship-line")).toHaveTextContent(
    /don't ship/i,
  );
  expect(screen.getByTestId("verdict-more")).toBeVisible();
  expect(screen.queryByText(NEUTRAL)).not.toBeInTheDocument();
  expect(screen.queryByText(NOTICE)).not.toBeInTheDocument();
  f.assertFixture();
});
