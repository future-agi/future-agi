// Row 24: the headline reads the pair from the selection's comparison plan,
// not a pair known to use different dataset versions, trial plans or evaluators.
// If the groups are unknown, a mixed-runs refusal (409) is not toasted or
// retried; any other failure is. The selection bar names the comparable runs.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { cleanup, render, screen, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import { handleError } from "src/utils/queryErrorHandler";
import { MIXED_RUNS_WORDS } from "src/utils/mixedRunsRefusal";
import { selectionGroupsLine } from "src/sections/experiment-detail/matrix/comparableRuns";
import LeaderboardAnswer from "../LeaderboardAnswer";
import SelectionBar from "../SelectionBar";

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

const REFUSAL = {
  statusCode: 409,
  status: false,
  result:
    "Runs require the same immutable version, trial plan and evaluator bindings; mixed comparison is not supported.",
};

// #5, #4 and #3 score Latency too; #1 and #2 don't (two comparison groups).
const RATES = { r1: 0.95, r2: 0.8, r3: 0.9, r4: 0.5, r5: 0.7 };
const makeRuns = (named = true) =>
  [5, 4, 3, 2, 1].map((n) => ({
    run_id: `r${n}`,
    label: `#${n}`,
    experiment_id: `e${n}`,
    created_at: `2026-11-2${n}T10:00:00Z`,
    status: "Completed",
    listed: true,
    ...(named ? { comparison_group: n >= 3 ? "with-latency" : "plain" } : {}),
    dataset_version: { id: "snapshot", number: 1 },
    trials: 1,
    progress: { done: 10, total: 10 },
    success_rate: { passed: Math.round(RATES[`r${n}`] * 10), total: 10 },
  }));
const numbersOf = (runs) => ({
  noun: "task",
  byRun: Object.fromEntries(
    runs.map((r) => [
      r.run_id,
      { rate: { rate: RATES[r.run_id], n: 10, passed: 0 } },
    ]),
  ),
});

let client;
let get;
const resultsCalls = () =>
  get.mock.calls.filter(([url]) => String(url).includes("/results/"));

function showAnswer(runs, baselineRun = null) {
  return render(
    <QueryClientProvider client={client}>
      <LeaderboardAnswer
        runs={runs}
        allRuns={runs}
        numbers={numbersOf(runs)}
        baselineRun={baselineRun}
        datasetId="dataset"
        datasetKind="default"
        selectedIds={new Set(runs.map((r) => r.run_id))}
      />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.mocked(enqueueSnackbar).mockClear();
  // The app's client: every failed read goes to the global toast handler,
  // and a failed read is tried once more.
  client = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    defaultOptions: { queries: { retry: 1, retryDelay: 0 } },
  });
  get = vi
    .spyOn(axios, "get")
    .mockImplementation(() => Promise.reject({ ...REFUSAL }));
});
afterEach(() => {
  cleanup();
  client.clear();
  vi.restoreAllMocks();
});

