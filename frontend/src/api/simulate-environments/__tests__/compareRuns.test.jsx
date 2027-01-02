import { describe, it, expect, vi, beforeEach } from "vitest";
import PropTypes from "prop-types";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as epoch from "src/hooks/useEpochSocket";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
}));

const { default: axios } = await import("src/utils/axios");
const {
  compareRunsKey,
  compareRunsParams,
  mapCompareResponse,
  mapCompareRun,
  useCompareRuns,
} = await import("../compareRuns");
const { compareRunsKeyPrefix } = await import("../runEvals");
const { mapCallRow } = await import("../runCalls");
const { compareRunsResponse, COMPARE_EVAL_COLUMNS, RUN } = await import(
  "../_fixtures/compareRuns"
);

let client;
const wrapper = ({ children }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);
wrapper.propTypes = { children: PropTypes.node };

const PATH = "/simulate/api/harness-environments/env-1/compare-runs/";
const RUN_IDS = [RUN.a, RUN.b, RUN.c];

beforeEach(() => {
  client = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0 } },
  });
  axios.get.mockReset();
});

describe("compareRunsParams", () => {
  it("sends the runs in order, the filters as JSON and the default grouping", () => {
    expect(compareRunsParams(RUN_IDS)).toEqual({
      runs: RUN_IDS.join(","),
      page: 1,
      page_size: 25,
      search: "",
      filters: "{}",
      group_by: "goal",
      ordering: "movement",
    });
  });

  it("sends the scenario chips' filter as the server reads it", () => {
    const params = compareRunsParams(RUN_IDS, {
      filters: { status: ["failed"], scenario_result: ["flaky"] },
    });
    expect(JSON.parse(params.filters)).toEqual({
      status: ["failed"],
      scenario_result: ["flaky"],
    });
  });

  it("leaves group_by out for no grouping, like the calls table", () => {
    const params = compareRunsParams(RUN_IDS, {
      groupBy: "",
      page: 3,
      pageSize: 50,
      search: "refund",
      filters: { status: ["failed"] },
    });
    expect(params).not.toHaveProperty("group_by");
    expect(params).toMatchObject({
      page: 3,
      page_size: 50,
      search: "refund",
      filters: '{"status":["failed"]}',
    });
  });
});

describe("compareRunsKey", () => {
  it("sits under the prefix the run page invalidates", () => {
    expect(compareRunsKey("env-1", RUN_IDS).slice(0, 1)).toEqual(
      compareRunsKeyPrefix,
    );
  });

  it("changes with every request param", () => {
    const base = compareRunsKey("env-1", RUN_IDS);
    expect(compareRunsKey("env-1", RUN_IDS, { page: 2 })).not.toEqual(base);
    expect(compareRunsKey("env-1", [RUN.b, RUN.a])).not.toEqual(
      compareRunsKey("env-1", [RUN.a, RUN.b]),
    );
    expect(compareRunsKey("env-1", RUN_IDS, { groupBy: "status" })).not.toEqual(
      base,
    );
  });
});

describe("mapCompareRun", () => {
  it("sets checkLabel from fix_run.label, defaults blank to check, and is null without fix_run", () => {
    const [base] = compareRunsResponse().runs;
    expect(mapCompareRun(base).checkLabel).toBeNull();

    const labelled = {
      ...base,
      execution: {
        ...base.execution,
        ordinal: null,
        fix_run: { id: "fix-1", label: "c2-target" },
      },
    };
    expect(mapCompareRun(labelled)).toMatchObject({
      ordinal: null,
      checkLabel: "c2-target",
    });

    const blank = {
      ...base,
      execution: {
        ...base.execution,
        ordinal: null,
        fix_run: { id: "fix-1", label: "" },
      },
    };
    expect(mapCompareRun(blank).checkLabel).toBe("check");
  });
});

