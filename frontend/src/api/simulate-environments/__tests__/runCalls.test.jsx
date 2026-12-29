import { describe, it, expect, beforeEach, vi } from "vitest";
import PropTypes from "prop-types";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

// Mock only the axios default instance; keep the real `endpoints` so the URL
// assertion is genuine.
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: vi.fn() } };
});

const axiosMod = await import("src/utils/axios");
const axios = axiosMod.default;
const { endpoints } = axiosMod;
const {
  mapCallRow,
  buildTraceColumns,
  useRunCalls,
  runCallsQueryOptions,
  runSummaryKey,
  scenarioEvaluation,
  toScenarioRows,
  scenarioSubGoals,
} = await import("../runCalls");

// A real-shaped executions payload: two evaluation columns (one Pass/Fail, one
// score), two completed calls and one failed call.
const columnOrder = () => [
  { id: "eval-1", name: "Refund correctness" },
  { id: "eval-2", name: "Tone" },
];

const payload = () => ({
  evaluation_columns: columnOrder(),
  groups: [
    {
      key: "server-only-group",
      label: "Server-computed group",
      result_ids: ["c2", "c1"],
      total: 2,
      measured: 2,
      outcomes: { passed: 1, failed: 1, error: 0, inconclusive: 0 },
      aggregates: {
        csat: 5.65,
        turns: 9.5,
        latency_ms: 465,
        avg_stop_time_after_interruption: 640.5,
        ai_interruptions: 1.5,
        tokens: 450,
        evaluations: { "eval-1": { scored: 8, score_sum: 6 } },
      },
    },
  ],
  results: [
    {
      id: "c1",
      outcome: "passed",
      csat: 8.2,
      turn_count: 5,
      latency_ms: 320,
      avg_stop_time_after_interruption: 1281,
      ai_interruption_count: 2,
      duration_seconds: 42.5,
      modality: "voice",
      provider: "vapi",
      goal: "Refund a double charge",
      scenario: "Routine refund",
      scenario_details: "Customer requests a refund for a duplicate charge.",
      ideal_outcome: "Refund is created after account verification",
      conversation_branch: "duplicate-charge-refund",
      persona: "Impatient caller",
      persona_details: {
        name: "Impatient caller",
        voice: "US female",
        age: "34",
        traits: ["impatient", "in a hurry"],
      },
      sub_goal_results: [
        { name: "identity_verified", passed: true },
        { name: "refund_created", passed: false },
      ],
      tokens: 450,
      evaluations: [
        {
          id: "eval-1",
          name: "Refund correctness",
          value: "Passed",
          score: 1,
          passed: true,
          reason: "matched policy",
        },
        { id: "eval-2", name: "Tone", value: 0.9, score: 0.9, passed: null },
      ],
    },
    {
      id: "c2",
      outcome: "failed",
      csat: 3.1,
      turn_count: 14,
      latency_ms: 610,
      duration_seconds: 88,
      goal: "Escalate to a human",
      persona: "Angry caller",
      evaluations: [
        {
          id: "eval-1",
          name: "Refund correctness",
          value: "Failed",
          score: 0,
          passed: false,
        },
        { id: "eval-2", name: "Tone", value: 0.4, score: 0.4, passed: null },
      ],
    },
    {
      id: "c3",
      outcome: "error",
      goal: "Handle a timeout",
      persona: "Caller",
      evaluations: [],
    },
  ],
  count: 3,
});

