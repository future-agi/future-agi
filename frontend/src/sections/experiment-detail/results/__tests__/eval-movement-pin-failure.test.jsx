// A failed eval movement read for a newly pinned baseline (grader S6): the
// ci-summary block names the new pin and the cause inline, offers Retry for
// that one read, raises no error toast, and tags the current pin as the
// Baseline as soon as it is saved.
import React from "react";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { afterEach, expect, it, vi } from "vitest";
import { pinReadCause } from "src/api/develop/eval-movement";
import {
  datasetRunsKey,
  datasetRunsParams,
  useDatasetRuns,
  useExperimentDetail,
  usePinBaseline,
} from "src/api/develop/runs";
import axios from "src/utils/axios";
import { handleError } from "src/utils/queryErrorHandler";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import EvalBaselineChips from "../EvalBaselineChips";

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

const EXPERIMENT = "exp-1";
const DATASET = "dataset-1";
const EXPERIMENT_URL = `/model-hub/experiments/v2/${EXPERIMENT}/`;
const SUMMARY_URL = `${EXPERIMENT_URL}ci-summary/`;
const CATALOG_URL = `/model-hub/datasets/${DATASET}/runs/`;
const PIN_URL = `/model-hub/datasets/${DATASET}/baseline/`;
const CATALOG_KEY = [...datasetRunsKey(DATASET), datasetRunsParams()];
const NEW_PIN_FAILED =
  "Couldn't load the results for run #5, the new baseline.";
const SERVER_CAUSE = "The server ran into a problem.";
const NEW_PIN_LINE = "#5 is the pinned dataset baseline";
const OLD_PIN_LINE = "#2 is the pinned dataset baseline";
const SERVER_FAILURE = {
  status: false,
  statusCode: 500,
  result: "Summary service unavailable",
};
const ok = (result) => ({ data: { status: true, result } });

function deferred() {
  let resolve;
  const promise = new Promise((yes) => {
    resolve = yes;
  });
  return { promise, resolve };
}

function catalog(pin, runs) {
  return ok({
    pinned_run_id: pin,
    results: runs,
    count: runs.length,
    offset: 0,
    has_more: false,
  });
}

function DataTabReads() {
  const { data } = useExperimentDetail(EXPERIMENT);
  useDatasetRuns(data?.dataset_id);
  return null;
}

let client;
let movementErrors;
afterEach(() => {
  cleanup();
  client.clear();
  vi.restoreAllMocks();
  enqueueSnackbar.mockClear();
});

function newClient() {
  movementErrors = [];
  client = new QueryClient({
    queryCache: new QueryCache({
      onError: (error, query) => {
        if (query.queryKey[1] === "eval-movement") {
          movementErrors.push(query.queryKey[3]);
        }
        handleError(error, query);
      },
    }),
    defaultOptions: { queries: { retry: false, staleTime: 5000 } },
  });
}

function errorToasts() {
  return enqueueSnackbar.mock.calls.filter(
    ([, options]) => options?.variant === "error",
  );
}

const ciSummaryReads = (get) =>
  get.mock.calls
    .filter(([url]) => url === SUMMARY_URL)
    .map(([, config]) => config.params.run_id);

/**
 * The grader's stale pin: the Data tab's catalog is cached with the old pin
 * #2 and 10 s old; its refresh answers the new pin #5. `fail(runId, n)`
 * decides whether the n-th read of a run fails.
 */
function renderStalePin({ viewRuns, baselineId, fail }) {
  newClient();
  const allRuns = [
    { run_id: "run-a", label: "#2" },
    { run_id: "run-b", label: "#3" },
    { run_id: "run-c", label: "#4" },
    { run_id: "run-d", label: "#5" },
  ];
  client.setQueryData(
    ["experiment", EXPERIMENT],
    ok({
      dataset_id: DATASET,
      runs: viewRuns,
      runs_has_more: false,
      runs_total: viewRuns.length,
    }),
  );
  client.setQueryData(CATALOG_KEY, catalog("run-a", allRuns), {
    updatedAt: Date.now() - 10_000,
  });
  const catalogReply = deferred();
  const attempts = {};
  const get = vi.spyOn(axios, "get").mockImplementation(async (url, config) => {
    if (url === CATALOG_URL) return catalogReply.promise;
    expect(url).toBe(SUMMARY_URL);
    const runId = config.params.run_id;
    attempts[runId] = (attempts[runId] ?? 0) + 1;
    if (fail(runId, attempts[runId])) throw { ...SERVER_FAILURE };
    return {
      data: {
        baseline_run_id: "run-d",
        run_id: runId,
        evaluators:
          runId === "run-b"
            ? { "m-accuracy": { regressed: 2, improved: 0, unchanged: 1 } }
            : {},
      },
    };
  });
  render(
    <QueryClientProvider client={client}>
      <EvalBaselineChips
        experimentId={EXPERIMENT}
        baselineId={baselineId}
        runs={viewRuns}
        onMovement={vi.fn()}
      />
      <DataTabReads />
    </QueryClientProvider>,
  );
  return {
    get,
    async landNewPin() {
      await waitFor(() =>
        expect(get).toHaveBeenCalledWith(CATALOG_URL, expect.anything()),
      );
      await act(async () => catalogReply.resolve(catalog("run-d", allRuns)));
    },
  };
}

