import { describe, it, expect, vi, beforeEach } from "vitest";
import PropTypes from "prop-types";
import { renderHook, waitFor, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import isEqual from "lodash/isEqual";
import { MIN_FALLBACK_POLL_MS } from "src/hooks/useEnvironmentStatusSocket";

// Real endpoints (so the path must exist in the generated contract); only the
// transport is stubbed.
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: vi.fn(), post: vi.fn() } };
});

const { default: axios } = await import("src/utils/axios");
const { mapDebugAnalysis, useDebugAnalysis, withCallContext } = await import(
  "../debugAnalysis"
);

// Field shapes mirror the live `GET /simulate/test-executions/{id}/debug-analysis/`.
const way = (id, phrase, callIds) => ({
  id,
  title: `Title ${id}`,
  phrase,
  call_ids: callIds,
});
const RAW = {
  status: "completed",
  report: {
    grouping_status: "completed",
    recorded_at: new Date().toISOString(),
  },
  findings: [],
  summary: {
    measured_call_count: 49,
    broken_goal_count: 1,
    broken_call_count: 3,
    one_off_count: 1,
    excluded_call_ids: ["c7", "c8"],
    unanalyzed_call_ids: ["c9"],
  },
  goals: [
    {
      goal: "exact_greeting",
      label: "Opens the call with the exact mandatory greeting",
      criteria:
        'Applies when: the call opens.\nPass when: the agent says exactly "Hi there."\nFail when: it alters the wording.',
      broken_call_ids: ["c1", "c2", "c3"],
      tested_call_count: 49,
      ways: [
        way("g1", "prepends a recording notice to the greeting", ["c1", "c2"]),
        way("g2", "omits the word book", ["c3"]),
      ],
      unexplained_call_ids: [],
    },
  ],
  one_offs: [way("f9", "omitted price information", ["c4"])],
};

describe("mapDebugAnalysis", () => {
  it("defaults to not requested with nothing to show", () => {
    expect(mapDebugAnalysis(undefined)).toMatchObject({
      status: "not_requested",
      isWorking: false,
      summary: null,
      goals: [],
      oneOffs: [],
    });
  });

  it("carries the computed goals, ways and moments through unchanged", () => {
    const analysis = mapDebugAnalysis(RAW);

    expect(analysis.summary).toEqual({
      measuredCalls: 49,
      brokenGoals: 1,
      brokenCalls: 3,
    });
    expect(analysis.goals[0]).toMatchObject({
      goal: "exact_greeting",
      label: "Opens the call with the exact mandatory greeting",
      brokenCallIds: ["c1", "c2", "c3"],
      testedCalls: 49,
      expected: 'the agent says exactly "Hi there."',
    });
    expect(analysis.goals[0].ways.map((w) => w.callIds.length)).toEqual([2, 1]);
    expect(analysis.oneOffs[0]).toMatchObject({ id: "f9", callIds: ["c4"] });
    // An older response without the group reads as none.
    expect(analysis.evalDisagreements).toEqual([]);
  });

  it("keeps issues on goals the evals passed apart from one-offs", () => {
    const analysis = mapDebugAnalysis({
      ...RAW,
      eval_disagreements: [way("d1", "asks for the PIN twice", ["c5"])],
    });

    expect(analysis.evalDisagreements).toEqual([
      expect.objectContaining({ id: "d1", callIds: ["c5"] }),
    ]);
    expect(analysis.oneOffs.map((w) => w.id)).toEqual(["f9"]);
  });

  it("carries why the diagnosis failed", () => {
    expect(
      mapDebugAnalysis({ status: "failed", error_message: "Omega timed out" }),
    ).toMatchObject({ status: "failed", errorMessage: "Omega timed out" });
    expect(mapDebugAnalysis(RAW).errorMessage).toBeNull();
  });

  it("promises regrouping only while grouping is still live", () => {
    const pending = {
      ...RAW,
      report: {
        grouping_status: "pending",
        recorded_at: new Date().toISOString(),
      },
    };
    const stale = {
      ...RAW,
      report: {
        grouping_status: "pending",
        recorded_at: "2020-01-01T00:00:00Z",
      },
    };
    expect(mapDebugAnalysis(pending).groupingPending).toBe(true);
    expect(mapDebugAnalysis(stale).groupingPending).toBe(false);
  });

  it("marks pending and running as working", () => {
    expect(mapDebugAnalysis({ status: "pending" }).isWorking).toBe(true);
    expect(mapDebugAnalysis({ status: "running" }).isWorking).toBe(true);
    expect(mapDebugAnalysis({ status: "completed" }).isWorking).toBe(false);
  });

  it("maps read-only cost and heuristic scoring_warning fields", () => {
    const analysis = mapDebugAnalysis({
      ...RAW,
      cost: {
        status: "estimated",
        credits: 12,
        credits_max: 36,
        calls_count: 20,
        already_run: false,
      },
      scoring_warning: {
        kind: "tool_evaluation_disabled",
        affected_call_ids: ["c1", "c2"],
        affected_call_count: 2,
        affected_goals: ["issue_refund"],
        message: "2 calls passed their checks, but may not have done the work.",
        estimated_regrade_credits: 10,
        regrade_call_count: 20,
      },
    });
    expect(analysis.cost).toEqual({
      status: "estimated",
      credits: 12,
      creditsMax: 36,
      callsCount: 20,
      alreadyRun: false,
    });
    expect(analysis.scoringWarning).toEqual({
      kind: "tool_evaluation_disabled",
      affectedCallIds: ["c1", "c2"],
      affectedCallCount: 2,
      affectedGoals: ["issue_refund"],
      message: "2 calls passed their checks, but may not have done the work.",
      estimatedRegradeCredits: 10,
      regradeCallCount: 20,
    });
  });
});

