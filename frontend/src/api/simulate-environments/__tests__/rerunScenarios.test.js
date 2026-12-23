import React from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
  useQuery,
} from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: vi.fn(), post: vi.fn() } };
});
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

const axiosMod = await import("src/utils/axios");
const axios = axiosMod.default;
const { endpoints } = axiosMod;
const { enqueueSnackbar } = await import("notistack");
const { handleError } = await import("src/utils/queryErrorHandler");
const {
  listMatchingCalls,
  trialCallIds,
  uniqueScenarioKeys,
  useRerunCallsInRun,
  useRerunEvalsInRun,
  useResumeRun,
} = await import("../rerunScenarios");
const { runSummaryKey } = await import("../runCalls");

describe("uniqueScenarioKeys", () => {
  it("reduces calls to their scenarios, once each, skipping calls without one", () => {
    expect(
      uniqueScenarioKeys([
        { sourceScenarioKey: "refund" },
        { sourceScenarioKey: "refund" },
        { sourceScenarioKey: "escalate" },
        { sourceScenarioKey: null },
      ]),
    ).toEqual(["refund", "escalate"]);
  });
});

describe("trialCallIds", () => {
  it("re-makes every trial of a scenario row, and a row without trials as itself", () => {
    expect(
      trialCallIds([
        { id: "c1", trialIds: ["c1", "c2", "c3"] },
        { id: "c4", trialIds: [] },
        { id: "c5" },
      ]),
    ).toEqual(["c1", "c2", "c3", "c4", "c5"]);
  });
});

describe("listMatchingCalls", () => {
  beforeEach(() => axios.get.mockReset());

  it("walks every page of the filtered calls, flat, and skips the unticked ones", async () => {
    axios.get
      .mockResolvedValueOnce({
        data: {
          total_pages: 2,
          results: [
            { id: "c1", source_scenario_key: "refund" },
            { id: "c2", source_scenario_key: "refund" },
            { id: "c3", source_scenario_key: "escalate" },
          ],
        },
      })
      .mockResolvedValueOnce({
        data: {
          total_pages: 2,
          results: [
            { id: "c4", source_scenario_key: "timeout" },
            { id: "c5", source_scenario_key: null },
          ],
        },
      });

    const calls = await listMatchingCalls("ex1", { status: ["failed"] }, [
      "c3",
    ]);

    expect(calls).toEqual([
      { id: "c1", sourceScenarioKey: "refund", trialIds: [] },
      { id: "c2", sourceScenarioKey: "refund", trialIds: [] },
      { id: "c4", sourceScenarioKey: "timeout", trialIds: [] },
    ]);
    expect(axios.get).toHaveBeenCalledTimes(2);
    expect(axios.get).toHaveBeenNthCalledWith(
      1,
      endpoints.runResultsV3.calls("ex1"),
      {
        params: {
          page: 1,
          page_size: 50,
          search: "",
          filters: JSON.stringify({ status: ["failed"] }),
          rows: "scenarios",
        },
      },
    );
    expect(axios.get.mock.calls[1][1].params.page).toBe(2);
  });

  it("reads one row per scenario, as the table lists them, under the result filter", async () => {
    axios.get.mockResolvedValueOnce({
      data: {
        rows: "scenarios",
        total_pages: 1,
        results: [
          { id: "c1", source_scenario_key: "refund" },
          { id: "c2", source_scenario_key: "refund" },
          { id: "c3", source_scenario_key: "escalate" },
        ],
        scenarios: [
          {
            scenario_key: "refund",
            result: "flaky",
            trials: [
              { trial_index: 1, outcome: "passed", call_execution_id: "c1" },
              { trial_index: 2, outcome: "failed", call_execution_id: "c2" },
            ],
          },
          {
            scenario_key: "escalate",
            result: "flaky",
            trials: [
              { trial_index: 1, outcome: "failed", call_execution_id: "c3" },
            ],
          },
        ],
      },
    });

    const calls = await listMatchingCalls(
      "ex1",
      { scenario_result: ["flaky"] },
      ["c3"],
    );

    expect(calls).toEqual([
      { id: "c1", sourceScenarioKey: "refund", trialIds: ["c1", "c2"] },
    ]);
    expect(axios.get.mock.calls[0][1].params.filters).toBe(
      JSON.stringify({ result: ["flaky"] }),
    );
  });
});

