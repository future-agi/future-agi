import React from "react";
import { createTheme, ThemeProvider } from "@mui/material/styles";
import { render as renderPage } from "@testing-library/react";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import settle from "axios/unsafe/core/settle.js";
import { enqueueSnackbar } from "notistack";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { datasetRunsKey, datasetRunsParams } from "src/api/develop/runs";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { customShadows } from "src/theme/custom-shadows";
import { palette } from "src/theme/palette";
import axios from "src/utils/axios";
import { handleError } from "src/utils/queryErrorHandler";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import ExperimentDataView from "../../ExperimentData/ExperimentDataView";
import EvalBaselineChips from "../EvalBaselineChips";

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

const EXPERIMENT = "00000000-0000-0000-0000-000000000001";
const BASE = "00000000-0000-0000-0000-00000000000a";
const NEXT = "00000000-0000-0000-0000-00000000000b";
const THIRD = "00000000-0000-0000-0000-00000000000c";
const DATASET = "00000000-0000-0000-0000-000000000002";
const URL = `/model-hub/experiments/v2/${EXPERIMENT}/ci-summary/`;
const HINT = "No dataset baseline is pinned, so eval movement isn't shown.";
const NO_PIN = "No baseline run is pinned";
const ERROR_LINE = "Could not read how the evals moved against the baseline";
const SERVER_CAUSE = "The server ran into a problem.";
const PINNED_FAILED =
  "Couldn't load the results for Base, the pinned baseline.";
const RUNS = [
  { run_id: BASE, label: "Base" },
  { run_id: NEXT, label: "Next" },
  { run_id: THIRD, label: "Third" },
];
const adapter = axios.defaults.adapter;
const request = axios.get.bind(axios);
let client;
let get;

function respondWith(status, data) {
  axios.defaults.adapter = (config) =>
    new Promise((resolve, reject) => {
      settle(resolve, reject, {
        config,
        data: JSON.stringify(
          status === 200 ? data : { status: false, result: data },
        ),
        headers: { "content-type": "application/json" },
        status,
        statusText: String(status),
      });
    });
}

const catalogKey = [...datasetRunsKey(DATASET), datasetRunsParams()];
const catalogResponse = (pin) => ({
  data: { status: true, result: { pinned_run_id: pin, results: [] } },
});

function setPin(pin) {
  client.setQueryData(catalogKey, catalogResponse(pin));
}

function renderFor({ pin, runs = RUNS.slice(0, 2) } = {}) {
  client.setQueryData(["experiment", EXPERIMENT], {
    data: { status: true, result: { dataset_id: DATASET } },
  });
  if (pin !== undefined) setPin(pin);
  render(
    <QueryClientProvider client={client}>
      <EvalBaselineChips
        experimentId={EXPERIMENT}
        baselineId={BASE}
        runs={runs}
        onMovement={vi.fn()}
      />
    </QueryClientProvider>,
  );
}

function errorToasts() {
  return enqueueSnackbar.mock.calls.filter(
    ([, options]) => options?.variant === "error",
  );
}

beforeEach(() => {
  client = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
  });
  get = vi.spyOn(axios, "get");
  enqueueSnackbar.mockClear();
});

afterEach(() => {
  cleanup();
  client.clear();
  get.mockRestore();
  axios.defaults.adapter = adapter;
  setLaunchOverrideForTest(null);
});