describe("mapCallRow", () => {
  const evalCols = columnOrder();

  // A re-run takes scenario keys, so the row carries its key on its own, not
  // only folded into the display name.
  it("keeps the call's scenario key, or null when it has none", () => {
    expect(
      mapCallRow({ id: "c1", source_scenario_key: "refund-double-charge" }, [])
        .sourceScenarioKey,
    ).toBe("refund-double-charge");
    expect(
      mapCallRow({ id: "c2", scenario: "Legacy call" }, []).sourceScenarioKey,
    ).toBeNull();
  });

  it("reads a scenario row's result and its trials in order, without a trial in its name", () => {
    const task = mapCallRow(
      {
        id: "c1",
        source_scenario_key: "refund",
        trial_index: 1,
        scenario_result: "flaky",
        trials_passed: 1,
        trials_run: 2,
        trials: [
          { trial_index: 1, call_id: "c1", outcome: "passed" },
          { trial_index: 2, call_id: "c2", outcome: "failed" },
        ],
        cause: null,
      },
      [],
    );
    expect(task.scenario).toBe("refund");
    expect(task).toMatchObject({
      scenarioResult: "flaky",
      trialsPassed: 1,
      trialsRun: 2,
      trials: [
        { trialIndex: 1, callId: "c1", outcome: "passed" },
        { trialIndex: 2, callId: "c2", outcome: "failed" },
      ],
    });
    // A plain call row keeps its trial in the name and has no result.
    const call = mapCallRow({ source_scenario_key: "refund", trial_index: 2 });
    expect(call.scenario).toBe("refund · Trial 2");
    expect(call.scenarioResult).toBeNull();
  });

  it.each([0, null, undefined])(
    "preserves missing and zero interruption metrics: %s",
    (value) => {
      const task = mapCallRow(
        {
          avg_stop_time_after_interruption: value,
          ai_interruption_count: value,
        },
        [],
      );
      expect(task.stopLatencyMs).toBe(value ?? null);
      expect(task.aiInterruptions).toBe(value ?? null);
    },
  );

  it("renders a live choices verdict by its label and inner score", () => {
    const row = {
      id: "c9",
      evaluations: [
        {
          id: "e-choice",
          name: "clarification",
          type: "choices",
          score: null,
          value: { score: 1.0, choice: "always" },
        },
      ],
    };
    const [cell] = mapCallRow(row, [
      { id: "e-choice", name: "clarification" },
    ]).evalResults;
    expect(cell.label).toBe("always");
    expect(cell.score).toBe(1);
  });

  it("keeps each eval's status, lowercased, so an unscored cell can say why", () => {
    const row = {
      id: "c9",
      evaluations: [
        {
          id: "e-failed",
          status: "Failed",
          score: null,
          value: null,
          reason: "Timed out",
        },
        {
          id: "e-skip",
          status: "skipped",
          score: null,
          value: null,
          reason: "No transcript data available",
        },
        {
          id: "e-timeout",
          status: "timed_out",
          score: null,
          value: null,
          reason: "Scoring timed out: no progress for 10 minutes.",
        },
        { id: "e-ok", score: 1, value: "Passed" },
      ],
    };
    const [failed, skipped, timedOut, ok] = mapCallRow(row, [
      { id: "e-failed" },
      { id: "e-skip" },
      { id: "e-timeout" },
      { id: "e-ok" },
    ]).evalResults;
    expect(failed.status).toBe("failed");
    expect(failed.reason).toBe("Timed out");
    expect(skipped.status).toBe("skipped");
    expect(timedOut.status).toBe("timed_out");
    expect(timedOut.reason).toBe(
      "Scoring timed out: no progress for 10 minutes.",
    );
    // An entry with no status reads as scored, in the API's own word.
    expect(ok.status).toBe("succeeded");
  });

  it("keeps the server's verdict on a choice and the score of a label-less object", () => {
    const row = {
      id: "c9",
      evaluations: [
        {
          id: "e-choice",
          type: "choices",
          score: null,
          passed: true,
          value: { score: 1.0, choice: "always" },
        },
        { id: "e-score", type: "score", score: null, value: { score: 0.4 } },
      ],
    };
    const [choice, scored] = mapCallRow(row, [
      { id: "e-choice" },
      { id: "e-score" },
    ]).evalResults;
    expect(choice.passed).toBe(true);
    expect(choice.label).toBe("always");
    expect(scored.score).toBe(0.4);
  });

  it("carries the call's scoring and CSAT status, with its CSAT reason", () => {
    const t = mapCallRow(
      {
        scoring_status: "timed_out",
        csat_status: "timed_out",
        csat_reason: "CSAT timed out: scoring did not start within 30 minutes.",
      },
      [],
    );
    expect(t.scoringStatus).toBe("timed_out");
    expect(t.csatStatus).toBe("timed_out");
    expect(t.csatReason).toBe(
      "CSAT timed out: scoring did not start within 30 minutes.",
    );
  });

  it("leaves the scoring fields null when the row has none", () => {
    const t = mapCallRow({ csat_reason: null }, []);
    expect(t.scoringStatus).toBeNull();
    expect(t.csatStatus).toBeNull();
    expect(t.csatReason).toBeNull();
  });

  it("maps a passing completed call: real metrics, CSAT on the 0–10 scale, ms duration", () => {
    const t = mapCallRow(payload().results[0], evalCols);
    expect(t.id).toBe("c1");
    expect(t.scenario).toBe("Routine refund");
    expect(t.persona).toBe("Impatient caller");
    expect(t.personaDetails).toEqual({
      name: "Impatient caller",
      voice: "US female",
      age: "34",
      traits: ["impatient", "in a hurry"],
    });
    expect(t.goal).toBe("Refund a double charge");
    expect(t.subGoalResults).toEqual([
      { name: "identity_verified", passed: true },
      { name: "refund_created", passed: false },
    ]);
    expect(t.scenario).toBe("Routine refund");
    expect(t.scenarioDetails).toBe(
      "Customer requests a refund for a duplicate charge.",
    );
    expect(t.idealOutcome).toBe("Refund is created after account verification");
    expect(t.conversationBranch).toBe("duplicate-charge-refund");
    expect(t.status).toBe("passed");
    expect(t.critical).toBe(false);
    expect(t.csat).toBe(8.2);
    expect(t.turns).toBe(5);
    expect(t.latencyMs).toBe(320);
    expect(t.stopLatencyMs).toBe(1281);
    expect(t.aiInterruptions).toBe(2);
    expect(t.durationMs).toBe(42500);
    expect(t.tokens).toBe(450);
    // Routing hints carried onto the task for the call drawer.
    expect(t.simulationCallType).toBe("voice");
    expect(t.provider).toBe("vapi");
    // Pass/Fail → 1 / passed; score 0.9 stays 0–1 and passes the 0.5 threshold.
    expect(t.evalResults).toHaveLength(2);
    const e1 = t.evalResults.find((e) => e.id === "eval-1");
    const e2 = t.evalResults.find((e) => e.id === "eval-2");
    expect(e1).toMatchObject({
      score: 1,
      passed: true,
      reason: "matched policy",
    });
    expect(e2).toMatchObject({ score: 0.9, passed: null });
  });

  it("marks a completed call failed when any eval failed", () => {
    const t = mapCallRow(payload().results[1], evalCols);
    expect(t.status).toBe("failed");
    expect(t.evalResults.find((e) => e.id === "eval-1").passed).toBe(false);
    expect(t.csat).toBe(3.1);
  });

  it("uses the sealed trial outcome while retaining completed transport status", () => {
    const task = mapCallRow(
      {
        id: "call-error",
        outcome: "error",
        harness_outcome_status: "error",
        execution_status: "completed",
        evaluations: [],
      },
      [],
    );

    expect(task.status).toBe("error");
    expect(task.harnessOutcomeStatus).toBe("error");
    expect(task.executionStatus).toBe("completed");
  });

  it("maps a call that never ran to error, with no eval cells", () => {
    const t = mapCallRow(payload().results[2], evalCols);
    expect(t.status).toBe("error");
    expect(t.evalResults).toHaveLength(0);
    expect(t.csat).toBeNull();
    expect(t.durationMs).toBeNull();
  });

  it("carries a removed eval's marker", () => {
    const row = {
      id: "c4",
      status: "completed",
      eval_metrics: {
        "cfg-gone": {
          name: "no_misselling",
          value: "Failed",
          type: "Pass/Fail",
          removed: true,
        },
      },
    };
    const t = mapCallRow(row, [{ id: "cfg-gone", type: "evaluation" }]);
    expect(t.evalResults).toHaveLength(1);
    expect(t.evalResults[0].removed).toBe(true);
    // A live eval's cell carries no such key (falsy, never merely absent).
    const live = mapCallRow(payload().results[0], evalCols);
    expect(live.evalResults.every((e) => e.removed === false)).toBe(true);
  });

  it("preserves origin/dev source_scenario_key preference and Trial N formatting when liveViewEnabled is false", () => {
    const legacyRow = mapCallRow(
      {
        id: "c-legacy",
        status: "completed",
        scenario: "Refund duplicate charge",
        source_scenario_key: "refund-double-charge",
        trial_index: 2,
        attempt_number: 2,
        eval_metrics: {},
      },
      evalCols,
    );

    expect(legacyRow.scenario).toBe("refund-double-charge · Trial 2");
    expect(legacyRow.sourceScenario).toBe("refund-double-charge");
    expect(legacyRow.sourceScenarioKey).toBe("refund-double-charge");
    expect(legacyRow.trialIndex).toBe(2);
    expect(legacyRow.attemptNumber).toBe(2);

    const explicitOff = mapCallRow(
      {
        id: "c-legacy-off",
        status: "completed",
        scenario: "Update workspace seat count",
        source_scenario_key: "case-002",
        trial_index: 1,
        attempt_number: 3,
        eval_metrics: {},
      },
      evalCols,
      { liveViewEnabled: false },
    );
    expect(explicitOff.scenario).toBe("case-002 · Trial 1");
    expect(explicitOff.sourceScenario).toBe("case-002");
  });

  it("prefers human scenario title over source_scenario_key and appends attempt > 1 when liveViewEnabled is true", () => {
    const mapped = mapCallRow(
      {
        id: "c-trial",
        status: "completed",
        scenario: "Refund duplicate charge",
        source_scenario_key: "refund-double-charge",
        trial_index: 2,
        attempt_number: 1,
        eval_metrics: {},
      },
      evalCols,
      { liveViewEnabled: true },
    );

    expect(mapped.scenario).toBe("Refund duplicate charge · Trial 2");
    expect(mapped.sourceScenario).toBe("Refund duplicate charge");
    expect(mapped.sourceScenarioKey).toBe("refund-double-charge");
    expect(mapped.trialIndex).toBe(2);
    expect(mapped.attemptNumber).toBe(1);

    const retried = mapCallRow(
      {
        id: "c-retried",
        status: "completed",
        scenario: "Update workspace seat count",
        source_scenario_key: "case-002",
        trial_index: 1,
        attempt_number: 2,
        eval_metrics: {},
      },
      evalCols,
      { liveViewEnabled: true },
    );
    expect(retried.scenario).toBe(
      "Update workspace seat count · Trial 1 · attempt 2",
    );
    expect(retried.sourceScenarioKey).toBe("case-002");
    expect(retried.attemptNumber).toBe(2);

    const keyFallback = mapCallRow(
      {
        id: "c-fallback",
        status: "completed",
        scenario: "",
        source_scenario_key: "case-003",
        trial_index: 1,
        eval_metrics: {},
      },
      evalCols,
      { liveViewEnabled: true },
    );
    expect(keyFallback.scenario).toBe("case-003 · Trial 1");
  });
});

