import React, { Suspense } from "react";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import {
  focusManager,
  onlineManager,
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
} from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import {
  MemoryRouter,
  useLocation,
  useNavigate,
  useRoutes,
} from "react-router-dom";
import { SnackbarProvider } from "notistack";
import { afterEach, expect, it, vi } from "vitest";
import { useRunConfigs } from "src/api/develop/r2";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import DatasetCompare from "src/pages/dashboard/Develop/DatasetCompare";
import { dashboardRoutes } from "src/routes/sections/dashboard";
import {
  confirmRunAction,
  useRunActionConfirmStore,
} from "src/sections/develop-detail/Experiment/runActionConfirm";
import { isLegacyId } from "src/sections/task-compare/workspaceModel";
import { palette } from "src/theme/palette";
import { endpoints } from "src/utils/axios";
import { isLegacyId as isCompareLegacyId } from "src/utils/legacyRunIds";
import { handleError } from "src/utils/queryErrorHandler";

const { get, enqueueSnackbar } = vi.hoisted(() => ({
  get: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
// JSDOM can't lay out the virtualized grids. Everything that reads data,
// including the pages above the grids, the real drawer and the filters, stays mounted.
vi.mock("../results/ResultsGrid", async () => ({
  default: (await import("react")).forwardRef(() => null),
}));
vi.mock("../matrix/MatrixGrid", async (importOriginal) => ({
  ...(await importOriginal()),
  default: (await import("react")).forwardRef(() => null),
}));

const DATASET = "241c0000-0000-4000-8000-000000000010";
const ROW = "241c0000-0000-4000-8000-000000000020";
const VERSION = "241c0000-0000-4000-8000-000000000021";
const CLASSIC = "legacy:241c0000-0000-4000-8000-000000000030";
const OTHER_CLASSIC = "legacy:241c0000-0000-4000-8000-000000000031";
const ABSENT = "241c0000-0000-4000-8000-000000000040";
const RUNS = Array.from({ length: 8 }, (_, i) => ({
  run_id: `241c0000-0000-4000-8000-00000000000${i + 1}`,
  label: `#${i + 1}`,
  name: `Support ${i + 1}`,
  kind: "execution",
  status: "completed",
  comparison_group: "shared-plan",
  trials: 1,
  ...(i < 2
    ? {
        config: {
          kind: "agent",
          agent: { graph_id: "support", name: "Support", version: `v${i + 1}` },
        },
      }
    : {}),
}));
const IDS = RUNS.map(({ run_id }) => run_id);
const [A, B] = IDS;
const DATASET_PAGE = `/dashboard/develop/${DATASET}`;
const EXPERIMENTS = `${DATASET_PAGE}?tab=experiments`;
const RUNS_URL = `/model-hub/datasets/${DATASET}/runs/`;
const RESULTS = `/model-hub/datasets/${DATASET}/results/`;
const ANALYSIS = `${RESULTS}analysis/`;
const CATALOG = {
  url: RUNS_URL,
  params: { limit: 500, include: "metrics,config,lineage", offset: 0 },
};
const TAB_NAME = {
  data: "Data",
  summary: "Summary",
  matrix: "Matrix",
  paths: "Paths",
};
const CLASSIC_BODY =
  "Classic experiments save answers but don't have run results. Go back to Experiments and use Side by side for tasks with saved answers.";
const MIXED_BODY =
  "This selection includes a classic experiment, which has no run results. Open the other run on its own to see its results.";
const FALLBACK_BODY =
  "This selection includes a classic experiment with no run results. Go back to Experiments and choose a run.";
const BACK = "Back to Experiments";
const SOLO = "Open run on its own";
const CATALOG_ERROR = "Couldn't load the dataset run catalog.";
const VALIDATOR = "runs: Expected a UUID.; baseline: Expected a UUID.";
const theme = createTheme({ palette: palette("light") });
const auth = { user: { name: "Reviewer" }, role: "viewer" };

// CompareIndexRedirect isn't exported. Reuse its real index route element (and
// the tab children) from the dashboard's route factory, without the app shell.
const [{ children: dashboardChildren }] = dashboardRoutes(null, null, {
  omega: { enabled: false, pending: false },
});
const compareRoute = dashboardChildren
  .find(({ path }) => path === "develop")
  .children.find(({ path }) => path === ":dataset/compare");
const routes = [
  {
    ...compareRoute,
    path: "/dashboard/develop/:dataset/compare",
    element: <DatasetCompare />,
  },
  {
    path: "/dashboard/develop/:dataset",
    element: <div>Dataset destination</div>,
  },
];

const route = (tab, params = {}) => {
  const search = new URLSearchParams(params).toString();
  return `${DATASET_PAGE}/compare${tab ? `/${tab}` : ""}${search ? `?${search}` : ""}`;
};
const classic = (tab, extra = {}) =>
  route(tab, {
    runs: `${CLASSIC},${OTHER_CLASSIC}`,
    baseline: CLASSIC,
    cand: OTHER_CLASSIC,
    ...extra,
  });
const native = (tab, extra = {}) =>
  route(tab, {
    runs: `${A},${B}`,
    baseline: A,
    cand: B,
    ...extra,
  });
const mixed = (tab, extra = {}) =>
  route(tab, {
    runs: `${ABSENT},${CLASSIC},${B},${A}`,
    baseline: CLASSIC,
    cand: A,
    ...extra,
  });
const reply = (result) => ({ data: { status: true, result } });
const catalogReply = (runs) =>
  reply({ results: runs, count: runs.length, offset: 0, has_more: false });
const refusal = (result, statusCode = 400) => ({ statusCode, result });

// A valid empty S1 analysis still contains the selected run identities.
function analysisReply(runs, params) {
  const baseline = runs.find(({ run_id }) => run_id === params.baseline);
  const candidate =
    baseline &&
    runs.find(
      ({ run_id }) => run_id === params.cand && run_id !== baseline.run_id,
    );
  const unavailable = { state: "unavailable", reason: "No examples in view." };
  return reply({
    dataset_id: DATASET,
    running: false,
    runs: runs.map((run) => ({
      ...run,
      dataset_id: DATASET,
      dataset_version_id: VERSION,
      experiment_id: null,
      task_kind: "graph",
      planned_trials: 0,
      recorded_trials: 0,
      missing_trials: 0,
    })),
    baseline_run_id: baseline?.run_id ?? null,
    baseline_label: baseline?.label ?? null,
    candidate_run_id: candidate?.run_id ?? null,
    examples_in_view: 0,
    examples_total: 0,
    scope: { complete: true, population: "full_filtered_plan" },
    metrics: [],
    verdicts: [],
    default_evals: [],
    breakdown_options: [],
    observed_failures: null,
    preference: null,
    human: null,
    agent: null,
    worklist: null,
    breakdown: null,
    pattern: null,
    root_causes: null,
    availability: Object.fromEntries(
      [
        "uncertainty",
        "candidate",
        "root_causes",
        "ops",
        "actions",
        "preference",
        "human",
        "agent",
        "worklist",
        "breakdown",
      ].map((key) => [key, unavailable]),
    ),
  });
}
const isResults = ({ url }) => url === RESULTS || url === ANALYSIS;
const bareCall = ({ url, params }) => ({ url, params });
const getIsCatalog = ({ url, params }) =>
  url === CATALOG.url &&
  Object.keys(params).length === Object.keys(CATALOG.params).length &&
  Object.entries(CATALOG.params).every(([key, value]) => params[key] === value);
const gate = () => {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
};

let client;
let clock;
afterEach(() => {
  cleanup();
  client?.clear();
  useRunActionConfirmStore.getState().close();
  focusManager.setFocused(undefined);
  onlineManager.setOnline(true);
  clock?.mockRestore();
  get.mockReset();
  enqueueSnackbar.mockClear();
});

function NativeCatalog() {
  useRunConfigs(DATASET);
  return null;
}

function mount(
  entry,
  { catalog = () => catalogReply(RUNS), nativeCatalog = false } = {},
) {
  const calls = [];
  const locations = [];
  let current;
  let navigate;
  let nowOffset = 0;
  const realNow = Date.now;
  clock = vi.spyOn(Date, "now").mockImplementation(() => realNow() + nowOffset);
  get.mockImplementation(async (url, { params = {} } = {}) => {
    calls.push({ url, params, at: current });
    if (url === RUNS_URL)
      return params.include ? catalog() : catalogReply(RUNS);
    if (url === endpoints.develop.getDatasetList())
      return reply({ datasets: [] });
    if (url === RESULTS || url === ANALYSIS) {
      if (
        JSON.stringify(params).includes("legacy:") &&
        !params.filter?.startsWith("eq(status,")
      )
        throw refusal(VALIDATOR);
      const runs = RUNS.filter(({ run_id }) =>
        params.runs?.split(",").includes(run_id),
      );
      if (url === ANALYSIS) return analysisReply(runs, params);
      return reply({
        total: 0,
        rows: [],
        summary: { runs, metrics: [], examples_total: 0 },
        columns: {},
        pagination: { page: 0, has_more: false },
        scope: { complete: true },
      });
    }
    if (url.endsWith("/paths/"))
      return reply({ paths: [], steps: [], edges: [] });
    return reply({ results: [] });
  });
  client = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    defaultOptions: {
      queries: {
        staleTime: 5000,
        gcTime: 60000,
        refetchOnWindowFocus: true,
        refetchOnMount: true,
        refetchOnReconnect: true,
        retry: 1,
        retryDelay: 0, // Shorten app backoff only; hook-specific retries remain real.
      },
    },
  });
  function RouterProbe() {
    const { pathname, search, hash } = useLocation();
    current = `${pathname}${search}${hash}`;
    if (locations.at(-1) !== current) locations.push(current);
    navigate = useNavigate();
    return useRoutes(routes);
  }
  render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        <AuthContext.Provider value={auth}>
          <HelmetProvider>
            <SnackbarProvider>
              <MemoryRouter
                initialEntries={[entry]}
                future={{
                  v7_startTransition: true,
                  v7_relativeSplatPath: true,
                }}
              >
                <Suspense fallback={null}>
                  <RouterProbe />
                </Suspense>
                {nativeCatalog && <NativeCatalog />}
              </MemoryRouter>
            </SnackbarProvider>
          </HelmetProvider>
        </AuthContext.Provider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
  return {
    calls,
    locations,
    go: (to) =>
      act(async () => {
        navigate(to);
      }),
    at: () => current,
    byLocation: (href) => calls.filter(({ at }) => at === href),
    focus: async () => {
      nowOffset += 6000;
      await act(async () => {
        focusManager.setFocused(false);
      });
      await act(async () => {
        focusManager.setFocused(true);
      });
    },
    reconnect: async () => {
      nowOffset += 6000;
      await act(async () => {
        onlineManager.setOnline(false);
      });
      await act(async () => {
        onlineManager.setOnline(true);
      });
    },
  };
}

async function settle() {
  // Let enabled observers mount, their HTTP/retries settle, and React render
  // the terminal snapshot before asserting a negative transport/notice history.
  await act(async () => {});
  await waitFor(() => expect(client.isFetching()).toBe(0), { timeout: 4500 });
  await act(async () => {});
}

function assertBlockedTransport(
  calls,
  { mixedSelection = false, catalogRequired = true } = {},
) {
  expect
    .soft(calls.filter(isResults), "blocked Results/Analysis GETs (all params)")
    .toEqual([]);
  expect
    .soft(
      calls.filter(({ url }) => /\/paths\/?(?:\?|$)/.test(url)),
      "blocked Paths GETs",
    )
    .toEqual([]);
  if (mixedSelection) {
    if (catalogRequired)
      expect
        .soft(
          calls.some(
            ({ url, params }) =>
              url === CATALOG.url && params.include === CATALOG.params.include,
          ),
          "actual catalog GET",
        )
        .toBe(true);
    // Every allowed call, including retries, must be the dataset catalog; no selected ids.
    expect
      .soft(
        calls.filter((call) => !getIsCatalog(call)).map(bareCall),
        "unexpected GETs alongside the id-free dataset catalog",
      )
      .toEqual([]);
  } else {
    expect.soft(calls.map(bareCall), "all blocked subtree GETs").toEqual([]);
  }
}

function controls(name) {
  return [
    ...screen.queryAllByRole("button", { name }),
    ...screen.queryAllByRole("link", { name }),
  ];
}

function assertShell(tab, state = "classic") {
  const name = TAB_NAME[tab];
  const classicTitle = ["Matrix", "Paths"].includes(name)
    ? `${name} isn't available for classic experiments`
    : `${name} isn’t available for classic experiments`;
  const title =
    state === "classic"
      ? classicTitle
      : `This selection can’t be compared in ${name}`;
  const body =
    state === "classic"
      ? CLASSIC_BODY
      : state === "fallback"
        ? FALLBACK_BODY
        : MIXED_BODY;
  const actionName = state === "success" || state === "pending" ? SOLO : BACK;
  expect
    .soft(screen.queryAllByRole("heading", { name: title }), title)
    .toHaveLength(1);
  expect
    .soft(screen.queryAllByText(body, { exact: true }), body)
    .toHaveLength(1);
  expect
    .soft(screen.queryAllByText("Compare runs", { exact: true }))
    .toHaveLength(1);
  expect
    .soft(
      screen
        .queryAllByText(name, { exact: true })
        .some(
          (el) =>
            !el.closest(
              'a, button, [role="tab"], [role="link"], [role="button"]',
            ),
        ),
      "plain current tab",
    )
    .toBe(true);
  expect.soft(screen.queryAllByRole("tab")).toEqual([]);
  expect.soft(screen.queryAllByRole("alert")).toEqual([]);
  expect.soft(screen.queryAllByRole("dialog")).toEqual([]);
  for (const hidden of [
    /^(share|copy link)$/i,
    /^iterate$/i,
    /^(baseline|candidate|retry)$/i,
  ]) {
    expect.soft(controls(hidden)).toEqual([]);
  }
  const actions = controls(actionName);
  expect.soft(actions, actionName).toHaveLength(1);
  expect
    .soft(controls(state === "classic" || state === "fallback" ? SOLO : BACK))
    .toHaveLength(state === "pending" ? 1 : 0);
  return actions[0];
}

async function assertBack(action, view) {
  if (!action) return; // Missing action was already reported by the shell oracle.
  fireEvent.click(action);
  await waitFor(() => expect(view.at()).toBe(EXPERIMENTS));
}

const classicCases = [
  [
    "Classic Data",
    "data",
    classic("data", { from: "/dashboard/develop/dead-end?tab=data" }),
  ],
  ["Classic Summary", "summary", classic("summary")],
  [
    "no-example Data row link",
    "data",
    classic("data", { row: ROW, run: CLASSIC }),
  ],
  [
    "no-example Summary row link",
    "summary",
    classic("summary", { row: ROW, run: CLASSIC }),
  ],
  [
    "baseline only without explicit runs",
    "data",
    route("data", { baseline: ` ${CLASSIC} `, cand: B }),
  ],
  [
    "candidate only without explicit runs",
    "summary",
    route("summary", { baseline: A, cand: ` ${CLASSIC} ` }),
  ],
  [
    "whitespace-padded percent-encoded Classic selectors",
    "data",
    route("data", {
      runs: ` ${CLASSIC} , ${OTHER_CLASSIC} `,
      baseline: ` ${CLASSIC} `,
      cand: ` ${OTHER_CLASSIC} `,
    }),
  ],
  ["forced Matrix", "matrix", classic("matrix")],
  ["forced Paths", "paths", classic("paths")],
];

it.each(classicCases)(
  "h14 blocks %s without any comparison subtree GET",
  async (_label, tab, href) => {
    const view = mount(href);
    await settle();
    await view.focus();
    await settle();
    await view.reconnect();
    await settle();
    assertBlockedTransport(view.calls);
    expect.soft(enqueueSnackbar.mock.calls).toEqual([]);
    expect.soft(view.locations).toEqual([href]);
    await assertBack(assertShell(tab), view);
  },
);

const pill = JSON.stringify([{ type: "error", run: CLASSIC }]);
const predicate = `and(eq(status, "error"), eq(run_id, "${CLASSIC}"))`;
const mixedCases = [
  [
    "MIXED Data",
    "data",
    mixed("data", {
      row: ROW,
      run: B,
      from: "/dashboard/develop/dead-end",
      filters: pill,
      diff: "on",
    }),
  ],
  [
    "MIXED Summary",
    "summary",
    mixed("summary", {
      row: ROW,
      run: B,
      from: "/dashboard/develop/dead-end",
      filters: pill,
    }),
  ],
  [
    "Classic baseline with native runs",
    "summary",
    native("summary", { baseline: CLASSIC }),
  ],
  [
    "Classic candidate with native runs",
    "summary",
    native("summary", { cand: CLASSIC }),
  ],
  [
    "run-valued filter pill with native runs",
    "data",
    native("data", { filters: pill }),
  ],
  [
    "typed run_id predicate with native runs",
    "data",
    native("data", { filter: predicate }),
  ],
  [
    "Classic ninth token with eight native runs",
    "data",
    native("data", { runs: [...IDS, CLASSIC].join(",") }),
  ],
];

it.each(mixedCases)(
  "h14 blocks %s with only an id-free dataset catalog GET",
  async (_label, tab, href) => {
    const pending = gate();
    const view = mount(href, { catalog: () => pending.promise });
    await waitFor(() =>
      expect(
        view.calls.some(
          ({ params }) => params.include === CATALOG.params.include,
        ),
      ).toBe(true),
    );
    assertBlockedTransport(view.calls, { mixedSelection: true });
    const solo = assertShell(tab, "pending");
    if (solo) {
      expect.soft(solo.matches(":disabled, [aria-disabled='true']")).toBe(true);
      fireEvent.click(solo);
    }
    const [back] = controls(BACK);
    if (back)
      expect
        .soft(back.matches(":disabled, [aria-disabled='true']"))
        .toBe(false);
    expect.soft(view.locations).toEqual([href]);
    expect.soft(enqueueSnackbar.mock.calls).toEqual([]);

    // Catalog order is A then B, but MIXED Data/Summary list B before A,
    // after a selected native id absent from the catalog.
    await act(async () => {
      pending.resolve(catalogReply(RUNS));
    });
    await settle();
    assertBlockedTransport(view.calls, { mixedSelection: true });
    expect.soft(view.locations).toEqual([href]);
    expect.soft(enqueueSnackbar.mock.calls).toEqual([]);
    const action = assertShell(tab, "success");
    if (action) {
      expect
        .soft(action.matches(":disabled, [aria-disabled='true']"))
        .toBe(false);
      fireEvent.click(action);
      const first = _label.startsWith("MIXED") ? B : A;
      await waitFor(() => expect(view.at()).toBe(route(tab, { runs: first })));
      // Catch carried params even if a later native default would remove them.
      expect(view.locations).toEqual([href, route(tab, { runs: first })]);
    }
  },
);

it("h14 backs out of MIXED when the selected native run is absent from the catalog", async () => {
  const href = route("summary", {
    runs: `${CLASSIC},${ABSENT}`,
    baseline: A,
    cand: B,
  });
  const view = mount(href);
  await settle();
  await view.focus();
  await settle();
  await view.reconnect();
  await settle();
  assertBlockedTransport(view.calls, { mixedSelection: true });
  expect.soft(enqueueSnackbar.mock.calls).toEqual([]);
  expect.soft(view.locations).toEqual([href]);
  await assertBack(assertShell("summary", "fallback"), view);
});

it("h14 owns a delayed MIXED catalog failure without toasts through focus and reconnect", async () => {
  const pending = gate();
  const href = mixed("summary");
  const view = mount(href, { catalog: () => pending.promise });
  await waitFor(() =>
    expect(
      view.calls.some(
        ({ params }) => params.include === CATALOG.params.include,
      ),
    ).toBe(true),
  );
  assertShell("summary", "pending");
  await act(async () => {
    pending.reject(refusal(CATALOG_ERROR));
  });
  await settle();
  assertShell("summary", "fallback");
  await view.focus();
  await settle();
  await view.reconnect();
  await settle();
  assertBlockedTransport(view.calls, { mixedSelection: true });
  expect.soft(view.locations).toEqual([href]);
  expect.soft(enqueueSnackbar.mock.calls).toEqual([]);
  await assertBack(assertShell("summary", "fallback"), view);
}, 15000);

it.each([
  [
    "Classic runs",
    {
      runs: `${CLASSIC},${OTHER_CLASSIC}`,
      baseline: CLASSIC,
      cand: OTHER_CLASSIC,
    },
    false,
  ],
  [
    "Classic operand outside runs",
    { runs: `${A},${B}`, baseline: CLASSIC, cand: B },
    true,
  ],
])(
  "h14 redirects the bare index with %s to blocked Data without an index lookup",
  async (_label, params, mixedSelection) => {
    const href = route(null, params);
    const data = route("data", params);
    const view = mount(href);
    await waitFor(() => expect(view.at()).toMatch(/\/compare\/data\?/));
    await settle();
    expect
      .soft(view.byLocation(href), "pre-redirect dataset run lookup")
      .toEqual([]);
    assertBlockedTransport(
      view.calls.filter(({ at }) => at !== href),
      { mixedSelection },
    );
    expect.soft(view.locations).toEqual([href, data]);
    expect.soft(enqueueSnackbar.mock.calls).toEqual([]);
    assertShell("data", mixedSelection ? "success" : "classic");
  },
);

it("h14 keeps Classic blocked in warm native to Classic to native history", async () => {
  const nativeHref = native("data");
  const classicHref = classic("data");
  const view = mount(nativeHref);
  await settle();
  expect(view.byLocation(nativeHref).some(({ url }) => url === RESULTS)).toBe(
    true,
  );
  await view.go(classicHref);
  await settle();
  await view.focus();
  await settle();
  await view.reconnect();
  await settle();
  assertBlockedTransport(view.byLocation(classicHref));
  assertShell("data");
  expect.soft(view.at()).toBe(classicHref);
  expect.soft(enqueueSnackbar.mock.calls).toEqual([]);
  const beforeReturn = view.calls.length;
  await view.go(-1);
  await settle();
  expect(view.at()).toBe(nativeHref);
  expect(
    view.calls
      .slice(beforeReturn)
      .some(
        ({ at, url, params }) =>
          at === nativeHref &&
          url === RESULTS &&
          params.page === 0 &&
          !params.shape,
      ),
  ).toBe(true);
  await view.go(1);
  await settle();
  assertBlockedTransport(view.byLocation(classicHref));
  assertShell("data");
  expect
    .soft(view.locations)
    .toEqual([nativeHref, classicHref, nativeHref, classicHref]);
  expect.soft(enqueueSnackbar.mock.calls).toEqual([]);
});

it("h14 does not carry a native run-action dialog into a blocked route", async () => {
  const href = classic("data");
  const view = mount(native("data"));
  await settle();
  const title = "Restart Support 2?";
  act(() => {
    void confirmRunAction({
      title,
      content: "Restart the run.",
      confirmLabel: "Restart",
    });
  });
  expect(await screen.findByRole("dialog", { name: title })).toBeVisible();
  await view.go(href);
  await settle();
  assertBlockedTransport(view.byLocation(href));
  assertShell("data");
  expect
    .soft(screen.queryByRole("dialog", { name: title }))
    .not.toBeInTheDocument();
  expect.soft(view.at()).toBe(href);
  expect.soft(enqueueSnackbar.mock.calls).toEqual([]);
});

it("h14 does not let the MIXED observer claim failures from an overlapping native catalog", async () => {
  const nativeHref = native("summary");
  const blockedHref = mixed("summary");
  let fail = false;
  const view = mount(nativeHref, {
    nativeCatalog: true,
    catalog: () => {
      if (fail) throw refusal(CATALOG_ERROR, 404);
      return catalogReply(RUNS);
    },
  });
  await settle();
  await view.go(blockedHref);
  await settle();
  assertBlockedTransport(view.byLocation(blockedHref), {
    mixedSelection: true,
  });
  assertShell("summary", "success");
  expect.soft(enqueueSnackbar.mock.calls).toEqual([]);
  fail = true;
  const beforeFocus = view.calls.length;
  await view.focus();
  await settle();
  expect
    .soft(
      view.calls
        .slice(beforeFocus)
        .filter(({ params }) => params.include === CATALOG.params.include)
        .length,
      "independent refetches from both catalog observers",
    )
    .toBe(2);
  assertShell("summary", "fallback");
  const nativeError = [[CATALOG_ERROR, { variant: "error" }]];
  expect
    .soft(
      enqueueSnackbar.mock.calls,
      "native error only, with BASE text and options",
    )
    .toEqual(nativeError);
  await view.reconnect();
  await settle();
  assertShell("summary", "fallback");
  expect
    .soft(
      enqueueSnackbar.mock.calls,
      "no additional blocked catalog toast on reconnect",
    )
    .toEqual(nativeError);
  expect.soft(view.at()).toBe(blockedHref);
  await view.go(-1);
  await settle();
  expect(view.at()).toBe(nativeHref);
}, 15000);

it("h14 preserves native Summary baseline=none and its Analysis read", async () => {
  const href = native("summary", { baseline: "none" });
  const view = mount(href);
  await settle();
  expect(view.calls.map(bareCall)).toContainEqual({
    url: ANALYSIS,
    params: { runs: `${A},${B}`, baseline: "none", include: "root_causes" },
  });
  expect(view.locations).toEqual([href]);
  expect(
    screen.getByText(
      "No examples match this selection. An empty selection is not a passing result.",
    ),
  ).toBeVisible();
  expect(enqueueSnackbar.mock.calls).toEqual([]);
});

it("h14 preserves native empty-selection defaults and subsequent Results reads", async () => {
  const href = route("data");
  const view = mount(href);
  await settle();
  expect(view.at()).toBe(native("data"));
  expect(view.calls.map(bareCall)).toContainEqual({
    url: RESULTS,
    params: expect.objectContaining({
      runs: `${A},${B}`,
      baseline: A,
      page: 0,
    }),
  });
  expect(enqueueSnackbar.mock.calls).toEqual([]);
});

it("h14 preserves native Results reads with a legacy-looking non-run filter literal", async () => {
  const filter = `eq(status, "${CLASSIC}")`;
  const href = native("data", { filter });
  const view = mount(href);
  await settle();
  expect(view.calls.map(bareCall)).toContainEqual({
    url: RESULTS,
    params: expect.objectContaining({
      runs: `${A},${B}`,
      baseline: A,
      page: 0,
      filter,
    }),
  });
  expect(view.locations).toEqual([href]);
  expect(enqueueSnackbar.mock.calls).toEqual([]);
});

const expressionFilters = (expr) =>
  JSON.stringify([
    { type: "split", values: ["test"] },
    { type: "expression", expr },
  ]);

it.each([
  `run('${CLASSIC}').latency > 1`,
  `RuN ( “${CLASSIC}” ).latency > 1`,
  `run("legacy\\:${CLASSIC.slice("legacy:".length)}").latency > 1`,
])(
  "h14 blocks a classic expression operand from native reads: %s",
  async (expr) => {
    const filters = expressionFilters(expr);
    const href = native("data", { filters });
    const view = mount(href);
    await settle();
    expect(view.calls.filter(isResults)).toEqual([]);
    expect(enqueueSnackbar.mock.calls).toEqual([]);
  },
);

it("h14 keeps a run-like expression inside a string literal on native reads", async () => {
  const filters = expressionFilters(
    `output.message = 'run("${CLASSIC}").latency > 1'`,
  );
  const href = native("data", { filters });
  const view = mount(href);
  await settle();
  expect(view.calls.filter(({ url }) => url === RESULTS)).toContainEqual(
    expect.objectContaining({
      params: expect.objectContaining({ filters }),
    }),
  );
});

// Frozen P0 fixtures. P3 can compare the new predicate against the same list;
// operand decoding and trimming belong to the route, not to this predicate.
const legacyVerdicts = [
  [CLASSIC, true],
  ["legacy:old", true],
  ["legacy:", true],
  [A, false],
  ["none", false],
  [`session:${A}`, false],
  [` ${CLASSIC}`, false],
  [encodeURIComponent(CLASSIC), false],
  ["Legacy:old", false],
  ["xlegacy:old", false],
  ["", false],
  [null, false],
  [undefined, false],
  [42, false],
];

it("K4 keeps the Compare and Side by side legacy-id predicates in parity", () => {
  const workspaceVerdicts = legacyVerdicts.map(([id]) => isLegacyId(id));
  expect(workspaceVerdicts).toEqual(
    legacyVerdicts.map(([, verdict]) => verdict),
  );
  expect(legacyVerdicts.map(([id]) => isCompareLegacyId(id))).toEqual(
    workspaceVerdicts,
  );
});