it("handles missing-pin replies from two runs as one inline hint and no error toasts", async () => {
  respondWith(409, NO_PIN);
  renderFor({ runs: RUNS });

  await waitFor(() => expect(get).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(get).toHaveBeenCalledWith(URL, { params: { run_id: NEXT } });
  expect(get).toHaveBeenCalledWith(URL, { params: { run_id: THIRD } });
  expect.soft(errorToasts()).toEqual([]);
  expect(await screen.findByText(HINT, { exact: true })).toBeInTheDocument();
  expect(screen.queryByText(ERROR_LINE)).not.toBeInTheDocument();
});

it.each([null, ""])(
  "does not read movement for known empty pin %j",
  async (pin) => {
    respondWith(409, NO_PIN);
    renderFor({ pin });

    expect.soft(get.mock.calls.some(([path]) => path === URL)).toBe(false);
    expect(await screen.findByText(HINT, { exact: true })).toBeInTheDocument();
    expect(get.mock.calls.some(([path]) => path === URL)).toBe(false);
    expect(errorToasts()).toEqual([]);
  },
);

it("offers an enabled pin action from the Results Data page with no pinned run", async () => {
  setLaunchOverrideForTest({ launch: true, experimentsBasic: true });
  setPin(null);
  const runs = RUNS.slice(0, 2).map((run) => ({
    ...run,
    experiment_id: EXPERIMENT,
    dataset_id: DATASET,
    status: "Completed",
    comparison_group: "same-plan",
  }));
  const ok = (result) => ({ data: { status: true, result } });
  respondWith(409, NO_PIN);
  get.mockImplementation(async (url, config) => {
    const { params } = config ?? {};
    switch (url) {
      case URL:
        return request(url, config);
      case `/model-hub/experiments/v2/${EXPERIMENT}/`:
        return ok({
          dataset_id: DATASET,
          runs,
          runs_has_more: false,
          runs_total: runs.length,
        });
      case `/model-hub/datasets/${DATASET}/runs/`:
        return ok({
          results: runs,
          count: runs.length,
          offset: params.offset,
          has_more: false,
          pinned_run_id: null,
        });
      case `/model-hub/datasets/${DATASET}/results/`:
        return ok({
          rows: [],
          total: 0,
          summary: { runs, metrics: [], dataset_baseline: null },
          pagination: { page: params.page, has_more: false },
          scope: { complete: true },
        });
      default:
        return ok({ results: [], datasets: [], columns: [] });
    }
  });

  const path = "/dashboard/develop/experiment";
  renderPage(
    <QueryClientProvider client={client}>
      <AuthContext.Provider value={{ user: { id: "operator" }, role: "Owner" }}>
        <ThemeProvider
          theme={createTheme({
            palette: palette("light"),
            customShadows: customShadows("light"),
          })}
        >
          <MemoryRouter
            initialEntries={[`${path}/${EXPERIMENT}/data?baseline=${BASE}`]}
          >
            <Routes>
              <Route
                path={`${path}/:experimentId/data`}
                element={<ExperimentDataView />}
              />
            </Routes>
          </MemoryRouter>
        </ThemeProvider>
      </AuthContext.Provider>
    </QueryClientProvider>,
  );

  fireEvent.click(
    await screen.findByRole("button", { name: /show the runs/i }),
  );
  fireEvent.click(await screen.findByLabelText("Next menu"));
  const pin = await screen.findByRole("menuitem", {
    name: "Pin as dataset baseline",
  });
  expect(pin).toBeVisible();
  expect(pin).not.toHaveAttribute("aria-disabled", "true");
  expect(await screen.findByText(HINT)).toBeVisible();
  expect(get.mock.calls.some(([url]) => url === URL)).toBe(false);
  expect(errorToasts()).toEqual([]);
});

it.each([
  [409, "Run cannot be compared with the current baseline", null],
  [500, NO_PIN, SERVER_CAUSE],
])(
  "keeps the inline failure without an error toast for HTTP %s: %s",
  async (status, message, cause) => {
    respondWith(status, message);
    renderFor({ pin: BASE });

    // The row names the cause (the server's words for a refusal) and
    // offers Retry; no toast repeats it.
    expect(await screen.findByText(cause ?? message)).toBeInTheDocument();
    expect(screen.getByText(PINNED_FAILED)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeEnabled();
    expect(errorToasts()).toEqual([]);
    expect(screen.queryByText(HINT)).not.toBeInTheDocument();
  },
);

it("replaces the missing-pin hint with a genuine refetch error", async () => {
  respondWith(409, NO_PIN);
  renderFor();
  expect(await screen.findByText(HINT)).toBeInTheDocument();
  expect(errorToasts()).toEqual([]);

  respondWith(500, "CI summary service unavailable");
  await act(async () => {
    await client.invalidateQueries({ queryKey: ["develop", "eval-movement"] });
  });

  expect(await screen.findByText(SERVER_CAUSE)).toBeInTheDocument();
  expect(screen.queryByText(HINT)).not.toBeInTheDocument();
  expect(errorToasts()).toEqual([]);
});

it("waits for a catalog read already in flight and skips movement if it finds no pin", async () => {
  respondWith(409, NO_PIN);
  let finishCatalog;
  const catalog = client.fetchQuery({
    queryKey: catalogKey,
    queryFn: () =>
      new Promise((resolve) => {
        finishCatalog = resolve;
      }),
  });
  renderFor();
  expect.soft(get).not.toHaveBeenCalled();

  await act(async () => {
    finishCatalog(catalogResponse(null));
    await catalog;
  });

  expect(await screen.findByText(HINT)).toBeInTheDocument();
  expect(get).not.toHaveBeenCalled();
  expect(errorToasts()).toEqual([]);
});

it("reads movement once the catalog has a pinned run", async () => {
  respondWith(200, {
    experiment_id: EXPERIMENT,
    run_id: NEXT,
    baseline_run_id: BASE,
    evaluators: {},
    regressed_total: 0,
    passed: true,
  });
  renderFor({ pin: null });
  expect(await screen.findByText(HINT)).toBeInTheDocument();

  act(() => setPin(BASE));

  expect(
    await screen.findByText("No eval moved against baseline Base"),
  ).toBeInTheDocument();
  expect(get).toHaveBeenCalledTimes(1);
  expect(get).toHaveBeenCalledWith(URL, { params: { run_id: NEXT } });
  expect(screen.queryByText(HINT)).not.toBeInTheDocument();
  expect(errorToasts()).toEqual([]);
});