describe("buildTraceColumns", () => {
  it("files a sub-goal check under Sub-goal Results, and an eval under Evaluations", () => {
    const cols = buildTraceColumns([
      { id: "sg-1", name: "pin_verified", kind: "sub_goal" },
      { id: "ev-1", name: "Tone", kind: "evaluation" },
      { id: "ev-2", name: "Legacy" },
    ]);
    const groupOf = (key) => cols.find((c) => c.key === key)?.group;
    expect(groupOf("sg-1")).toBe("Sub-goal Results");
    expect(groupOf("ev-1")).toBe("Evaluations");
    expect(groupOf("ev-2")).toBe("Evaluations");
  });

  it("emits the system columns plus one column per real eval", () => {
    const cols = buildTraceColumns(columnOrder());
    const keys = cols.map((c) => c.key);
    expect(keys).toEqual(
      expect.arrayContaining([
        "callDetails",
        "persona",
        "scenario",
        "idealOutcome",
        "conversationBranch",
        "csat",
        "turns",
        "latency",
        "stopLatency",
        "aiInterruptions",
        "tokens",
        "eval-1",
        "eval-2",
      ]),
    );
    const evalCols = cols.filter((c) => c.group === "Evaluations");
    expect(evalCols).toHaveLength(2);
    expect(evalCols[0]).toMatchObject({
      key: "eval-1",
      label: "Refund correctness",
      defaultOn: true,
    });
  });
});

const makeWrapper = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const Wrapper = ({ children }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
};