describe("mapCompareResponse", () => {
  const data = mapCompareResponse(compareRunsResponse());

  it("reads each run's whole-run pass rate from its execution summary", () => {
    expect(
      data.runs.map((r) => [r.id, r.ordinal, r.passRate, r.isBaseline]),
    ).toEqual([
      [RUN.a, 1, 33, true],
      [RUN.b, 2, 100, false],
      [RUN.c, 3, 100, false],
    ]);
    expect(data.runs[0]).toMatchObject({
      agentLabel: "v2",
      environmentLabel: "v3",
    });
  });

  it("reads each run's whole-run scenario pass rate and counts, null without them", () => {
    const response = compareRunsResponse();
    response.runs[0].scenario_pass_rate = 66.67;
    response.runs[0].scenario_result_counts = {
      passed: 2,
      flaky: 1,
      failed: 0,
      not_scored: 1,
      scored: 3,
    };
    const [first, second] = mapCompareResponse(response).runs;
    expect(first.scenarioPassRate).toBe(67);
    expect(first.scenarioCounts).toMatchObject({ passed: 2, scored: 3 });
    expect([second.scenarioPassRate, second.scenarioCounts]).toEqual([
      null,
      null,
    ]);
  });

  it("maps every call with the run detail's mapCallRow", () => {
    const raw = compareRunsResponse().rows[1].calls[RUN.a][0];
    expect(data.rows[1].calls[RUN.a][0]).toEqual({
      ...mapCallRow(raw, COMPARE_EVAL_COLUMNS),
      diff: null,
    });
    // One row per scenario trial.
    expect(data.rows.map((row) => row.trialIndex)).toEqual([1, 2, 1]);
    expect(data.rows[1].calls[RUN.a].map((t) => t.trialIndex)).toEqual([2]);
  });

  it("passes the server's diff through with camelCase measures", () => {
    const { diff } = data.rows[1].calls[RUN.b][0];
    expect(diff.was).toBe("failed");
    expect(diff.subGoals).toEqual({ up: true, better: true, change: 1 });
    expect(diff.measures.tokens).toEqual({
      up: false,
      better: true,
      change: 800,
    });
    expect(diff.measures).toHaveProperty("stopLatency", null);
    expect(diff.measures).toHaveProperty("aiInterruptions", null);
    expect(diff.evals["eval-2"]).toEqual({
      up: true,
      better: true,
      change: 30,
    });
  });

  it("keeps an empty list for a run that did not run the scenario", () => {
    expect(data.rows[0].calls[RUN.c]).toEqual([]);
  });

  it("maps each group's per-run figures like the calls table's groups", () => {
    const refund = data.groups[0];
    expect(refund.rowIds).toEqual([
      "refund-double-charge:aaa:1",
      "refund-double-charge:aaa:2",
    ]);
    expect(refund.runs[RUN.a]).toMatchObject({
      count: 2,
      passed: 1,
      passRate: 50,
      agg: { latency: 420, tokens: 4000, evals: { "eval-2": { scored: 2 } } },
    });
    expect(refund.runs[RUN.c]).toBeUndefined();
  });

  it("builds the run detail's columns from the evaluation union", () => {
    expect(
      data.columns.filter((c) => c.group === "Evaluations").map((c) => c.key),
    ).toEqual(["eval-1", "eval-2"]);
    expect(data.changedCount).toBe(3);
    expect(data.count).toBe(3);
  });

  it("maps the runs that played a row's scenario edited, none when absent", () => {
    expect(data.rows.map((row) => row.editedRunIds)).toEqual([[], [], [RUN.b]]);
    const response = compareRunsResponse();
    delete response.rows[2].edited_run_ids;
    expect(mapCompareResponse(response).rows[2].editedRunIds).toEqual([]);
  });

  it("maps a scenario row's per-run results and nests its trials, leading with the first trial's calls", () => {
    const response = compareRunsResponse();
    const [first, second] = response.rows;
    response.rows = [
      {
        ...first,
        calls: undefined,
        results: {
          [RUN.a]: { result: "flaky", trials_passed: 1, trials_run: 2 },
          [RUN.b]: {
            result: "failed",
            trials_passed: 0,
            trials_run: 2,
            cause: "Said, not done",
          },
        },
        trials: [
          { trial_index: 1, calls: first.calls },
          { trial_index: 2, calls: second.calls },
        ],
      },
    ];
    const [row] = mapCompareResponse(response).rows;
    expect(row.results[RUN.a]).toEqual({
      result: "flaky",
      trialsPassed: 1,
      trialsRun: 2,
      cause: null,
    });
    expect(row.results[RUN.b].cause).toBe("Said, not done");
    expect(row.trials.map((trial) => trial.trialIndex)).toEqual([1, 2]);
    expect(row.calls).toEqual(row.trials[0].calls);
    expect(row.trials[1].calls[RUN.a].map((call) => call.id)).toEqual(
      (second.calls[RUN.a] ?? []).map((call) => call.id),
    );
    // A trial row has neither.
    expect(data.rows[0].results).toBeNull();
    expect(data.rows[0].trials).toBeNull();
  });

  it("maps the runs whose scenario version can't be checked, none when absent", () => {
    const response = compareRunsResponse();
    response.rows[2].unverified_run_ids = [RUN.c];
    expect(
      mapCompareResponse(response).rows.map((row) => row.unverifiedRunIds),
    ).toEqual([[], [], [RUN.c]]);
    delete response.rows[2].unverified_run_ids;
    expect(mapCompareResponse(response).rows[2].unverifiedRunIds).toEqual([]);
  });
});