const HARNESS_VIEW = [
  { run_id: "run-a", label: "#2" },
  { run_id: "run-b", label: "#3" },
  { run_id: "run-c", label: "#4" },
];

it("names the new pinned run inline with Retry when its read fails", async () => {
  const page = renderStalePin({
    viewRuns: HARNESS_VIEW,
    baselineId: "run-a",
    fail: (runId) => runId === "run-b",
  });
  await page.landNewPin();

  const headline = await screen.findByText(NEW_PIN_FAILED);
  const row = headline.closest('[data-testid="eval-chips-run-b"]');
  expect(row).not.toBeNull();
  expect(row).toHaveTextContent(SERVER_CAUSE);
  expect(within(row).getByRole("button", { name: "Retry" })).toBeEnabled();
  expect(screen.getByText(NEW_PIN_LINE)).toBeVisible();
  expect.soft(screen.queryByText(OLD_PIN_LINE)).not.toBeInTheDocument();
  expect.soft(errorToasts()).toEqual([]);
  expect
    .soft(enqueueSnackbar)
    .not.toHaveBeenCalledWith("Something went wrong", expect.anything());

  // It is part of the page, not a toast: it is still there later.
  await act(async () => new Promise((resolve) => setTimeout(resolve, 50)));
  expect(screen.getByText(NEW_PIN_FAILED)).toBeVisible();
  expect(errorToasts()).toEqual([]);
});

it("retries only the failed read, one request per click, and shows its results", async () => {
  const page = renderStalePin({
    viewRuns: [...HARNESS_VIEW, { run_id: "run-d", label: "#5" }],
    baselineId: "run-d",
    fail: (runId, attempt) => runId === "run-b" && attempt < 3,
  });
  await page.landNewPin();
  const headline = await screen.findByText(NEW_PIN_FAILED);
  const row = headline.closest('[data-testid="eval-chips-run-b"]');
  await waitFor(() =>
    expect(screen.getByTestId("eval-chips-run-c")).toHaveTextContent(
      "No eval moved against baseline #5",
    ),
  );
  expect(ciSummaryReads(page.get).sort()).toEqual(["run-a", "run-b", "run-c"]);

  // The first Retry fails again: one more read, the line stays.
  fireEvent.click(within(row).getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(ciSummaryReads(page.get)).toHaveLength(4));
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(movementErrors).toEqual(["run-b", "run-b"]);
  await waitFor(() =>
    expect(
      within(screen.getByTestId("eval-chips-run-b")).getByRole("button", {
        name: "Retry",
      }),
    ).toBeEnabled(),
  );
  expect(screen.getByText(NEW_PIN_FAILED)).toBeVisible();
  expect(ciSummaryReads(page.get).at(-1)).toBe("run-b");

  // The second Retry succeeds and the chips replace the line.
  fireEvent.click(
    within(screen.getByTestId("eval-chips-run-b")).getByRole("button", {
      name: "Retry",
    }),
  );
  expect(
    await screen.findByTestId("eval-chip-worse-m-accuracy-run-b"),
  ).toHaveTextContent("2");
  expect(screen.queryByText(NEW_PIN_FAILED)).not.toBeInTheDocument();
  expect(ciSummaryReads(page.get)).toHaveLength(5);
  expect(ciSummaryReads(page.get).slice(3)).toEqual(["run-b", "run-b"]);
  expect(errorToasts()).toEqual([]);
});

