import React from "react";
import {
  focusManager,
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
} from "src/utils/test-utils";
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
const SUMMARY_URL = `/model-hub/experiments/v2/${EXPERIMENT}/ci-summary/`;
const CATALOG_URL = `/model-hub/datasets/${DATASET}/runs/`;
const PIN_URL = `/model-hub/datasets/${DATASET}/baseline/`;
const CATALOG_KEY = [...datasetRunsKey(DATASET), datasetRunsParams()];
const PINNED_LINE = "Next is the pinned dataset baseline";
const MISMATCH_LINE =
  "Evals are read against the pinned baseline, not this view's baseline";
const UNMOVED_LINE = "No eval moved against baseline Base";
const REFUSAL = "Run must differ from the baseline run.";
const ok = (result) => ({ data: { status: true, result } });

function catalog(pin) {
  return ok({
    pinned_run_id: pin,
    results: RUNS,
    count: RUNS.length,
    offset: 0,
    has_more: false,
  });
}

function readSummary(requests, runId, pin) {
  requests.push([runId, pin]);
  if (runId === pin) {
    throw {
      statusCode: 400,
      result: REFUSAL,
      response: { data: { detail: REFUSAL } },
    };
  }
  return { data: { baseline_run_id: pin, run_id: runId, evaluators: {} } };
}

function PinControl() {
  useDatasetRuns(DATASET);
  const pin = usePinBaseline(DATASET);
  return (
    <button type="button" onClick={() => pin.mutate("run-b")}>
      Pin Next
    </button>
  );
}

let client;
afterEach(() => {
  cleanup();
  client.clear();
  focusManager.setFocused(undefined);
  enqueueSnackbar.mockClear();
  vi.restoreAllMocks();
});

function renderChips(sibling) {
  render(
    <QueryClientProvider client={client}>
      <EvalBaselineChips
        experimentId={EXPERIMENT}
        baselineId="run-a"
        runs={RUNS}
        onMovement={vi.fn()}
      />
      {sibling}
    </QueryClientProvider>,
  );
}

it.each([
  ["when the view first opens", "run-b"],
  ["after the pin changes", "run-a"],
])("does not compare the pinned run with itself %s", async (_, initialPin) => {
  client = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    defaultOptions: { queries: { retry: false } },
  });
  client.setQueryData(["experiment", EXPERIMENT], ok({ dataset_id: DATASET }));
  let pin;
  function setPin(runId) {
    pin = runId;
    client.setQueryData(CATALOG_KEY, catalog(pin));
  }
  setPin(initialPin);
  const requests = [];
  vi.spyOn(axios, "get").mockImplementation(async (url, { params }) => {
    expect(url).toBe(SUMMARY_URL);
    return readSummary(requests, params.run_id, pin);
  });
  renderChips();
  if (initialPin === "run-a") {
    expect(await screen.findAllByText(UNMOVED_LINE)).toHaveLength(2);
    expect(requests).toEqual([
      ["run-b", "run-a"],
      ["run-c", "run-a"],
    ]);
    act(() => setPin("run-b"));
  }

  await waitFor(() =>
    expect(screen.getByTestId("eval-chips-run-c")).toHaveTextContent(
      MISMATCH_LINE,
    ),
  );
  expect
    .soft(requests.filter(([, pinned]) => pinned === "run-b"))
    .toEqual([["run-c", "run-b"]]);
  expect.soft(enqueueSnackbar.mock.calls).toEqual([]);
  expect.soft(screen.queryByText(REFUSAL)).not.toBeInTheDocument();
  expect
    .soft(screen.queryByText(/the other runs are compared to it/))
    .not.toBeInTheDocument();
  const line = screen.getByText(PINNED_LINE);
  expect(line).toBeVisible();
  expect(line.closest('[role="alert"], [aria-live]')).toBeNull();
});

it.each([
  ["right after the pin succeeds", true],
  ["after the catalog refresh starts", false],
])(
  "does not reread the newly pinned run on focus %s",
  async (_, quickFocus) => {
    client = new QueryClient({
      queryCache: new QueryCache({ onError: handleError }),
      defaultOptions: { queries: { retry: false, staleTime: Infinity } },
    });
    client.setQueryData(
      ["experiment", EXPERIMENT],
      ok({ dataset_id: DATASET }),
    );
    let pin = "run-a";
    client.setQueryData(CATALOG_KEY, catalog(pin));
    let releaseCatalog;
    const catalogReply = new Promise((resolve) => {
      releaseCatalog = () => resolve(catalog(pin));
    });
    const requests = [];
    const get = vi
      .spyOn(axios, "get")
      .mockImplementation(async (url, config) => {
        if (url === CATALOG_URL) return catalogReply;
        expect(url).toBe(SUMMARY_URL);
        return readSummary(requests, config.params.run_id, pin);
      });
    const put = vi.spyOn(axios, "put").mockImplementation(async (url, body) => {
      expect(url).toBe(PIN_URL);
      pin = body.run_id;
      if (quickFocus) {
        // Queue focus before the catalog's observer update reaches React.
        setTimeout(() => focusManager.setFocused(true), 0);
      }
      return ok(RUNS[1]);
    });
    renderChips(<PinControl />);
    expect(await screen.findAllByText(UNMOVED_LINE)).toHaveLength(2);

    act(() => {
      focusManager.setFocused(false);
      client.setQueriesData(
        { queryKey: ["develop", "eval-movement", EXPERIMENT] },
        (data) => data,
        { updatedAt: Date.now() - 16_000 },
      );
    });
    fireEvent.click(screen.getByRole("button", { name: "Pin Next" }));
    await waitFor(() =>
      expect(get).toHaveBeenCalledWith(CATALOG_URL, expect.anything()),
    );
    expect(put).toHaveBeenCalledWith(PIN_URL, { run_id: "run-b" });
    if (quickFocus) {
      await waitFor(() => expect(focusManager.isFocused()).toBe(true));
    } else {
      await act(async () => focusManager.setFocused(true));
    }

    expect.soft(requests).toEqual([
      ["run-b", "run-a"],
      ["run-c", "run-a"],
    ]);
    expect
      .soft(screen.getByTestId("eval-chips-run-c"))
      .toHaveTextContent(UNMOVED_LINE);
    expect.soft(screen.queryByText(REFUSAL)).not.toBeInTheDocument();
    await act(async () => releaseCatalog());
    await waitFor(() => {
      expect(screen.queryByTestId("eval-chips-run-b")).not.toBeInTheDocument();
      expect(screen.getByTestId("eval-chips-run-c")).toHaveTextContent(
        MISMATCH_LINE,
      );
    });
    expect.soft(requests).toEqual([
      ["run-b", "run-a"],
      ["run-c", "run-a"],
      ["run-c", "run-b"],
    ]);
    expect(enqueueSnackbar.mock.calls).toEqual([
      ["Next is the dataset baseline", { variant: "success" }],
    ]);
  },
);