describe("useCompareRuns", () => {
  it("asks for the runs on the compare-runs endpoint and maps the answer", async () => {
    axios.get.mockResolvedValue({ data: compareRunsResponse() });
    const { result } = renderHook(
      () => useCompareRuns("env-1", RUN_IDS, { search: "x" }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith(PATH, {
      params: expect.objectContaining({
        runs: RUN_IDS.join(","),
        search: "x",
      }),
      signal: expect.any(AbortSignal),
    });
    expect(result.current.data.rows).toHaveLength(3);
  });

  it("waits for an environment and two runs", () => {
    renderHook(() => useCompareRuns(undefined, RUN_IDS), { wrapper });
    renderHook(() => useCompareRuns("env-1", [RUN.a]), { wrapper });
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("does not retry a refused comparison", async () => {
    axios.get.mockRejectedValue({ statusCode: 400 });
    const { result } = renderHook(() => useCompareRuns("env-1", RUN_IDS), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(axios.get).toHaveBeenCalledTimes(1);
  });

  it("retries a server failure", async () => {
    axios.get
      .mockRejectedValueOnce({ statusCode: 502 })
      .mockResolvedValue({ data: compareRunsResponse() });
    const { result } = renderHook(() => useCompareRuns("env-1", RUN_IDS), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledTimes(2);
  });

  // Scoring that the server's sweep closes on a finished run sends no update, so
  // a connected live socket changes nothing here.
  it.each([
    ["down", false],
    ["connected", true],
  ])(
    "keeps polling while a run still has calls being scored, with the live socket %s",
    async (_, connected) => {
      const socket = vi
        .spyOn(epoch, "useEpochSocket")
        .mockReturnValue({ connected, workspaceConnected: connected });
      try {
        const scoring = (pending) => {
          const response = compareRunsResponse();
          response.runs[1].summary.scoring = {
            ...response.runs[1].summary.scoring,
            pending,
          };
          return response;
        };
        axios.get.mockResolvedValue({ data: scoring(1) });
        const { result, unmount } = renderHook(
          () => useCompareRuns("env-1", RUN_IDS),
          { wrapper },
        );
        await waitFor(() => expect(result.current.isSuccess).toBe(true));
        const [query] = client
          .getQueryCache()
          .findAll({ queryKey: compareRunsKeyPrefix });

        expect(query.options.refetchInterval(query)).toBe(5000);
        client.setQueryData(query.queryKey, scoring(0));
        expect(query.options.refetchInterval(query)).toBe(false);
        unmount();
      } finally {
        socket.mockRestore();
      }
    },
  );

  it("stops polling once a refetch fails, though the last data is pending", async () => {
    const response = compareRunsResponse();
    response.runs[1].summary.scoring = {
      ...response.runs[1].summary.scoring,
      pending: 1,
    };
    axios.get.mockResolvedValue({ data: response });
    const { result, unmount } = renderHook(
      () => useCompareRuns("env-1", RUN_IDS),
      { wrapper },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    const [query] = client
      .getQueryCache()
      .findAll({ queryKey: compareRunsKeyPrefix });
    expect(query.options.refetchInterval(query)).toBe(5000);

    axios.get.mockRejectedValue({ statusCode: 400 });
    await client.refetchQueries({ queryKey: compareRunsKeyPrefix });
    await waitFor(() => expect(query.state.status).toBe("error"));

    expect(query.state.data.runs[1].summary.scoring.pending).toBe(1);
    expect(query.options.refetchInterval(query)).toBe(false);
    unmount();
  });

  // Someone grades run B again while the comparison is open, or opens it before
  // the run is done: the server refuses until the run finishes.
  it.each([false, true])(
    "asks again while a run is unfinished (a comparison on screen: %s)",
    async (onScreen) => {
      if (onScreen)
        axios.get.mockResolvedValueOnce({ data: compareRunsResponse() });
      axios.get.mockRejectedValue({
        statusCode: 400,
        error: "comparison_run_unfinished",
        message: "Compare this run once it finishes",
        retryable: false,
        execution_id: RUN.b,
      });
      const { result, unmount } = renderHook(
        () => useCompareRuns("env-1", RUN_IDS),
        { wrapper },
      );
      if (onScreen) {
        await waitFor(() => expect(result.current.isSuccess).toBe(true));
        await client.refetchQueries({ queryKey: compareRunsKeyPrefix });
      }
      await waitFor(() => expect(result.current.isError).toBe(true));
      const [query] = client
        .getQueryCache()
        .findAll({ queryKey: compareRunsKeyPrefix });
      expect(query.options.refetchInterval(query)).toBe(5000);

      axios.get.mockResolvedValue({ data: compareRunsResponse() });
      await client.refetchQueries({ queryKey: compareRunsKeyPrefix });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(query.options.refetchInterval(query)).toBe(false);
      unmount();
    },
  );
});
