import React from "react";
import {
  focusManager,
  onlineManager,
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { afterEach, expect, it, vi } from "vitest";
import {
  datasetRunsKey,
  datasetRunsParams,
  useDatasetRuns,
  useExperimentDetail,
} from "src/api/develop/runs";
import axios from "src/utils/axios";
import { handleError } from "src/utils/queryErrorHandler";
import { act, cleanup, render, screen, waitFor } from "src/utils/test-utils";
import EvalBaselineChips from "../EvalBaselineChips";

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

const EXPERIMENT = "exp-1";
const DATASET = "dataset-1";
const RUNS = [
  { run_id: "run-a", label: "Base" },
  { run_id: "run-b", label: "Next" },
  { run_id: "run-c", label: "Third" },
];
const EXPERIMENT_URL = `/model-hub/experiments/v2/${EXPERIMENT}/`;
const CATALOG_URL = `/model-hub/datasets/${DATASET}/runs/`;
const CATALOG_KEY = [...datasetRunsKey(DATASET), datasetRunsParams()];
const SUMMARY_URL = `${EXPERIMENT_URL}ci-summary/`;
const experiment = {
  dataset_id: DATASET,
  runs: RUNS,
  runs_has_more: false,
  runs_total: RUNS.length,
};
const ok = (result) => ({ data: { status: true, result } });
const catalog = (pin) => ({
  results: RUNS,
  count: RUNS.length,
  offset: 0,
  has_more: false,
  ...(pin === undefined ? {} : { pinned_run_id: pin }),
});
const HINT = "No dataset baseline is pinned, so eval movement isn't shown.";
const SERVER_CAUSE = "The server ran into a problem.";
const UNMOVED_LINE = "No eval moved against baseline Base";

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
}

function DataTabReads() {
  const { data } = useExperimentDetail(EXPERIMENT);
  useDatasetRuns(data?.dataset_id);
  return null;
}

let client;
afterEach(() => {
  cleanup();
  client.clear();
  focusManager.setFocused(undefined);
  onlineManager.setOnline(true);
  vi.restoreAllMocks();
  enqueueSnackbar.mockClear();
});

function renderChipsWithDataReads() {
  // Like the Data page, the components commit together, with the chips'
  // passive observer subscribed before the owner of the shared reads.
  render(
    <QueryClientProvider client={client}>
      <EvalBaselineChips
        experimentId={EXPERIMENT}
        baselineId="run-a"
        runs={RUNS}
        onMovement={vi.fn()}
      />
      <DataTabReads />
    </QueryClientProvider>,
  );
}

