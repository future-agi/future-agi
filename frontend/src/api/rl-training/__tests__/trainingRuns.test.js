import { createElement } from "react";
import { describe, expect, it, vi } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn() },
}));

const { default: axios } = await import("src/utils/axios");
const {
  compareFromApi,
  runDetailFromApi,
  runsFromApi,
  useCompare,
  useTrainingRun,
  useTrainingRuns,
  useWorkspaceRuns,
  workspaceRunsFromApi,
  deleteRunsBody,
  workspaceRunsParams,
} = await import("../trainingRuns");

const queryWrapper = () => {
  const client = new QueryClient();
  const wrapper = ({ children }) =>
    createElement(QueryClientProvider, { client }, children);
  return wrapper;
};

describe("training runs adapters", () => {
  it("keeps the untagged bucket as a row, and unpriced credits and a missing held-out null", () => {
    const runs = runsFromApi({
      count: 2,
      named_count: 1,
      environment_name: "Retail",
      page: 1,
      page_size: 10,
      results: [
        {
          run_ref: "untagged",
          kind: "untagged",
          trains: "model",
          name: "Untagged attempts",
          state: "running",
          scored: 0,
          passed: 0,
          not_scored: 3,
          training_pass_rate: null,
          credits: null,
          held_out: null,
        },
        {
          run_ref: "tr_1",
          kind: "labelled",
          trains: "agent",
          state: "finished",
          credits: "12.5000",
          held_out: {
            evaluation_id: "ev1",
            state: "finished",
            checkpoint: "c1",
            pass_rate: null,
            ci95: null,
            coverage_too_low: true,
          },
        },
      ],
    });
    // Run counts read named_count, which leaves the bucket out.
    expect(runs).toMatchObject({
      count: 2,
      namedCount: 1,
      environmentName: "Retail",
    });
    expect(runs.results[0]).toMatchObject({
      id: "untagged",
      kind: "untagged",
      credits: null,
      unscored: 3,
      heldOut: null,
      trainingScore: { rate: null, passed: 0, scored: 0 },
    });
    expect(runs.results[1]).toMatchObject({
      id: "tr_1",
      credits: 12.5,
      heldOut: { evaluationId: "ev1", passRate: null, coverageTooLow: true },
    });
  });

  it("reads a run's tiles and rounds", () => {
    const run = runDetailFromApi({
      run_ref: "hr_1",
      kind: "hosted",
      trains: "agent",
      name: "run 1",
      state: "finished",
      tiles: {
        training_pass_rate: 0.5,
        attempts: 4,
        not_scored: 1,
        credits: null,
        credits_partial: false,
      },
      by_round: [{ round: 1, date: null, pass_rate: 0.5 }],
      held_out: [],
    });
    expect(run).toMatchObject({
      id: "hr_1",
      attempts: 4,
      unscored: 1,
      credits: null,
      trainingScore: { rate: 0.5 },
      byRound: [{ round: 1, date: null, passRate: 0.5 }],
      heldOut: [],
    });
  });

  it("reads a run's 0 as not priced, as its attempts' rows do", () => {
    // sum_credits adds up attempts whose charge isn't counted yet as "0".
    const sent = { credits: "0", credits_partial: false };
    expect(runsFromApi({ results: [sent] }).results[0].credits).toBeNull();
    expect(runDetailFromApi({ tiles: sent }).credits).toBeNull();
  });

  it("reads compare/: the baseline, a held-out headline and rates in the runs' order", () => {
    const compare = compareFromApi({
      runs: [
        { run_ref: "tr_a", name: "a", held_out: null, training_pass_rate: 0.5 },
        {
          run_ref: "tr_b",
          name: "b",
          held_out: { checkpoint: "c", pass_rate: 0.8, ci95: [0.5, 0.9] },
          training_pass_rate: 0.7,
        },
      ],
      headline: {
        basis: "held_out",
        baseline: "tr_a",
        delta: 0.3,
        verdict: null,
        verdict_reason: "reward_versions_differ",
        training: { delta: 0.2, verdict: "improved", verdict_reason: null },
      },
      counts: { better: 1, worse: 0, same: 0, too_few: 0 },
      scenarios: [
        {
          scenario: "s1",
          title: "S1",
          by_run: [
            { run_ref: "tr_b", pass_rate: 0.9, scored: 4 },
            { run_ref: "tr_a", pass_rate: null, scored: 0 },
          ],
        },
        {
          scenario: "s2",
          title: "S2",
          by_run: [
            { run_ref: "tr_a", pass_rate: 1, scored: 1 },
            { run_ref: "tr_b", pass_rate: 1, scored: 2 },
          ],
        },
      ],
    });
    expect(compare.runs.map((run) => run.isBaseline)).toEqual([true, false]);
    expect(compare.runs[1]).toMatchObject({
      trainingRate: 0.7,
      heldOutRate: 0.8,
    });
    expect(compare.headline).toEqual({
      basis: "held_out",
      delta: 0.3,
      verdict: null,
      verdictReason: "reward_versions_differ",
      training: { delta: 0.2, verdict: "improved", verdictReason: null },
    });
    expect(compare.counts).toEqual({ better: 1, worse: 0 });
    expect(compare.scenarios[0]).toEqual({
      scenarioKey: "s1",
      name: "S1",
      rates: [null, 0.9],
    });
  });

  it("keeps a page on screen while the next loads, never another lock's runs", async () => {
    axios.get.mockResolvedValue({ data: { count: 12, results: [] } });
    const { result, rerender } = renderHook(
      ({ lockId, page }) =>
        useTrainingRuns("env-1", { lockId, page, keepPage: true }),
      { wrapper: queryWrapper(), initialProps: { lockId: "lock-1", page: 1 } },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    axios.get.mockReturnValue(new Promise(() => {}));
    rerender({ lockId: "lock-1", page: 2 });
    expect(result.current.isPlaceholderData).toBe(true);
    rerender({ lockId: "lock-2", page: 2 });
    expect(result.current.data).toBeUndefined();
  });

  it("shows a workspace run that arrives after the first read", async () => {
    const page = (results) => ({ data: { count: results.length, results } });
    const row = { environment_id: "env-1", run: { run_ref: "run-1" } };
    axios.get.mockResolvedValue(page([row])).mockResolvedValueOnce(page([]));
    const { result } = renderHook(
      () => useWorkspaceRuns({ refetchInterval: 10 }),
      { wrapper: queryWrapper() },
    );
    await waitFor(() => expect(result.current.data?.count).toBe(1));
  });

  it("sends each filter as the API names it, with dates from the start of the user's day", () => {
    vi.useFakeTimers({ now: new Date(2026, 11, 28, 15, 30) });
    const sent = (filters) =>
      workspaceRunsParams({ page: 1, pageSize: 10, filters });
    const paging = { page: 1, page_size: 10 };
    expect(sent({ search: "", status: "" })).toEqual(paging);
    expect(
      sent({ search: "ppo", environment: "env-1", trains: "model" }),
    ).toEqual({
      ...paging,
      search: "ppo",
      environment_id: "env-1",
      trains: "model",
    });
    expect(
      workspaceRunsParams({ page: 1, pageSize: 10, sort: "-attempts" }),
    ).toEqual({ ...paging, ordering: "-attempts" });
    expect(deleteRunsBody({ runIds: ["tr_1"] })).toEqual({
      run_refs: ["tr_1"],
    });
    expect(
      deleteRunsBody({
        exceptRunIds: ["tr_1"],
        expectedCount: 4,
        filters: { status: "finished", environment: "env-1" },
      }),
    ).toEqual({
      select_all: true,
      run_refs: ["tr_1"],
      expected_count: 4,
      status: "finished",
      environment_id: "env-1",
    });
    expect(sent({ environment: "ready:suite-1" })).toEqual({
      ...paging,
      suite_release_id: "suite-1",
    });
    expect(sent({ started: "last7" })).toEqual({
      ...paging,
      started_after: new Date(2026, 11, 22).toISOString(),
    });
    expect(sent({ started: "older" })).toEqual({
      ...paging,
      started_before: new Date(2026, 10, 29).toISOString(),
    });
    vi.useRealTimers();
  });

  it("groups ready rows and routes ready hooks to rl-ui/ready/", async () => {
    const sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee";
    const rid = `ready:${sid}`;
    const u = (p) => `/simulate/api/rl-ui/ready/${sid}/${p}`;
    const run = {
      run_ref: "tr_r1",
      kind: "labelled",
      trains: "model",
      name: "ppo",
      state: "finished",
    };
    const { groups } = workspaceRunsFromApi({
      count: 1,
      results: [
        {
          environment_id: null,
          suite_release_id: sid,
          environment_name: "Retail",
          active_lock: null,
          run,
        },
      ],
    });
    expect(groups[0]).toMatchObject({
      environmentId: rid,
      suiteReleaseId: sid,
      isReady: true,
      environmentName: "Retail",
    });
    axios.get
      .mockReset()
      .mockResolvedValue({ data: { count: 0, named_count: 0, results: [] } });
    const wrapper = ({ children }) =>
      createElement(
        QueryClientProvider,
        { client: new QueryClient() },
        children,
      );
    renderHook(() => useTrainingRuns(rid), { wrapper });
    await waitFor(() =>
      expect(axios.get).toHaveBeenCalledWith(u("runs/"), {
        params: { page: 1, page_size: 10 },
        signal: expect.any(AbortSignal),
      }),
    );
    renderHook(() => useTrainingRun(rid, "tr_r1"), { wrapper });
    await waitFor(() =>
      expect(axios.get).toHaveBeenCalledWith(u("runs/tr_r1/"), {
        signal: expect.any(AbortSignal),
      }),
    );
    renderHook(() => useCompare(rid, ["tr_r1", "tr_r2"]), { wrapper });
    await waitFor(() =>
      expect(axios.get).toHaveBeenCalledWith(u("compare/"), {
        params: { runs: "tr_r1,tr_r2" },
        signal: expect.any(AbortSignal),
      }),
    );
    renderHook(() => useCompare("env-1", ["a", "b"], { lockId: "lock-1" }), {
      wrapper,
    });
    await waitFor(() =>
      expect(axios.get).toHaveBeenCalledWith(
        "/simulate/api/rl-ui/env-1/compare/",
        {
          params: { runs: "a,b", lock: "lock-1" },
          signal: expect.any(AbortSignal),
        },
      ),
    );
  });
});