it("tags the newly pinned run as Baseline as soon as the pin is saved", async () => {
  newClient();
  const runs = [
    { run_id: "run-a", label: "#1" },
    { run_id: "run-b", label: "#2" },
    { run_id: "run-c", label: "#3" },
    { run_id: "run-e", label: "#5" },
  ];
  client.setQueryData(["experiment", EXPERIMENT], ok({ dataset_id: DATASET }));
  client.setQueryData(CATALOG_KEY, catalog("run-b", runs));
  let pin = "run-b";
  const catalogReply = deferred();
  const reads = [];
  const get = vi.spyOn(axios, "get").mockImplementation(async (url, config) => {
    if (url === CATALOG_URL) return catalogReply.promise;
    expect(url).toBe(SUMMARY_URL);
    const runId = config.params.run_id;
    reads.push([runId, pin]);
    if (pin === "run-e" && runId === "run-b") throw { ...SERVER_FAILURE };
    return { data: { baseline_run_id: pin, run_id: runId, evaluators: {} } };
  });
  vi.spyOn(axios, "put").mockImplementation(async (url, body) => {
    expect(url).toBe(PIN_URL);
    pin = body.run_id;
    return ok({ run_id: body.run_id, label: "#5" });
  });
  function PinControl() {
    useDatasetRuns(DATASET);
    const pinBaseline = usePinBaseline(DATASET);
    return (
      <button type="button" onClick={() => pinBaseline.mutate("run-e")}>
        Pin #5
      </button>
    );
  }
  render(
    <QueryClientProvider client={client}>
      <EvalBaselineChips
        experimentId={EXPERIMENT}
        baselineId="run-a"
        runs={runs}
        onMovement={vi.fn()}
      />
      <PinControl />
    </QueryClientProvider>,
  );

  expect(await screen.findByText(OLD_PIN_LINE)).toBeVisible();
  expect(screen.getByTestId("eval-baseline-tag-run-b")).toHaveTextContent(
    "Baseline",
  );
  await waitFor(() => expect(reads).toHaveLength(2));

  fireEvent.click(screen.getByRole("button", { name: "Pin #5" }));
  await waitFor(() =>
    expect(get).toHaveBeenCalledWith(CATALOG_URL, expect.anything()),
  );
  // The catalog has not answered yet; the tag has already moved.
  await waitFor(() => expect(screen.getByText(NEW_PIN_LINE)).toBeVisible());
  expect(screen.getByTestId("eval-baseline-tag-run-e")).toHaveTextContent(
    "Baseline",
  );
  expect(screen.queryByTestId("eval-baseline-tag-run-b")).toBeNull();
  expect(screen.queryByText(OLD_PIN_LINE)).not.toBeInTheDocument();
  expect(screen.getAllByText("Baseline")).toHaveLength(1);
  expect.soft(reads).toEqual([
    ["run-c", "run-b"],
    ["run-e", "run-b"],
  ]);

  // While the new pin's results load and after one of them fails, the tag
  // stays on #5.
  await act(async () => catalogReply.resolve(catalog("run-e", runs)));
  expect(await screen.findByText(NEW_PIN_FAILED)).toBeVisible();
  expect(screen.getByTestId("eval-baseline-tag-run-e")).toBeVisible();
  expect(screen.queryByTestId("eval-baseline-tag-run-b")).toBeNull();
  expect(screen.getAllByText("Baseline")).toHaveLength(1);
  expect(reads.slice(2).sort()).toEqual([
    ["run-b", "run-e"],
    ["run-c", "run-e"],
  ]);
  expect(errorToasts()).toEqual([]);
});

it("keeps the stale-pin reads at two requests, one error and no error toast", async () => {
  const page = renderStalePin({
    viewRuns: HARNESS_VIEW,
    baselineId: "run-a",
    fail: (runId) => runId === "run-b",
  });
  expect.soft(ciSummaryReads(page.get)).toEqual([]);
  await page.landNewPin();
  await screen.findByText(NEW_PIN_FAILED);
  await waitFor(() => expect(client.isFetching()).toBe(0));

  expect(ciSummaryReads(page.get).sort()).toEqual(["run-b", "run-c"]);
  expect(movementErrors).toEqual(["run-b"]);
  expect(errorToasts()).toEqual([]);
  expect(
    page.get.mock.calls.filter(([url]) => url === CATALOG_URL),
  ).toHaveLength(1);

  // Retry adds one read of that run and nothing else.
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(ciSummaryReads(page.get)).toHaveLength(3));
  await waitFor(() => expect(client.isFetching()).toBe(0));
  expect(ciSummaryReads(page.get).at(-1)).toBe("run-b");
  expect(movementErrors).toEqual(["run-b", "run-b"]);
  expect(errorToasts()).toEqual([]);
  expect(screen.getByText(NEW_PIN_FAILED)).toBeVisible();
});

it.each([
  ["a missing run", { statusCode: 404 }, "The run was not found."],
  [
    "no permission",
    { statusCode: 403, detail: "Forbidden" },
    "You don't have permission to see these results.",
  ],
  [
    "a dropped connection",
    { message: "Network Error", transportCode: "ERR_NETWORK" },
    "The connection to the server failed.",
  ],
  ["a server failure", { ...SERVER_FAILURE }, SERVER_CAUSE],
  [
    "a refusal in the server's words",
    {
      statusCode: 409,
      response: { status: 409, data: { detail: "These runs differ." } },
    },
    "These runs differ.",
  ],
])("words the cause of a failed read plainly for %s", (_, error, words) => {
  newClient();
  expect(pinReadCause(error)).toBe(words);
});
