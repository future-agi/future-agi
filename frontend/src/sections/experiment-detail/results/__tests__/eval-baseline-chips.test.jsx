// Per-evaluator movement against the baseline, under the results toolbar's
// Show line: one compact row per compared run, `<eval name> ▼n ▲n` for each
// evaluator that moved, read from the experiment's ci-summary. A click asks
// for the rows where that one evaluator got worse (or better) for that run.
import React from "react";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import * as notistack from "notistack";
import axios, { endpoints } from "src/utils/axios";
import {
  evalMovementKey,
  useEvalMovementRefusal,
} from "src/api/develop/eval-movement";
import { datasetRunsKey, datasetRunsParams } from "src/api/develop/runs";
import { handleError } from "src/utils/queryErrorHandler";
import EvalBaselineChips from "../EvalBaselineChips";

let get;
let enqueue;
let client;
const REFUSAL = "No baseline run is pinned for this dataset.";

const RUNS = [
  { run_id: "run-a", label: "Base" },
  { run_id: "run-b", label: "Next" },
  { run_id: "run-c", label: "Third" },
];
const METRICS = [
  { key: "m-accuracy", name: "Accuracy" },
  { key: "m-tone", name: "Tone" },
  { key: "m-steady", name: "Steady" },
];

const counts = (regressed, improved, unchanged = 4) => ({
  regressed,
  improved,
  unchanged,
  not_comparable: 0,
  mean: 0.5,
  baseline_mean: 0.5,
});

const summaryOf = (runId, evaluators, baseline = "run-a") => ({
  data: {
    experiment_id: "exp-1",
    run_id: runId,
    baseline_run_id: baseline,
    evaluators,
    regressed_total: 0,
    passed: true,
  },
});

function renderChips(props = {}, { observeRefusal = false } = {}) {
  const onMovement = vi.fn();
  client = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    defaultOptions: {
      queries: {
        staleTime: 5000,
        gcTime: 60000,
        retry: 1,
        refetchOnMount: true,
        refetchOnWindowFocus: true,
        refetchOnReconnect: true,
      },
    },
  });
  const chips = (
    <EvalBaselineChips
      experimentId="exp-1"
      runs={RUNS.slice(0, 2)}
      baselineId="run-a"
      metrics={METRICS}
      pills={[]}
      onMovement={onMovement}
      {...props}
    />
  );
  const { datasetId } = props;
  function ObserveRefusal() {
    const [eligible, setEligible] = React.useState("");
    const onEligibleRunsChange = React.useCallback((_, __, runIds) => {
      setEligible(runIds);
    }, []);
    const refusal = useEvalMovementRefusal("exp-1", datasetId, eligible);
    return (
      <>
        {React.cloneElement(chips, { onEligibleRunsChange })}
        <output aria-label="Drawer refusal">{String(refusal)}</output>
      </>
    );
  }
  render(
    <QueryClientProvider client={client}>
      {observeRefusal ? <ObserveRefusal /> : chips}
    </QueryClientProvider>,
  );
  return onMovement;
}

beforeEach(() => {
  get = vi.spyOn(axios, "get");
  enqueue = vi
    .spyOn(notistack, "enqueueSnackbar")
    .mockImplementation(() => "test-key");
});
afterEach(() => {
  cleanup();
  client?.clear();
  vi.restoreAllMocks();
});