it.each([
  { name: "a known pin", pin: "run-a", line: UNMOVED_LINE },
  { name: "no pin field", missingPin: true, line: HINT },
  {
    name: "a summary failure",
    pin: "run-a",
    failRun: true,
    line: SERVER_CAUSE,
  },
  {
    name: "a stale catalog with a changed pin",
    stalePin: "run-a",
    pin: "run-d",
    failRun: true,
    line: SERVER_CAUSE,
  },
  { name: "a failed catalog", failCatalog: true, line: UNMOVED_LINE },
  {
    name: "an experiment detail read before the catalog",
    coldDetail: true,
    pin: "run-a",
    line: UNMOVED_LINE,
  },
])("reads each comparison once after $name settles", async (scenario) => {
  client = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    defaultOptions: { queries: { retry: false, staleTime: 5000 } },
  });
  if (!scenario.coldDetail) {
    client.setQueryData(["experiment", EXPERIMENT], ok(experiment));
  }
  if (scenario.stalePin) {
    client.setQueryData(CATALOG_KEY, ok(catalog(scenario.stalePin)), {
      updatedAt: Date.now() - 10_000,
    });
  }
  let pin = scenario.stalePin ?? scenario.pin ?? "run-a";
  const detailReply = deferred();
  const catalogReply = deferred();
  const summaries = [];
  const get = vi.spyOn(axios, "get").mockImplementation(async (url, config) => {
    switch (url) {
      case EXPERIMENT_URL:
        return detailReply.promise;
      case CATALOG_URL:
        return catalogReply.promise;
      case SUMMARY_URL: {
        const runId = config.params.run_id;
        summaries.push([runId, pin]);
        if (scenario.missingPin) {
          throw { statusCode: 409, result: "No baseline run is pinned" };
        }
        if (scenario.failRun && runId === "run-b") {
          throw {
            status: false,
            statusCode: 500,
            result: "Summary service unavailable",
          };
        }
        return {
          data: { baseline_run_id: pin, run_id: runId, evaluators: {} },
        };
      }
      default:
        throw new Error(`Unexpected request: ${url}`);
    }
  });

  renderChipsWithDataReads();
  if (scenario.coldDetail) {
    await waitFor(() =>
      expect(get).toHaveBeenCalledWith(EXPERIMENT_URL, expect.anything()),
    );
    expect.soft(summaries).toEqual([]);
    await act(async () => detailReply.resolve(ok(experiment)));
  }
  await waitFor(() =>
    expect(get).toHaveBeenCalledWith(CATALOG_URL, expect.anything()),
  );
  expect.soft(summaries).toEqual([]);

  await act(async () => {
    if (scenario.failCatalog) {
      catalogReply.reject(new Error("Catalog unavailable"));
    } else {
      pin = scenario.pin ?? pin;
      catalogReply.resolve(ok(catalog(scenario.pin)));
    }
  });

  if (scenario.stalePin) {
    await screen.findByText(/not this view's baseline/);
    // The new pin is named even when no run list has its label.
    expect(
      await screen.findByText(
        "Couldn't load the results for run-d, the new baseline.",
      ),
    ).toBeVisible();
    expect(screen.getByTestId("eval-baseline-tag-run-d")).toBeVisible();
  }
  const lines = await screen.findAllByText(scenario.line);
  expect(lines).toHaveLength(scenario.failRun || scenario.missingPin ? 1 : 2);
  expect.soft(summaries.sort()).toEqual([
    ["run-b", pin],
    ["run-c", pin],
  ]);
  expect
    .soft(get.mock.calls.filter(([url]) => url === CATALOG_URL))
    .toHaveLength(1);
  // A failed read is named inline with Retry, never as an error toast.
  expect(enqueueSnackbar.mock.calls).toEqual([]);
});

it.each([
  ["focus", (active) => focusManager.setFocused(active)],
  ["reconnect", (active) => onlineManager.setOnline(active)],
])("waits for the stale catalog refresh on %s", async (_, setActive) => {
  client = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    defaultOptions: { queries: { retry: false, staleTime: 5000 } },
  });
  client.setQueryData(["experiment", EXPERIMENT], ok(experiment));
  client.setQueryData(CATALOG_KEY, ok(catalog("run-a")));
  let pin = "run-a";
  const catalogReply = deferred();
  const summaries = [];
  const get = vi.spyOn(axios, "get").mockImplementation(async (url, config) => {
    if (url === CATALOG_URL) return catalogReply.promise;
    expect(url).toBe(SUMMARY_URL);
    const runId = config.params.run_id;
    summaries.push([runId, pin]);
    if (pin === "run-d" && runId === "run-b") {
      throw {
        status: false,
        statusCode: 500,
        result: "Summary service unavailable",
      };
    }
    return { data: { baseline_run_id: pin, run_id: runId, evaluators: {} } };
  });

  renderChipsWithDataReads();
  expect(await screen.findAllByText(UNMOVED_LINE)).toHaveLength(2);
  act(() => {
    setActive(false);
    const updatedAt = Date.now() - 16_000;
    client.setQueryData(CATALOG_KEY, ok(catalog(pin)), { updatedAt });
    client.setQueriesData(
      { queryKey: ["develop", "eval-movement", EXPERIMENT] },
      (data) => data,
      { updatedAt },
    );
  });
  summaries.length = 0;
  pin = "run-d";
  await act(async () => setActive(true));
  await waitFor(() =>
    expect(get).toHaveBeenCalledWith(CATALOG_URL, expect.anything()),
  );
  expect.soft(summaries).toEqual([]);
  expect
    .soft(screen.getByTestId("eval-chips-run-c"))
    .toHaveTextContent(UNMOVED_LINE);

  const beforeCatalogSettles = summaries.length;
  await act(async () => catalogReply.resolve(ok(catalog(pin))));
  await waitFor(() => expect(summaries).toHaveLength(beforeCatalogSettles + 2));
  await waitFor(() => {
    expect(screen.getByText(/not this view's baseline/)).toBeVisible();
    expect(screen.getByText(SERVER_CAUSE)).toBeVisible();
  });
  expect.soft(summaries.sort()).toEqual([
    ["run-b", "run-d"],
    ["run-c", "run-d"],
  ]);
  expect(enqueueSnackbar.mock.calls).toEqual([]);
});