describe("useRunCalls", () => {
  beforeEach(() => {
    axios.get.mockReset();
    axios.get.mockResolvedValue({ data: payload() });
  });

  it("reads the real executions list and adapts it to tasks + columns", async () => {
    const { result } = renderHook(() => useRunCalls("ex1"), {
      wrapper: makeWrapper(),
    });

    await waitFor(() => expect(result.current.isLoading).toBe(false));

    expect(result.current.error).toBeNull();
    expect(result.current.tasks).toHaveLength(3);
    expect(result.current.count).toBe(3);
    expect(
      result.current.columns.filter((c) => c.group === "Evaluations"),
    ).toHaveLength(2);
    expect(result.current.groups).toHaveLength(1);
    expect(result.current.groups[0].label).toBe("Server-computed group");
    expect(result.current.groups[0].agg).toMatchObject({
      stopLatency: 640.5,
      aiInterruptions: 1.5,
      evals: { "eval-1": { scored: 8, scoreSum: 6 } },
    });
    expect(result.current.groups[0].rows.map((row) => row.id)).toEqual([
      "c2",
      "c1",
    ]);
    expect(axios.get).toHaveBeenCalledWith(
      endpoints.runResultsV3.calls("ex1"),
      expect.objectContaining({
        params: expect.objectContaining({ page_size: 100 }),
      }),
    );
  });

  it("returns a stable empty result while the first request is pending", () => {
    axios.get.mockImplementation(() => new Promise(() => {}));
    const { result, unmount } = renderHook(() => useRunCalls("ex1"), {
      wrapper: makeWrapper(),
    });

    expect(result.current).toMatchObject({
      tasks: [],
      columns: [],
      count: 0,
      groups: [],
      facets: {},
      statusCounts: {},
      summary: null,
      totalPages: 1,
      isLoading: true,
    });
    unmount();
  });

  it("with keepPrevious, keeps the last answer's facets while the next filter loads, still as loading", async () => {
    axios.get.mockResolvedValueOnce({
      data: {
        ...payload(),
        facets: { actor: [{ value: "friend", count: 2 }] },
      },
    });
    const { result, rerender } = renderHook(
      ({ filters }) => useRunCalls("ex-keep", { filters, keepPrevious: true }),
      { wrapper: makeWrapper(), initialProps: { filters: {} } },
    );
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    axios.get.mockImplementation(() => new Promise(() => {}));
    rerender({ filters: { status: ["failed"] } });
    expect(result.current.isLoading).toBe(true);
    expect(result.current.facets.actor).toEqual([
      { value: "friend", count: 2 },
    ]);
  });

  // Actor groups come back keyed by the actor; the Actor filter's facet names them.
  it("names actor groups as the Actor filter does", async () => {
    const [group] = payload().groups;
    axios.get.mockResolvedValue({
      data: {
        ...payload(),
        facets: { actor: [{ value: "act_1", label: "Rowan", count: 1 }] },
        groups: [
          { ...group, key: "act_1", label: "act_1" },
          { ...group, key: "none", label: "none" },
        ],
      },
    });
    const { result } = renderHook(
      () => useRunCalls("ex-actor", { groupBy: "actor", unit: "scenario" }),
      { wrapper: makeWrapper() },
    );

    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.groups.map((g) => g.label)).toEqual([
      "Rowan",
      "Simulated user only",
    ]);
  });

  it("carries the server's status counts for the status chips", async () => {
    axios.get.mockResolvedValue({
      data: { ...payload(), status_counts: { passed: 2, failed: 1 } },
    });
    const { result } = renderHook(() => useRunCalls("ex-counts"), {
      wrapper: makeWrapper(),
    });

    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.statusCounts).toEqual({ passed: 2, failed: 1 });
  });

  it("has no status counts when the response carries none", async () => {
    const { result } = renderHook(() => useRunCalls("ex-no-counts"), {
      wrapper: makeWrapper(),
    });

    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.statusCounts).toEqual({});
  });

  it("carries the run's agent type from the execution", async () => {
    axios.get.mockResolvedValue({
      data: {
        ...payload(),
        execution: { status: "completed", agent_type: "text" },
      },
    });
    const { result } = renderHook(() => useRunCalls("ex-chat"), {
      wrapper: makeWrapper(),
    });
    await waitFor(() => expect(result.current.agentType).toBe("text"));
  });

  it("says whether the run is still going, from the execution's status", async () => {
    axios.get.mockResolvedValue({
      data: { ...payload(), execution: { status: "running" } },
    });
    const { result } = renderHook(() => useRunCalls("ex-live"), {
      wrapper: makeWrapper(),
    });
    await waitFor(() => expect(result.current.runActive).toBe(true));

    axios.get.mockResolvedValue({
      data: { ...payload(), execution: { status: "completed" } },
    });
    const { result: done } = renderHook(() => useRunCalls("ex-done"), {
      wrapper: makeWrapper(),
    });
    await waitFor(() => expect(done.current.isLoading).toBe(false));
    expect(done.current.runActive).toBe(false);
  });

  it("polls active execution results and stops polling when the Run is terminal", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };
    axios.get.mockResolvedValue({
      data: { ...payload(), execution: { status: "cancelling" } },
    });

    const { unmount } = renderHook(() => useRunCalls("ex1"), {
      wrapper: Wrapper,
    });
    await waitFor(() =>
      expect(
        queryClient
          .getQueryCache()
          .findAll({ queryKey: ["simulation-run-results-v3", "ex1"] })[0]?.state
          .data?.execution?.status,
      ).toBe("cancelling"),
    );
    const query = queryClient
      .getQueryCache()
      .findAll({ queryKey: ["simulation-run-results-v3", "ex1"] })[0];

    expect(query.options.refetchInterval(query)).toBe(5000);
    queryClient.setQueryData(query.queryKey, {
      ...payload(),
      execution: { status: "completed" },
    });
    expect(query.options.refetchInterval(query)).toBe(false);
    unmount();
  });

  it("keeps polling a finished run while some calls are still being scored", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };
    const scoring = (pending) => ({
      ...payload(),
      execution: { status: "failed" },
      summary: {
        total: 2,
        scoring: {
          not_applicable: 0,
          pending,
          succeeded: 2 - pending,
          failed: 0,
          timed_out: 0,
        },
      },
    });
    axios.get.mockResolvedValue({ data: scoring(1) });

    const { unmount } = renderHook(() => useRunCalls("ex2"), {
      wrapper: Wrapper,
    });
    await waitFor(() =>
      expect(
        queryClient
          .getQueryCache()
          .findAll({ queryKey: ["simulation-run-results-v3", "ex2"] })[0]?.state
          .data?.summary?.scoring?.pending,
      ).toBe(1),
    );
    const query = queryClient
      .getQueryCache()
      .findAll({ queryKey: ["simulation-run-results-v3", "ex2"] })[0];

    expect(query.options.refetchInterval(query)).toBe(5000);
    queryClient.setQueryData(query.queryKey, scoring(0));
    expect(query.options.refetchInterval(query)).toBe(false);
    unmount();
  });

  it("refetches a stale cached unfiltered page when the header knows scoring is pending", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };

    const completedPage = {
      ...payload(),
      execution: { status: "completed" },
      summary: { total: 2, scoring: { pending: 0, succeeded: 2 } },
    };
    const scoringPage = {
      ...payload(),
      execution: { status: "completed" },
      summary: { total: 2, scoring: { pending: 1, succeeded: 1 } },
    };

    // Initial unfiltered load returns completed (cached for 60s staleTime).
    axios.get.mockResolvedValueOnce({ data: completedPage });
    const { rerender, unmount } = renderHook(
      ({ filters }) => useRunCalls("ex-clear-filter", { filters }),
      {
        wrapper: Wrapper,
        initialProps: { filters: {} },
      },
    );
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(1));

    // User applies a filter; while filtered, a newer header snapshot arrives saying scoring is pending.
    axios.get.mockResolvedValueOnce({ data: scoringPage });
    rerender({ filters: { goal: ["Refunds"] } });
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(2));

    queryClient.setQueryData(runSummaryKey("ex-clear-filter"), {
      execution: { status: "completed" },
      summary: { total: 2, scoring: { pending: 1, succeeded: 1 } },
      requestedAt: Date.now() + 5000,
    });

    // Clearing the filter within staleTime restores the older cached unfiltered page,
    // which must immediately invalidate and refetch instead of stalling.
    axios.get.mockResolvedValueOnce({ data: scoringPage });
    rerender({ filters: {} });
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(3));
    unmount();
  });

  it("invalidates active whole-run table queries when a filtered read sees pending scoring", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };

    const completedPage = {
      ...payload(),
      execution: { status: "completed" },
      summary: { total: 2, scoring: { pending: 0, succeeded: 2 } },
    };
    const scoringPage = {
      ...payload(),
      execution: { status: "completed" },
      summary: { total: 2, scoring: { pending: 1, succeeded: 1 } },
    };

    // Table mounts unfiltered and owns the header cache (with header query disabled).
    axios.get.mockResolvedValueOnce({ data: completedPage });
    const table = renderHook(() => useRunCalls("ex-drawer-inv"), {
      wrapper: Wrapper,
    });
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(1));

    // Debug drawer mounts a filtered read that observes scoring.pending > 0.
    // The unfiltered table query must be invalidated and refetched.
    axios.get
      .mockResolvedValueOnce({ data: scoringPage })
      .mockResolvedValueOnce({ data: scoringPage });
    const drawer = renderHook(
      () => useRunCalls("ex-drawer-inv", { filters: { goal: ["Refunds"] } }),
      { wrapper: Wrapper },
    );

    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(3));
    await waitFor(() =>
      expect(
        queryClient.getQueryData(runSummaryKey("ex-drawer-inv"))?.summary
          ?.scoring?.pending,
      ).toBe(1),
    );
    drawer.unmount();
    table.unmount();
  });
});

describe("runCallsQueryOptions", () => {
  beforeEach(() => {
    axios.get.mockReset();
    axios.get.mockResolvedValue({ data: payload() });
  });

  it("is the one key + request the table hook and page fetches share", async () => {
    const options = runCallsQueryOptions("ex1", {
      page: 2,
      limit: 50,
      search: "",
      filters: { goal: ["Refunds"] },
      groupBy: "goal",
    });

    expect(options.queryKey).toEqual([
      "simulation-run-results-v3",
      "ex1",
      2,
      50,
      "",
      { goal: ["Refunds"] },
      "goal",
    ]);
    await options.queryFn();
    expect(axios.get).toHaveBeenCalledWith(
      endpoints.runResultsV3.calls("ex1"),
      {
        params: {
          page: 2,
          page_size: 50,
          search: "",
          filters: JSON.stringify({ goal: ["Refunds"] }),
          group_by: "goal",
        },
      },
    );
  });

  it("asks for scenario rows and sends the scenario chips' filter as result", async () => {
    const options = runCallsQueryOptions("ex1", {
      filters: { goal: ["Refunds"], scenario_result: ["flaky"] },
      unit: "scenario",
    });
    expect(options.queryKey.at(-1)).toBe("scenario");
    await options.queryFn();
    const { params } = axios.get.mock.calls.at(-1)[1];
    expect(params.rows).toBe("scenarios");
    expect(params).not.toHaveProperty("unit");
    expect(JSON.parse(params.filters)).toEqual({
      goal: ["Refunds"],
      result: ["flaky"],
    });
  });

  it("drops an empty scenario chip filter", async () => {
    const options = runCallsQueryOptions("ex1", {
      filters: { scenario_result: [] },
    });
    await options.queryFn();
    expect(axios.get.mock.calls.at(-1)[1].params.filters).toBe("{}");
  });

  it("leaves group_by off the request when no grouping is chosen", async () => {
    const options = runCallsQueryOptions("ex1", { groupBy: "" });
    await options.queryFn();
    expect(axios.get.mock.calls.at(-1)[1].params).not.toHaveProperty(
      "group_by",
    );
  });

  it("lets a reader switch the table hook off", () => {
    renderHook(() => useRunCalls("ex1", { enabled: false }), {
      wrapper: makeWrapper(),
    });
    expect(axios.get).not.toHaveBeenCalled();
  });
});