describe("useRerunCallsInRun", () => {
  beforeEach(() => vi.mocked(enqueueSnackbar).mockReset());

  // The app's own client: refusals without a `result` get no global toast.
  const renderRerun = () => {
    const client = new QueryClient({
      mutationCache: new MutationCache({ onError: handleError }),
      defaultOptions: { mutations: { retry: false } },
    });
    const wrapper = ({ children }) =>
      React.createElement(QueryClientProvider, { client }, children);
    return {
      ...renderHook(() => useRerunCallsInRun("ex1"), { wrapper }),
      client,
    };
  };

  it("drops the previous diagnosis only for the re-run execution", async () => {
    const { client, result } = renderRerun();
    const previous = { status: "completed" };
    client.setQueryData(["debug-analysis", "ex1"], previous);
    client.setQueryData(["debug-analysis", "ex2"], previous);
    client.setQueryData(["optimizer-analysis", "ex1"], previous);
    axios.post.mockResolvedValueOnce({ data: {} });
    await act(async () => {
      await result.current.mutateAsync(["c1"]);
    });
    expect(client.getQueryData(["debug-analysis", "ex1"])).toBeUndefined();
    expect(client.getQueryData(["debug-analysis", "ex2"])).toEqual(previous);
    expect(client.getQueryData(["optimizer-analysis", "ex1"])).toBeUndefined();
  });

  it("tells the user once why the run refused the re-run", async () => {
    axios.post.mockRejectedValueOnce({
      error: "rerun_in_progress",
      message:
        "this run is still running or grading; re-run its calls once it finishes",
      retryable: false,
      statusCode: 409,
    });
    const { result } = renderRerun();

    await act(async () => {
      await result.current.mutateAsync(["c1"]).catch(() => {});
    });

    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "this run is still running or grading; re-run its calls once it finishes",
      { variant: "error" },
    );
  });
});

describe("useRerunEvalsInRun", () => {
  beforeEach(() => {
    vi.mocked(enqueueSnackbar).mockReset();
    axios.post.mockReset();
  });

  const renderRegrade = () => {
    const client = new QueryClient({
      mutationCache: new MutationCache({ onError: handleError }),
      defaultOptions: { mutations: { retry: false } },
    });
    const wrapper = ({ children }) =>
      React.createElement(QueryClientProvider, { client }, children);
    return {
      ...renderHook(() => useRerunEvalsInRun("ex1"), { wrapper }),
      client,
    };
  };

  it("asks for an eval-only re-run of exactly these calls", async () => {
    axios.post.mockResolvedValueOnce({
      data: {
        message:
          "Bulk call execution rerun prepared and initiated successfully (eval_only)",
        test_execution_id: "ex1",
        rerun_type: "eval_only",
        total_processed: 2,
        successful_reruns: ["c1", "c2"],
        failed_reruns: [],
        success_count: 2,
        failure_count: 0,
        dispatch_error: null,
      },
    });
    const { result, client } = renderRegrade();
    const analysis = { status: "completed" };
    client.setQueryData(["debug-analysis", "ex1"], analysis);

    await act(async () => {
      await result.current.mutateAsync(["c1", "c2"]);
    });

    expect(client.getQueryData(["debug-analysis", "ex1"])).toEqual(analysis);
    expect(axios.post).toHaveBeenCalledWith(
      endpoints.testExecutions.rerunExecution("ex1"),
      { rerun_type: "eval_only", call_execution_ids: ["c1", "c2"] },
    );
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("says why some calls were not graded again", async () => {
    axios.post.mockResolvedValueOnce({
      data: {
        message:
          "Bulk call execution rerun prepared and initiated successfully (eval_only)",
        test_execution_id: "ex1",
        rerun_type: "eval_only",
        total_processed: 2,
        successful_reruns: ["c1"],
        failed_reruns: [
          {
            call_execution_id: "c2",
            error: "The call result could not be verified.",
          },
        ],
        success_count: 1,
        failure_count: 1,
        dispatch_error: null,
      },
    });
    const { result } = renderRegrade();

    await act(async () => {
      await result.current.mutateAsync(["c1", "c2"]);
    });

    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "1 not re-run: The call result could not be verified.",
      { variant: "error" },
    );
  });

  it("tells the user once why the run refused the eval re-run", async () => {
    axios.post.mockRejectedValueOnce({
      error: "rerun_in_progress",
      message: "this run is still grading",
      statusCode: 409,
    });
    const { result } = renderRegrade();

    await act(async () => {
      await result.current.mutateAsync(["c1"]).catch(() => {});
    });

    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith("this run is still grading", {
      variant: "error",
    });
  });
});

describe("useResumeRun", () => {
  beforeEach(() => axios.post.mockReset());

  it("stays pending until the run's read has refetched", async () => {
    axios.post.mockResolvedValueOnce({ data: { success_count: 1 } });
    let landRefetch;
    const readRun = vi
      .fn()
      .mockResolvedValueOnce({ execution: { status: "failed" } })
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            landRefetch = () => resolve({ execution: { status: "running" } });
          }),
      );
    const client = new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
    const wrapper = ({ children }) =>
      React.createElement(QueryClientProvider, { client }, children);
    const { result } = renderHook(
      () => ({
        read: useQuery({ queryKey: runSummaryKey("ex1"), queryFn: readRun }),
        resume: useResumeRun("ex1"),
      }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.read.isSuccess).toBe(true));

    act(() => result.current.resume.mutate());
    await waitFor(() => expect(readRun).toHaveBeenCalledTimes(2));
    // The POST has answered; give its settle a turn to land.
    await act(() => new Promise((resolve) => setTimeout(resolve, 20)));

    // The run still reads as interrupted, so Resume must not be clickable yet.
    expect(axios.post).toHaveBeenCalledWith(
      endpoints.testExecutions.rerunExecution("ex1"),
      { rerun_type: "call_and_eval", unfinished_only: true },
    );
    expect(result.current.resume.isPending).toBe(true);

    await act(async () => landRefetch());
    await waitFor(() => expect(result.current.resume.isPending).toBe(false));
    expect(result.current.read.data.execution.status).toBe("running");
  });
});
