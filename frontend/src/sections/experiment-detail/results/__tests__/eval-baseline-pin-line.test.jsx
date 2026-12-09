// The line above the per-evaluator chips matches the dataset's pin: with no
// pinned baseline it says so and offers the pin for the view's baseline in
// one click; with a pin and nothing moved it names that baseline.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as notistack from "notistack";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import { datasetRunsKey, datasetRunsParams } from "src/api/develop/runs";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import EvalBaselineChips from "../EvalBaselineChips";

const OLD_HINT = "Pin a baseline run to see how evals moved";
const NO_PIN_LINE =
  "No dataset baseline is pinned, so eval movement isn't shown.";
const RUNS = [
  { run_id: "run-2", label: "#2" },
  { run_id: "run-1", label: "#1" },
];
let client;

function renderChips(pin) {
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 60000 } },
  });
  client.setQueryData(["experiment", "exp-1"], {
    data: { status: true, result: { dataset_id: "ds-1" } },
  });
  client.setQueryData([...datasetRunsKey("ds-1"), datasetRunsParams()], {
    data: { status: true, result: { pinned_run_id: pin, results: RUNS } },
  });
  render(
    <QueryClientProvider client={client}>
      <EvalBaselineChips
        experimentId="exp-1"
        runs={RUNS}
        baselineId="run-2"
        metrics={[{ key: "m-reply", name: "Reply check" }]}
        pills={[]}
        onMovement={vi.fn()}
      />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.spyOn(notistack, "enqueueSnackbar").mockImplementation(() => "k");
});
afterEach(() => {
  cleanup();
  client?.clear();
  vi.restoreAllMocks();
  setLaunchOverrideForTest(null);
});

describe("eval movement line follows the dataset pin", () => {
  it("with no pin, says none is pinned and pins the view's baseline in one click", async () => {
    const get = vi.spyOn(axios, "get");
    const put = vi
      .spyOn(axios, "put")
      .mockResolvedValue({ data: { result: { label: "#2" } } });
    renderChips(null);

    expect(await screen.findByText(NO_PIN_LINE)).toBeInTheDocument();
    expect(screen.queryByText(OLD_HINT)).not.toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "Pin #2 as dataset baseline" }),
    );
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith(
        endpoints.develop.datasetRuns.baseline("ds-1"),
        { run_id: "run-2" },
      ),
    );
    expect(get).not.toHaveBeenCalled();
  });

  it("with a pin and no evaluator moved, names the baseline", async () => {
    vi.spyOn(axios, "get").mockResolvedValue({
      data: {
        experiment_id: "exp-1",
        run_id: "run-1",
        baseline_run_id: "run-2",
        evaluators: {
          "m-reply": {
            regressed: 0,
            improved: 0,
            unchanged: 3,
            not_comparable: 0,
          },
        },
      },
    });
    renderChips("run-2");

    expect(
      await screen.findByText("No eval moved against baseline #2"),
    ).toBeInTheDocument();
    expect(screen.queryByText(NO_PIN_LINE)).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /as dataset baseline/ }),
    ).not.toBeInTheDocument();
  });
});