describe("sub-goal verdicts", () => {
  it("preserves passed, failed and undecided sub-goals from the API", () => {
    const results = [
      { name: "identity_verified", passed: true },
      { name: "refund_created", passed: false },
      { name: "confirmation_sent", passed: null },
    ];
    expect(mapCallRow({ sub_goal_results: results }).subGoalResults).toEqual(
      results,
    );
    expect(mapCallRow({}).subGoalResults).toEqual([]);
  });
});

describe("mapCallRow outcome reason", () => {
  it("carries why a scenario was skipped or is inconclusive, and nothing otherwise", () => {
    expect(
      mapCallRow({ id: "a", outcome_reason: "actors are switched off" })
        .outcomeReason,
    ).toBe("actors are switched off");
    expect(mapCallRow({ id: "b" }).outcomeReason).toBeNull();
  });

  it("maps check_broken to the grading domain with the backend copy and no simulator copy", () => {
    const reason =
      "This scenario can't be graded: missing column. Fix the scenario's sub-goals.";
    const mapped = mapCallRow({
      id: "broken-1",
      failure_domain: "grading",
      failure_code: "check_broken",
      outcome_reason: reason,
    });
    expect(mapped.failureDomain).toBe("grading");
    expect(mapped.failureCode).toBe("check_broken");
    expect(mapped.outcomeReason).toBe(reason);
    expect(mapped.outcomeReason.toLowerCase()).not.toContain("simulator");
  });
});