describe("withCallContext", () => {
  it("replaces call ids in one-off prose with the call's scenario", () => {
    const id = "3f1b2c4d-1111-4222-8333-444455556666";
    const analysis = mapDebugAnalysis({
      ...RAW,
      one_offs: [
        {
          ...way("f9", "omitted price", [id]),
          title: `In call ${id} it never gave the fare.`,
        },
      ],
    });
    const view = withCallContext(analysis, [{ id, scenario: "Fare question" }]);
    expect(view.oneOffs[0].title).toBe(
      'In call "Fare question" it never gave the fare.',
    );
  });

  it("shortens an id it cannot resolve instead of leaking the full uuid", () => {
    const id = "3f1b2c4d-1111-4222-8333-444455556666";
    const analysis = mapDebugAnalysis({
      ...RAW,
      one_offs: [
        { ...way("f9", "omitted price", [id]), title: `Call ${id} ended.` },
      ],
    });
    expect(withCallContext(analysis, []).oneOffs[0].title).toBe(
      "Call 3f1b2c4d… ended.",
    );
  });
});

describe("useDebugAnalysis", () => {
  const wrapper = ({ children }) => (
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      {children}
    </QueryClientProvider>
  );
  wrapper.propTypes = { children: PropTypes.node };

  beforeEach(() => {
    axios.get.mockReset();
    axios.post.mockReset();
  });

  it("reads the execution's diagnosis", async () => {
    axios.get.mockResolvedValue({
      data: { status: "not_requested", findings: [] },
    });

    const { result } = renderHook(() => useDebugAnalysis("ex1"), { wrapper });

    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/test-executions/ex1/debug-analysis/",
      { signal: expect.any(AbortSignal) },
    );
    expect(result.current.analysis.status).toBe("not_requested");
  });

  it("requests with an explicit empty body, which the route's contract requires", async () => {
    axios.get.mockResolvedValue({
      data: { status: "not_requested", findings: [] },
    });
    axios.post.mockResolvedValue({ data: { status: "pending", findings: [] } });

    const { result } = renderHook(() => useDebugAnalysis("ex1"), { wrapper });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    await act(async () => result.current.request());

    expect(axios.post).toHaveBeenCalledWith(
      "/simulate/test-executions/ex1/debug-analysis/",
      {},
    );
    await waitFor(() => expect(result.current.analysis.status).toBe("pending"));
  });

  it.each([
    ["investigation_nothing_failed", 1],
    ["investigation_too_few_calls", 1],
    ["execution_not_completed", 0],
  ])(
    "reads the run's counts again after a %s refusal",
    async (code, invalidations) => {
      const client = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      const invalidate = vi.spyOn(client, "invalidateQueries");
      const own = ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      );
      own.propTypes = { children: PropTypes.node };
      axios.get.mockResolvedValue({ data: { status: "not_requested" } });
      // The axios interceptor's rejection: the body's code, and the status.
      axios.post.mockRejectedValue({ code, statusCode: 409 });

      const { result } = renderHook(() => useDebugAnalysis("ex1"), {
        wrapper: own,
      });
      await waitFor(() => expect(result.current.isLoading).toBe(false));
      await act(async () => result.current.request());
      await waitFor(() => expect(result.current.requestError).not.toBeNull());

      const refreshed = invalidate.mock.calls.filter(([filters]) =>
        isEqual(filters?.queryKey, ["simulation-run-results-v3", "ex1"]),
      );
      expect(refreshed).toHaveLength(invalidations);
    },
  );

  it("keeps the new status when a read sent before the request lands after it", async () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const stable = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    stable.propTypes = { children: PropTypes.node };
    const later = (ms, data) =>
      new Promise((resolve) => setTimeout(() => resolve({ data }), ms));
    axios.get.mockResolvedValueOnce({ data: { status: "not_requested" } });

    const { result, rerender } = renderHook(({ id }) => useDebugAnalysis(id), {
      wrapper: stable,
      initialProps: { id: "ex1" },
    });
    await waitFor(() => expect(result.current.isLoading).toBe(false));

    // The drawer closes and reopens: the read starts again, slowly, and the
    // request goes out before it lands.
    rerender({ id: null });
    axios.get.mockImplementation(() => later(300, { status: "not_requested" }));
    axios.post.mockImplementation(() => later(50, { status: "running" }));
    rerender({ id: "ex1" });
    await act(async () => result.current.request());
    await waitFor(() => expect(result.current.analysis.status).toBe("running"));

    // Past the late read's arrival, the page still reads running, so polling
    // carries on instead of a loader that never ends.
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 400));
    });
    expect(result.current.analysis.status).toBe("running");
  });

  it("does not poll while poll is false even when diagnosis is running", async () => {
    vi.useFakeTimers();
    try {
      axios.get.mockResolvedValue({
        data: { status: "running", findings: [] },
      });

      const { result } = renderHook(
        () => useDebugAnalysis("ex1", { poll: false }),
        { wrapper },
      );

      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(result.current.analysis.status).toBe("running");
      expect(axios.get).toHaveBeenCalledTimes(1);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(10000);
      });
      expect(axios.get).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it("falls back to polling while poll is true, the socket is down and diagnosis is running", async () => {
    vi.useFakeTimers();
    try {
      axios.get.mockResolvedValue({
        data: { status: "running", findings: [] },
      });

      const { result } = renderHook(
        () => useDebugAnalysis("ex1", { poll: true }),
        { wrapper },
      );

      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(result.current.analysis.status).toBe("running");
      expect(axios.get).toHaveBeenCalledTimes(1);

      // With no live socket the poll starts at the fallback floor.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(MIN_FALLBACK_POLL_MS - 1);
      });
      expect(axios.get).toHaveBeenCalledTimes(1);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(1);
      });
      expect(axios.get).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });
});