describe("per-evaluator vs-baseline chips", () => {
  it("shows each evaluator that moved with its worse and better counts", async () => {
    get.mockResolvedValue(
      summaryOf("run-b", {
        "m-accuracy": counts(2, 1),
        "m-tone": counts(0, 3),
        "m-steady": counts(0, 0),
      }),
    );
    renderChips();
    const row = await screen.findByTestId("eval-chips-run-b");
    expect(row).toHaveTextContent("Next");
    const accuracy = screen.getByTestId("eval-chip-m-accuracy-run-b");
    expect(accuracy).toHaveTextContent("Accuracy");
    expect(
      screen.getByTestId("eval-chip-worse-m-accuracy-run-b"),
    ).toHaveTextContent("2");
    expect(
      screen.getByTestId("eval-chip-better-m-accuracy-run-b"),
    ).toHaveTextContent("1");
    expect(
      screen.getByTestId("eval-chip-better-m-tone-run-b"),
    ).toHaveTextContent("3");
    expect(screen.queryByTestId("eval-chip-worse-m-tone-run-b")).toBeNull();
  });

  it("asks the ci-summary of each compared run, never the baseline", async () => {
    get.mockImplementation((url, config) =>
      Promise.resolve(
        summaryOf(config.params.run_id, { "m-accuracy": counts(1, 0) }),
      ),
    );
    renderChips({ runs: RUNS });
    await screen.findByTestId("eval-chips-run-c");
    const asked = get.mock.calls.map(([, config]) => config.params.run_id);
    expect(asked.sort()).toEqual(["run-b", "run-c"]);
    expect(get.mock.calls[0][0]).toContain("exp-1");
    expect(get.mock.calls[0][0]).toContain("ci-summary");
  });

  it("leaves out an evaluator with no movement", async () => {
    get.mockResolvedValue(
      summaryOf("run-b", {
        "m-accuracy": counts(1, 0),
        "m-steady": counts(0, 0),
      }),
    );
    renderChips();
    await screen.findByTestId("eval-chip-m-accuracy-run-b");
    expect(screen.queryByTestId("eval-chip-m-steady-run-b")).toBeNull();
    expect(screen.queryByText("Steady")).toBeNull();
  });

  it("says so when no evaluator moved", async () => {
    get.mockResolvedValue(
      summaryOf("run-b", {
        "m-accuracy": counts(0, 0),
        "m-tone": counts(0, 0),
      }),
    );
    renderChips();
    expect(
      await screen.findByText("No eval moved against baseline Base"),
    ).toBeInTheDocument();
  });

  it.each([
    ["the baseline is none", { baselineId: "none" }],
    ["no baseline is set", { baselineId: undefined }],
    ["the baseline is the only run", { runs: [RUNS[0]] }],
    ["the view is not an experiment", { experimentId: undefined }],
  ])("shows no chips and reads nothing when %s", async (_, props) => {
    const { container } = (renderChips(props), { container: document.body });
    await Promise.resolve();
    expect(get).not.toHaveBeenCalled();
    expect(container.querySelector('[data-testid^="eval-chips"]')).toBeNull();
    expect(screen.queryByText(/No eval moved/)).toBeNull();
  });

  it("applies the one-evaluator filter for that run on a click", async () => {
    get.mockResolvedValue(summaryOf("run-b", { "m-accuracy": counts(2, 1) }));
    const onMovement = renderChips();
    fireEvent.click(
      await screen.findByTestId("eval-chip-worse-m-accuracy-run-b"),
    );
    expect(onMovement).toHaveBeenLastCalledWith(
      "m-accuracy",
      "run-b",
      "regressed",
    );
    fireEvent.click(screen.getByTestId("eval-chip-better-m-accuracy-run-b"));
    expect(onMovement).toHaveBeenLastCalledWith(
      "m-accuracy",
      "run-b",
      "improved",
    );
  });

  it("marks the chip whose filter is on", async () => {
    get.mockResolvedValue(summaryOf("run-b", { "m-accuracy": counts(2, 1) }));
    renderChips({
      pills: [
        {
          type: "movement",
          metric: "m-accuracy",
          run: "run-b",
          dir: "regressed",
        },
      ],
    });
    const worse = await screen.findByTestId("eval-chip-worse-m-accuracy-run-b");
    expect(worse).toHaveAttribute("aria-pressed", "true");
    expect(
      screen.getByTestId("eval-chip-better-m-accuracy-run-b"),
    ).toHaveAttribute("aria-pressed", "false");
  });

  it.each([
    { statusCode: 409, result: ` ${REFUSAL} ` },
    { statusCode: 409, result: "Conflict", detail: REFUSAL },
    { statusCode: 409, result: "Conflict", message: REFUSAL },
    { response: { status: 409, data: { detail: REFUSAL } }, result: REFUSAL },
  ])("settles the exact no-pin refusal quietly: %j", async (error) => {
    get.mockRejectedValue(error);
    renderChips();
    // No new endpoint/key and no repeat attempt. Cache retains the rejection
    // itself for the host, not a transformed success or a special data value.
    const key = evalMovementKey("exp-1", "run-b");
    expect(key).toEqual(["develop", "eval-movement", "exp-1", "run-b"]);
    await waitFor(() => expect(client.getQueryState(key)?.error).toBe(error));
    const query = client.getQueryCache().find({ queryKey: key, exact: true });
    expect(query.options).toMatchObject({ retry: false, staleTime: 15000 });
    expect(get.mock.calls).toEqual([
      [
        endpoints.develop.experiment.ciSummary("exp-1"),
        { params: { run_id: "run-b" } },
      ],
    ]);
    expect(enqueue).not.toHaveBeenCalled();
    expect(screen.queryByText(REFUSAL)).not.toBeInTheDocument();
    expect(
      screen.queryByText(/Could not read how the evals moved/),
    ).not.toBeInTheDocument();
  });

  it("keeps a drawer refusal until the catalog confirms a newer pin", async () => {
    const datasetId = "ds-1";
    const catalogKey = [...datasetRunsKey(datasetId), datasetRunsParams()];
    const setPin = (pin) =>
      act(() => {
        client.setQueryData(catalogKey, {
          data: { status: true, result: { pinned_run_id: pin, results: RUNS } },
        });
      });
    const hint = "No dataset baseline is pinned, so eval movement isn't shown.";
    const error = { statusCode: 409, result: REFUSAL };
    let rejectOlderRead;
    const olderRead = new Promise((_, reject) => {
      rejectOlderRead = reject;
    });
    get
      .mockRejectedValueOnce(error)
      .mockReturnValueOnce(olderRead)
      .mockResolvedValueOnce(summaryOf("run-c", {}, "run-b"));
    renderChips({ datasetId, runs: RUNS }, { observeRefusal: true });

    const drawerRefusal = screen.getByLabelText("Drawer refusal");
    await waitFor(() => expect(drawerRefusal).toHaveTextContent("true"));
    expect(await screen.findByText(hint)).toBeInTheDocument();

    setPin(null);
    expect(drawerRefusal).toHaveTextContent("true");
    expect(get).toHaveBeenCalledTimes(2);

    setPin("run-b");
    await screen.findByText(/not this view's baseline/);
    expect(drawerRefusal).toHaveTextContent("false");
    expect(get.mock.calls.map(([, config]) => config.params.run_id)).toEqual([
      "run-b",
      "run-c",
      "run-c",
    ]);
    expect(client.getQueryState(evalMovementKey("exp-1", "run-b")).error).toBe(
      error,
    );

    await act(async () => rejectOlderRead(error));
    setPin(null);
    expect(drawerRefusal).toHaveTextContent("false");
    expect(client.getQueryState(evalMovementKey("exp-1", "run-c")).status).toBe(
      "success",
    );
    expect(enqueue).not.toHaveBeenCalled();
  });

  it.each([
    [400, REFUSAL],
    ["409", REFUSAL],
    [409, `${REFUSAL} Try again.`],
    [409, "Run not found in this experiment."],
  ])(
    "keeps ordinary reporting for status %s and result %s",
    async (statusCode, result) => {
      const error = { statusCode, result };
      get.mockRejectedValue(error);
      renderChips();
      expect(await screen.findByText(result)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Retry" })).toBeEnabled();
      expect(enqueue).not.toHaveBeenCalled();
      expect(get).toHaveBeenCalledTimes(1);
      expect(
        client.getQueryState(evalMovementKey("exp-1", "run-b")).error,
      ).toBe(error);
    },
  );

  it("shows the plain reason when the read is refused", async () => {
    get.mockRejectedValue({
      response: {
        status: 409,
        data: { detail: "These runs cannot be compared." },
      },
    });
    renderChips();
    expect(
      await screen.findByText("These runs cannot be compared."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).toBeNull();
    expect(screen.queryByTestId(/^eval-chip-worse/)).toBeNull();
  });

  it("shows a plain reason for a run that is not found", async () => {
    get.mockRejectedValue({
      response: {
        status: 404,
        data: { detail: "Run not found in this experiment." },
      },
    });
    renderChips();
    await waitFor(() =>
      expect(
        screen.getByText("Run not found in this experiment."),
      ).toBeInTheDocument(),
    );
  });

  it("does not claim the view's baseline when the read used another", async () => {
    get.mockResolvedValue(
      summaryOf("run-b", { "m-accuracy": counts(2, 1) }, "run-z"),
    );
    renderChips();
    expect(await screen.findByText(/pinned baseline/i)).toBeInTheDocument();
    expect(screen.queryByTestId("eval-chip-worse-m-accuracy-run-b")).toBeNull();
  });

  it("names an evaluator by its key when its name is unknown", async () => {
    get.mockResolvedValue(summaryOf("run-b", { "m-other": counts(1, 0) }));
    renderChips();
    expect(
      await screen.findByTestId("eval-chip-m-other-run-b"),
    ).toHaveTextContent("m-other");
  });
});