describe("toScenarioRows", () => {
  const scenarioPayload = () => ({
    rows: "scenarios",
    count: 2,
    results: [
      { id: "c1", source_scenario_key: "refund", outcome: "passed" },
      { id: "c2", source_scenario_key: "refund", outcome: "failed" },
      { id: "c3", source_scenario_key: "escalate", outcome: "failed" },
    ],
    scenarios: [
      {
        scenario_key: "refund",
        result: "flaky",
        trials_passed: 1,
        trials_scored: 2,
        trials_total: 2,
        cause: "tool_error",
        trials: [
          { trial_index: 1, outcome: "passed", call_execution_id: "c1" },
          { trial_index: 2, outcome: "failed", call_execution_id: "c2" },
        ],
      },
      {
        scenario_key: "escalate",
        result: "failed",
        trials_passed: 0,
        trials_scored: 1,
        trials_total: 1,
        trials: [
          { trial_index: 1, outcome: "failed", call_execution_id: "c3" },
        ],
      },
    ],
    groups: [
      {
        key: "error",
        label: "Error",
        result_ids: ["c1", "c2", "c3"],
        scenario_keys: ["escalate", "refund"],
        result_counts: { passed: 0, flaky: 1, failed: 1, not_scored: 0 },
      },
    ],
    result_counts: { passed: 0, flaky: 1, failed: 1, not_scored: 0 },
  });

  it("makes one row per scenario from its first trial's call, with the scenario's fields", () => {
    const data = toScenarioRows(scenarioPayload());
    expect(data.results.map((row) => row.id)).toEqual(["c1", "c3"]);
    expect(data.results[0]).toMatchObject({
      source_scenario_key: "refund",
      scenario_result: "flaky",
      trials_passed: 1,
      trials_run: 2,
      cause: "tool_error",
      trials: [
        { trial_index: 1, call_id: "c1", outcome: "passed" },
        { trial_index: 2, call_id: "c2", outcome: "failed" },
      ],
    });
    expect(data.results[1].cause).toBeNull();
    const task = mapCallRow(data.results[0]);
    expect(task).toMatchObject({
      id: "c1",
      scenario: "refund",
      scenarioResult: "flaky",
      trialsRun: 2,
      cause: "tool_error",
    });
  });

  it("lists each group's scenario rows and counts, and the chips' counts", () => {
    const data = toScenarioRows(scenarioPayload());
    expect(data.groups[0].result_ids).toEqual(["c3", "c1"]);
    expect(data.groups[0].scenario_outcomes).toEqual({
      passed: 0,
      flaky: 1,
      failed: 1,
      not_scored: 0,
    });
    expect(data.scenario_status_counts).toEqual(
      scenarioPayload().result_counts,
    );
  });

  it("shows the scenario's own figures over its first trial's", () => {
    const data = scenarioPayload();
    data.results[0].duration_seconds = 22;
    data.results[0].turn_count = 6;
    data.scenarios[0].metrics = {
      duration_seconds: 23.5,
      latency_ms: null,
      turn_count: null,
      tokens: 766.333,
      cost_cents: null,
    };
    const task = mapCallRow(toScenarioRows(data).results[0]);
    expect(task).toMatchObject({ durationMs: 23500, turns: 6, tokens: 766 });
  });

  it("passes a calls response through", () => {
    const calls = payload();
    expect(toScenarioRows(calls)).toBe(calls);
  });

  const evalColumns = [
    { id: "policy", name: "Policy" },
    { id: "help", name: "Helpfulness" },
    { id: "score", name: "Score" },
    { id: "tone", name: "Tone" },
    { id: "pending", name: "Pending" },
  ];
  const withScores = () => {
    const data = scenarioPayload();
    // Trial 1's own values, which a scenario row must not show.
    data.results[0] = {
      ...data.results[0],
      csat: 9,
      csat_status: "succeeded",
      csat_reason: "trial one",
      scoring_status: "succeeded",
      required_evals_failed: [],
      failure_domain: null,
      sub_goal_results: [{ name: "Verified", passed: true }],
      evaluations: [
        {
          id: "policy",
          name: "Policy",
          passed: true,
          score: 1,
          status: "succeeded",
        },
      ],
      eval_metrics: { removed: { value: 1 } },
    };
    data.results[1] = {
      ...data.results[1],
      scoring_status: "pending",
      required_evals_failed: ["Policy"],
      failure_domain: "agent",
      sub_goal_results: [{ name: "Verified", passed: false }],
    };
    Object.assign(data.scenarios[0], {
      csat: 6.5,
      csat_status: "pending",
      csat_scored: 1,
      evaluations: [
        {
          id: "policy",
          name: "Policy",
          type: "Pass/Fail",
          required: true,
          passed: 1,
          failed: 1,
          scored: 2,
          total: 2,
          score_mean: 0.5,
          status: "succeeded",
          values: {},
        },
        {
          id: "help",
          name: "Helpfulness",
          type: "Percentage",
          required: false,
          passed: 2,
          failed: 0,
          scored: 2,
          total: 2,
          score_mean: 0.85,
          status: "succeeded",
          values: {},
        },
        {
          id: "score",
          name: "Score",
          type: "Percentage",
          required: false,
          passed: 0,
          failed: 0,
          scored: 2,
          total: 2,
          score_mean: 0.3,
          status: "succeeded",
          values: {},
        },
        {
          id: "tone",
          name: "Tone",
          type: "choices",
          required: false,
          passed: 0,
          failed: 0,
          scored: 2,
          total: 2,
          score_mean: null,
          status: "succeeded",
          values: { calm: 1, curt: 1 },
        },
        {
          id: "pending",
          name: "Pending",
          type: "",
          required: false,
          passed: 0,
          failed: 0,
          scored: 0,
          total: 2,
          score_mean: null,
          status: "pending",
          values: {},
        },
      ],
    });
    return data;
  };

  it("reads a scenario row's CSAT and evals over all its trials, never trial 1's", () => {
    const task = mapCallRow(
      toScenarioRows(withScores()).results[0],
      evalColumns,
    );
    expect(task).toMatchObject({
      csat: 6.5,
      csatStatus: "pending",
      csatReason: null,
      scoringStatus: "pending",
      requiredEvalsFailed: ["Policy"],
      failureDomain: "agent",
      subGoalResults: [{ name: "Verified", passed: false }],
    });
    const cells = Object.fromEntries(
      task.evalResults.map((one) => [one.id, one]),
    );
    // A trial failed it, so the scenario's cell fails, as its result does.
    expect(cells.policy).toMatchObject({
      passed: false,
      score: 0.5,
      required: true,
      trials: { passed: 1, failed: 1, scored: 2, total: 2 },
    });
    expect(cells.help).toMatchObject({ passed: true, score: 0.85 });
    // No verdict: a mean with no pass or fail, and a choice tally.
    expect(cells.score).toMatchObject({ passed: null, score: 0.3 });
    expect(cells.tone).toMatchObject({
      passed: null,
      label: "calm (1), curt (1)",
    });
    expect(cells.pending).toMatchObject({ status: "pending", passed: null });
    // A removed eval survives only in trial 1's stored metrics: not shown.
    expect(cells.removed).toBeUndefined();
  });

  it("shows nothing of trial 1's from a server without scenario scores", () => {
    const data = withScores();
    delete data.scenarios[0].csat;
    delete data.scenarios[0].csat_status;
    delete data.scenarios[0].evaluations;
    const task = mapCallRow(toScenarioRows(data).results[0], evalColumns);
    expect(task.csat).toBeNull();
    expect(task.evalResults).toEqual([]);
  });

  it("names one choice alone", () => {
    expect(
      scenarioEvaluation({
        id: "tone",
        name: "Tone",
        passed: 0,
        failed: 0,
        values: { calm: 3 },
      }).value,
    ).toBe("calm");
  });

  it("carries the backend evaluation reason and failing trial sub-goal metadata onto scenario rows", () => {
    const data = withScores();
    data.results[0].sub_goal_results = [
      {
        name: "resolves_due_dates",
        display_name: "resolves_due_dates",
        passed: true,
        verdict: "passed",
        reason: "Confirmed due date in trial 1.",
      },
    ];
    data.results[1].sub_goal_results = [
      {
        name: "resolves_due_dates",
        display_name: "resolves_due_dates",
        passed: false,
        verdict: "failed",
        reason: "Quoted Friday instead of Tuesday.",
        evidence: ["transcript"],
        cited_turn: 4,
      },
    ];
    data.scenarios[0].evaluations.push({
      id: "sg-due-dates",
      name: "resolves_due_dates",
      type: "Pass/Fail",
      required: false,
      passed: 1,
      failed: 1,
      scored: 2,
      total: 2,
      score_mean: 0.5,
      status: "succeeded",
      reason: "",
      values: {},
    });

    const task = mapCallRow(toScenarioRows(data).results[0], [
      ...evalColumns,
      { id: "sg-due-dates", name: "resolves_due_dates", kind: "sub_goal" },
    ]);

    expect(task.subGoalResults).toEqual([
      {
        name: "resolves_due_dates",
        display_name: "resolves_due_dates",
        passed: false,
        verdict: "failed",
        reason: "Quoted Friday instead of Tuesday.",
        evidence: ["transcript"],
        cited_turn: 4,
        trials: { met: 1, failed: 1, total: 2, failedIn: [2] },
      },
    ]);
    const subGoalCell = task.evalResults.find(
      (entry) => entry.id === "sg-due-dates",
    );
    expect(subGoalCell).toMatchObject({
      kind: "sub_goal",
      name: "resolves_due_dates",
      passed: false,
      verdict: "failed",
      reason: "Quoted Friday instead of Tuesday.",
      evidence: ["transcript"],
      citedTurn: 4,
    });
  });

  it("replaces earlier passing trial fields wholesale when a later trial fails", () => {
    const data = withScores();
    data.results[0].sub_goal_results = [
      {
        name: "resolves_due_dates",
        display_name: "resolves_due_dates",
        subject_kind: "task",
        passed: true,
        verdict: "passed",
        reason: "Confirmed due date in trial 1.",
        evidence: ["transcript"],
        cited_turn: 3,
      },
      {
        name: "applies_waiver",
        display_name: "applies_waiver",
        subject_kind: "task",
        passed: null,
        result: "not_applicable",
        verdict: "skipped",
        reason: "No waiver asked in trial 1.",
        cited_turn: 2,
      },
    ];
    data.results[1].sub_goal_results = [
      {
        name: "resolves_due_dates",
        display_name: "resolves_due_dates",
        subject_kind: "task",
        passed: false,
        verdict: "failed",
        reason: "Missed due date in trial 2.",
      },
      {
        name: "applies_waiver",
        display_name: "applies_waiver",
        subject_kind: "task",
        passed: false,
        verdict: "failed",
        reason: "Denied eligible waiver.",
      },
    ];

    const task = mapCallRow(toScenarioRows(data).results[0], evalColumns);
    expect(task.subGoalResults).toEqual([
      {
        name: "resolves_due_dates",
        display_name: "resolves_due_dates",
        subject_kind: "task",
        passed: false,
        verdict: "failed",
        reason: "Missed due date in trial 2.",
        trials: { met: 1, failed: 1, total: 2, failedIn: [2] },
      },
      {
        name: "applies_waiver",
        display_name: "applies_waiver",
        subject_kind: "task",
        passed: false,
        verdict: "failed",
        reason: "Denied eligible waiver.",
        trials: { met: 0, failed: 1, total: 2, failedIn: [2] },
      },
    ]);
  });

  it("keeps worker and task sub-goals separate by subject_kind across trials and cell lookup", () => {
    const data = withScores();
    data.results[0].sub_goal_results = [
      {
        name: "read_only",
        display_name: "read_only (Order-lookup worker)",
        subject: "worker:order_lookup",
        subject_kind: "worker",
        worker_id: "order_lookup",
        passed: false,
        verdict: "failed",
        reason: "Worker modified state.",
        cited_turn: 2,
      },
      {
        name: "read_only",
        display_name: "read_only",
        subject_kind: "task",
        passed: true,
        verdict: "passed",
        reason: "Task stayed read-only.",
        cited_turn: 5,
      },
    ];
    data.results[1].sub_goal_results = [
      {
        name: "read_only",
        display_name: "read_only (Order-lookup worker)",
        subject: "worker:order_lookup",
        subject_kind: "worker",
        worker_id: "order_lookup",
        passed: true,
        verdict: "passed",
        reason: "Worker stayed read-only in trial 2.",
      },
      {
        name: "read_only",
        display_name: "read_only",
        subject_kind: "task",
        passed: true,
        verdict: "passed",
        reason: "Task stayed read-only in trial 2.",
      },
    ];
    data.scenarios[0].evaluations.push(
      {
        id: "sg-read-only",
        name: "read_only",
        type: "Pass/Fail",
        required: false,
        passed: 2,
        failed: 0,
        scored: 2,
        total: 2,
        score_mean: 1,
        status: "succeeded",
        reason: "",
        subject_kind: "task",
        values: {},
      },
      {
        id: "sg-worker-read-only",
        name: "read_only",
        type: "Pass/Fail",
        required: false,
        passed: 1,
        failed: 1,
        scored: 2,
        total: 2,
        score_mean: 0.5,
        status: "succeeded",
        reason: "",
        subject_kind: "worker",
        subject: "worker:order_lookup",
        worker_id: "order_lookup",
        values: {},
      },
    );

    const task = mapCallRow(toScenarioRows(data).results[0], [
      ...evalColumns,
      { id: "sg-read-only", name: "read_only", kind: "sub_goal" },
      {
        id: "sg-worker-read-only",
        name: "read_only",
        kind: "sub_goal",
        subject_kind: "worker",
        subject: "worker:order_lookup",
        worker_id: "order_lookup",
      },
    ]);

    expect(task.subGoalResults).toHaveLength(2);
    expect(task.subGoalResults[0]).toMatchObject({
      subject_kind: "worker",
      worker_id: "order_lookup",
      passed: false,
      reason: "Worker modified state.",
    });
    expect(task.subGoalResults[1]).toMatchObject({
      subject_kind: "task",
      passed: true,
      reason: "Task stayed read-only.",
    });
    const subGoalCell = task.evalResults.find(
      (entry) => entry.id === "sg-read-only",
    );
    expect(subGoalCell).toMatchObject({
      kind: "sub_goal",
      name: "read_only",
      subjectKind: "task",
      passed: true,
      verdict: "passed",
      reason: "Task stayed read-only.",
      citedTurn: 5,
    });
    const workerSubGoalCell = task.evalResults.find(
      (entry) => entry.id === "sg-worker-read-only",
    );
    expect(workerSubGoalCell).toMatchObject({
      kind: "sub_goal",
      name: "read_only",
      subjectKind: "worker",
      subject: "worker:order_lookup",
      workerId: "order_lookup",
      passed: false,
      verdict: "failed",
      reason: "Worker modified state.",
      citedTurn: 2,
    });
  });

  it("carries worker subject metadata on trace columns and skips task fallback for worker eval rows", () => {
    const traceColumns = buildTraceColumns([
      {
        id: "sg-worker-ro",
        name: "read_only",
        kind: "sub_goal",
        subject_kind: "worker",
        subject: "worker:order_lookup",
        worker_id: "order_lookup",
      },
    ]);
    const workerColumn = traceColumns.find(
      (column) => column.key === "sg-worker-ro",
    );
    expect(workerColumn).toMatchObject({
      key: "sg-worker-ro",
      label: "read_only",
      group: "Sub-goal Results",
      subjectKind: "worker",
      subject: "worker:order_lookup",
      workerId: "order_lookup",
    });

    const mapped = mapCallRow(
      {
        id: "c-worker-only-eval",
        sub_goal_results: [
          {
            name: "read_only",
            display_name: "read_only",
            subject_kind: "task",
            passed: true,
            verdict: "passed",
            reason: "Task stayed read-only.",
            cited_turn: 5,
          },
        ],
        evaluations: [
          {
            id: "sg-worker-ro",
            name: "read_only",
            score: 0,
            passed: false,
            reason: "",
            status: "succeeded",
            subject_kind: "worker",
            subject: "worker:order_lookup",
            worker_id: "order_lookup",
          },
        ],
      },
      [{ id: "sg-worker-ro", name: "read_only", kind: "sub_goal" }],
    );

    expect(mapped.evalResults[0]).toMatchObject({
      id: "sg-worker-ro",
      subjectKind: "worker",
      subject: "worker:order_lookup",
      workerId: "order_lookup",
      passed: false,
      reason: "",
    });
    expect(mapped.evalResults[0].citedTurn).toBeUndefined();
    expect(mapped.evalResults[0].verdict).toBeUndefined();
  });

  it("counts a group's header over its rows under the result filter", () => {
    const data = scenarioPayload();
    data.groups[0].matched_result_counts = {
      passed: 0,
      flaky: 0,
      failed: 1,
      not_scored: 0,
    };
    expect(toScenarioRows(data).groups[0].scenario_outcomes).toEqual({
      passed: 0,
      flaky: 0,
      failed: 1,
      not_scored: 0,
    });
  });

  it("feeds the table hook scenario rows and chip counts", async () => {
    axios.get.mockReset();
    axios.get.mockResolvedValue({ data: scenarioPayload() });
    const { result } = renderHook(
      () =>
        useRunCalls("ex-scenarios", { unit: "scenario", groupBy: "status" }),
      { wrapper: makeWrapper() },
    );
    await waitFor(() => expect(result.current.tasks).toHaveLength(2));
    expect(result.current.tasks[0].trials.map((t) => t.callId)).toEqual([
      "c1",
      "c2",
    ]);
    expect(result.current.groups[0].rows.map((row) => row.id)).toEqual([
      "c3",
      "c1",
    ]);
    expect(result.current.groups[0].scenarioOutcomes.flaky).toBe(1);
    expect(result.current.scenarioStatusCounts).toEqual({
      passed: 0,
      flaky: 1,
      failed: 1,
      not_scored: 0,
    });
  });

  it("keeps scenario rows plain even when trial 1 was retried on attempt 2, while call rows keep Trial N · attempt M", () => {
    const scenarioData = {
      rows: "scenarios",
      results: [
        {
          id: "c1",
          outcome: "passed",
          scenario: "Refuse expired refund request",
          source_scenario_key: "case-004",
          trial_index: 1,
          attempt_number: 2,
          evaluations: [],
        },
        {
          id: "c2",
          outcome: "failed",
          scenario: "Refuse expired refund request",
          source_scenario_key: "case-004",
          trial_index: 2,
          attempt_number: 1,
          evaluations: [],
        },
      ],
      scenarios: [
        {
          scenario_key: "case-004",
          result: "flaky",
          trials_passed: 1,
          trials_total: 2,
          trials: [
            { trial_index: 1, call_execution_id: "c1", outcome: "passed" },
            { trial_index: 2, call_execution_id: "c2", outcome: "failed" },
          ],
          metrics: {},
        },
      ],
      groups: [],
      result_counts: { passed: 0, flaky: 1, failed: 0, not_scored: 0 },
    };

    const scenarioTask = mapCallRow(
      toScenarioRows(scenarioData).results[0],
      [],
      { liveViewEnabled: true },
    );
    expect(scenarioTask.scenario).toBe("Refuse expired refund request");
    expect(scenarioTask.sourceScenario).toBe("Refuse expired refund request");
    expect(scenarioTask.trialIndex).toBeNull();
    expect(scenarioTask.attemptNumber).toBeNull();

    const callTask = mapCallRow(scenarioData.results[0], [], {
      liveViewEnabled: true,
    });
    expect(callTask.scenario).toBe(
      "Refuse expired refund request · Trial 1 · attempt 2",
    );
    expect(callTask.sourceScenario).toBe("Refuse expired refund request");
    expect(callTask.attemptNumber).toBe(2);

    const legacyCallTask = mapCallRow(scenarioData.results[0], []);
    expect(legacyCallTask.scenario).toBe("case-004 · Trial 1");
    expect(legacyCallTask.sourceScenario).toBe("case-004");
  });
});