describe("Experiments tab: ticked runs that can't be lined up", () => {
  it("reads only the planned pair without a global error toast when the ticked runs are in two comparison groups", async () => {
    get.mockResolvedValue({
      data: {
        status: true,
        result: {
          rows: [],
          total: 0,
          pagination: { page: 0, has_more: false },
          scope: { complete: true },
        },
      },
    });
    showAnswer(makeRuns(true));
    await waitFor(() => expect(resultsCalls()).toHaveLength(1));
    await waitFor(() =>
      expect(client.isFetching({ queryKey: ["develop"] })).toBe(0),
    );
    expect(enqueueSnackbar).not.toHaveBeenCalledWith(
      MIXED_RUNS_WORDS,
      expect.anything(),
    );
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    // The plan uses #3 and #5, not the lowest and highest scorers (#4 and #1).
    expect(resultsCalls()).toEqual([
      [
        expect.stringContaining("/results/"),
        expect.objectContaining({
          params: expect.objectContaining({ runs: "r3,r5", baseline: "r3" }),
        }),
      ],
    ]);
  });

  it("skips the paired read when the selected baseline has no comparable peer", async () => {
    const [r5, r4, , , r1] = makeRuns(true);
    showAnswer([r5, r4, r1], r1);
    expect(screen.getByTestId("leaderboard-apart")).toHaveTextContent(
      "#5 can't be compared with #1",
    );
    // Let any read the selection starts settle (and its retry).
    await new Promise((r) => setTimeout(r, 50));
    await waitFor(() =>
      expect(client.isFetching({ queryKey: ["develop"] })).toBe(0),
    );
    expect(enqueueSnackbar).not.toHaveBeenCalledWith(
      MIXED_RUNS_WORDS,
      expect.anything(),
    );
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    expect(resultsCalls()).toHaveLength(0);
  });

  it("takes the read's mixed-runs refusal quietly and does not retry it when the groups are unknown", async () => {
    showAnswer(makeRuns(false));
    await waitFor(() => expect(resultsCalls().length).toBeGreaterThan(0));
    await new Promise((r) => setTimeout(r, 50));
    await waitFor(() =>
      expect(client.isFetching({ queryKey: ["develop"] })).toBe(0),
    );
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    expect(resultsCalls()).toHaveLength(1);
  });

  it("still toasts and retries any other failure of that read", async () => {
    get.mockImplementation(() =>
      Promise.reject({ statusCode: 500, status: false, result: "Boom" }),
    );
    showAnswer(makeRuns(false));
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalledTimes(1));
    expect(resultsCalls()).toHaveLength(2);
    expect(vi.mocked(enqueueSnackbar).mock.calls[0][1]).toMatchObject({
      variant: "error",
    });
  });
});

describe("Selection bar: which ticked runs can be compared together", () => {
  const bar = (selected, allRuns = selected) =>
    render(
      <QueryClientProvider client={client}>
        <SelectionBar
          selected={selected}
          allRuns={allRuns}
          datasetId="dataset"
          navigate={vi.fn()}
          onPin={vi.fn()}
          onRerun={vi.fn()}
          onDelete={vi.fn()}
          onCancel={vi.fn()}
        />
      </QueryClientProvider>,
    );

  it("names the runs that line up and the ones set up differently", () => {
    bar(makeRuns(true));
    expect(screen.getByTestId("selection-groups").textContent).toBe(
      "#5, #4 and #3 can be compared together; #2 and #1 use a different dataset version, trial plan or evaluators.",
    );
    expect(
      screen.getByRole("button", { name: "Compare 3 of 5 runs C" }),
    ).not.toBeDisabled();
  });

  it("names the shared setup when the ticked runs line up and says nothing when their groups are unknown", () => {
    bar(makeRuns(true).slice(0, 3));
    // r5M row 24a: runs that line up are named as one comparison group.
    expect(screen.getByTestId("selection-groups")).toHaveTextContent(
      "Same dataset version, trial plan and evaluators",
    );
    cleanup();
    bar(makeRuns(false));
    expect(screen.queryByTestId("selection-groups")).toBe(null);
  });
});

describe("selectionGroupsLine", () => {
  const run = (label, group) => ({
    run_id: label,
    label,
    comparison_group: group,
  });

  it("says two runs set up differently can't be compared together", () => {
    expect(selectionGroupsLine([run("#2", "a"), run("#1", "b")])).toBe(
      "#2 and #1 can't be compared together: each uses a different dataset version, trial plan or evaluators.",
    );
  });

  it("names one run set up differently from the rest", () => {
    expect(
      selectionGroupsLine([run("#3", "a"), run("#2", "b"), run("#1", "a")]),
    ).toBe(
      "#3 and #1 can be compared together; #2 uses a different dataset version, trial plan or evaluators.",
    );
  });

  it("lists each set of runs that line up when there are three or more", () => {
    expect(
      selectionGroupsLine([
        run("#5", "a"),
        run("#4", "b"),
        run("#3", "a"),
        run("#2", "b"),
        run("#1", "c"),
      ]),
    ).toBe(
      "Can be compared together: #5 and #3; #4 and #2. #1 uses a dataset version, trial plan or evaluators of its own.",
    );
  });

  it("is null for one group, one run or a run whose group is unknown", () => {
    expect(selectionGroupsLine([run("#2", "a"), run("#1", "a")])).toBe(null);
    expect(selectionGroupsLine([run("#1", "a")])).toBe(null);
    expect(
      selectionGroupsLine([run("#2", "a"), { run_id: "#1", label: "#1" }]),
    ).toBe(null);
  });
});