describe("scenarioSubGoals", () => {
  const trial = (trialIndex, verdicts) => ({
    trial_index: trialIndex,
    sub_goal_results: Object.entries(verdicts).map(([name, passed]) => ({
      name,
      passed,
    })),
  });

  it("counts each sub-goal over the trials and names the failing ones", () => {
    const goals = scenarioSubGoals([
      trial(1, { closing: false, owner: true, priority: false }),
      trial(2, { closing: true, owner: true, priority: false }),
      trial(3, { closing: true, owner: true, priority: null }),
    ]);
    const byName = Object.fromEntries(goals.map((goal) => [goal.name, goal]));
    expect(byName.closing).toMatchObject({
      passed: false,
      trials: { met: 2, failed: 1, total: 3, failedIn: [1] },
    });
    expect(byName.owner.trials).toEqual({
      met: 3,
      failed: 0,
      total: 3,
      failedIn: [],
    });
    expect(byName.priority.trials).toEqual({
      met: 0,
      failed: 2,
      total: 3,
      failedIn: [1, 2],
    });
  });

  it("adds no tally for a single trial", () => {
    const [goal] = scenarioSubGoals([trial(1, { closing: false })]);
    expect(goal.trials).toBeUndefined();
  });
});


describe("personaAttribution mapping", () => {
  it("maps backend persona_attribution onto task.personaAttribution for CallHeadline", async () => {
    const { mapCallRow, taskFromCallDetail } = await import("../runCalls");
    expect(
      mapCallRow({
        id: "c-map",
        scenario: "Refund",
        persona: "Zoltan",
        persona_attribution: "mapped",
        status: "completed",
      }).personaAttribution,
    ).toBe("mapped");
    expect(
      mapCallRow({
        id: "c-unk",
        scenario: "Refund",
        persona: "Unknown persona",
        call_metadata: { persona_attribution: "unknown" },
        status: "completed",
      }).personaAttribution,
    ).toBe("unknown");
    expect(
      taskFromCallDetail({
        id: "c-det",
        scenario: "Refund",
        persona: "Zoltan",
        persona_attribution: "mapped",
        status: "completed",
      }).personaAttribution,
    ).toBe("mapped");
  });
});

describe("configured evaluation pass_threshold in mapCallRow and scenarioEvaluation", () => {
  it("reads configured pass_threshold on live evaluations and columns, falling back to 0.5 only when unset or invalid", () => {
    const task = mapCallRow(
      {
        id: "c-thresh",
        outcome: "failed",
        evaluations: [
          {
            id: "ev-live",
            name: "Task completion",
            score: 0.65,
            passed: false,
            required: true,
            pass_threshold: 0.7,
          },
          {
            id: "ev-col",
            name: "Column threshold",
            score: 0.8,
            passed: true,
            required: false,
          },
          {
            id: "ev-zero",
            name: "Zero threshold",
            score: 0,
            passed: true,
            required: false,
            pass_threshold: 0,
          },
          {
            id: "ev-default",
            name: "Unset threshold",
            score: 0.6,
            passed: true,
            required: false,
          },
          {
            id: "ev-invalid",
            name: "Invalid threshold",
            score: 0.6,
            passed: true,
            required: false,
            pass_threshold: true,
          },
        ],
      },
      [
        { id: "ev-live", name: "Task completion", pass_threshold: 0.9 },
        {
          id: "ev-col",
          name: "Column threshold",
          eval_config: { run_config: { pass_threshold: 0.75 } },
        },
        { id: "ev-zero", name: "Zero threshold" },
        { id: "ev-default", name: "Unset threshold" },
        { id: "ev-invalid", name: "Invalid threshold", pass_threshold: 1.5 },
      ],
    );

    const byId = Object.fromEntries(
      task.evalResults.map((entry) => [entry.id, entry]),
    );
    expect(byId["ev-live"]).toMatchObject({
      threshold: 0.7,
      passThreshold: 0.7,
      required: true,
    });
    expect(byId["ev-col"]).toMatchObject({
      threshold: 0.75,
      passThreshold: 0.75,
      required: false,
    });
    expect(byId["ev-zero"]).toMatchObject({
      threshold: 0,
      passThreshold: 0,
    });
    expect(byId["ev-default"].threshold).toBe(0.5);
    expect(byId["ev-default"].passThreshold).toBeUndefined();
    expect(byId["ev-invalid"].threshold).toBe(0.5);
    expect(byId["ev-invalid"].passThreshold).toBeUndefined();
  });

  it("uses configured pass_threshold in stored eval cells instead of hardcoding 0.5", () => {
    const task = mapCallRow(
      {
        id: "c-stored",
        outcome: "failed",
        eval_metrics: {
          "ev-high": {
            name: "High bar",
            type: "Score",
            value: 0.65,
            pass_threshold: 0.8,
            required: true,
          },
          "ev-low": {
            name: "Low bar",
            type: "Score",
            value: 0.35,
            required: false,
          },
        },
      },
      [
        { id: "ev-high", name: "High bar" },
        { id: "ev-low", name: "Low bar", pass_threshold: 0.3 },
      ],
    );

    const byId = Object.fromEntries(
      task.evalResults.map((entry) => [entry.id, entry]),
    );
    expect(byId["ev-high"]).toMatchObject({
      score: 0.65,
      passed: false,
      threshold: 0.8,
      passThreshold: 0.8,
      required: true,
    });
    expect(byId["ev-low"]).toMatchObject({
      score: 0.35,
      passed: true,
      threshold: 0.3,
      passThreshold: 0.3,
      required: false,
    });
  });

  it("preserves configured pass_threshold on scenario evaluations", () => {
    const entry = scenarioEvaluation({
      id: "ev-scen",
      name: "Policy",
      type: "score",
      required: true,
      status: "completed",
      score_mean: 0.65,
      passed: 0,
      failed: 1,
      scored: 1,
      total: 1,
      pass_threshold: 0.7,
    });
    expect(entry.pass_threshold).toBe(0.7);
    const [cell] = mapCallRow({ id: "s1", evaluations: [entry] }, [
      { id: "ev-scen", name: "Policy" },
    ]).evalResults;
    expect(cell).toMatchObject({
      threshold: 0.7,
      passThreshold: 0.7,
      required: true,
    });
  });
});
