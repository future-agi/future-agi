import { describe, it, expect, vi, beforeEach } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("src/api/simulate-environments/harnessEnvironments", () => ({
  listHarnessEnvironments: vi.fn(),
  deleteHarnessEnvironment: vi.fn(),
  renameHarnessEnvironment: vi.fn(),
  deleteAppliedEvaluation: vi.fn(),
  updateAppliedEvaluation: vi.fn(),
  setEvaluationRequirement: vi.fn(),
  addSuggestedEvaluation: vi.fn(),
}));

const {
  renameHarnessEnvironment,
  deleteAppliedEvaluation,
  updateAppliedEvaluation,
  setEvaluationRequirement,
  addSuggestedEvaluation,
} = await import("src/api/simulate-environments/harnessEnvironments");
const {
  useRenameEnvironment,
  useRemoveAppliedEvaluation,
  useEditAppliedEvaluation,
  useSetEvaluationRequirement,
  useAddSuggestedEvaluation,
  environmentRunTestKey,
  myEnvironmentsListKey,
  SIMULATE_ENVIRONMENTS_KEY,
} = await import("src/api/simulate-environments/environments");
const { harnessEnvironmentKey } = await import(
  "src/api/simulate-environments/environment"
);

const makeWrapper = () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { client, wrapper };
};

const RUN_VERDICT_KEYS = [
  ["run-test-executions", "rt-1", 0, 10, null],
  ["simulation-run-results-v3", "exec-1", "summary"],
  ["simulation-run-analytics-v3", "exec-1"],
  ["test-execution-detail", "KPIS", "exec-1"],
  ["test-execution-detail", "KPIS", "exec-1", "summary"],
  ["simulation-call-detail-v3", "call-1"],
  ["harness-run-compare", "env-1", "exec-1,exec-2"],
  ["simulation-live-run", "exec-1"],
  [...myEnvironmentsListKey(), { page: 1, limit: 25 }],
];

const seedRunVerdicts = (client) =>
  RUN_VERDICT_KEYS.forEach((key) => client.setQueryData(key, { cached: true }));

const expectRunVerdictsInvalidated = (client, invalidated) =>
  RUN_VERDICT_KEYS.forEach((key) =>
    expect(client.getQueryState(key)?.isInvalidated).toBe(invalidated),
  );

describe("useRenameEnvironment (§8)", () => {
  beforeEach(() => vi.clearAllMocks());

  it("seeds the detail cache from the returned §6 body and invalidates the list", async () => {
    const detailBody = { id: "env-1", overview: { name: "Renamed" } };
    renameHarnessEnvironment.mockResolvedValue(detailBody);
    const { client, wrapper } = makeWrapper();
    const setSpy = vi.spyOn(client, "setQueryData");
    const invalidateSpy = vi.spyOn(client, "invalidateQueries");

    const { result } = renderHook(() => useRenameEnvironment(), { wrapper });
    result.current.mutate({ id: "env-1", name: "Renamed" });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(renameHarnessEnvironment).toHaveBeenCalledWith("env-1", "Renamed");
    expect(setSpy).toHaveBeenCalledWith(harnessEnvironmentKey("env-1"), detailBody);
    expect(invalidateSpy).toHaveBeenCalled();
  });
});

describe("useRemoveAppliedEvaluation (§9)", () => {
  beforeEach(() => vi.clearAllMocks());

  it("invalidates the detail query and every run-verdict cache so stale verdicts refresh", async () => {
    deleteAppliedEvaluation.mockResolvedValue(undefined);
    const { client, wrapper } = makeWrapper();
    client.setQueryData(harnessEnvironmentKey("env-1"), {
      overview: { run: { run_test_id: "rt-1" } },
    });
    const runKeys = [
      ["run-test-executions", "rt-1", 0, 10, null],
      ["run-test-executions", "rt-1", "filter-index"],
      ["simulation-run-results-v3", "exec-1", "summary"],
      ["simulation-run-analytics-v3", "exec-1"],
      ["simulation-run-analytics-v3", "exec-1", "reliability"],
      ["test-execution-detail", "KPIS", "exec-1"],
      ["test-execution-detail", "KPIS", "exec-1", "summary"],
      ["simulation-call-detail-v3", "call-1"],
      ["harness-run-compare", "env-1", "exec-1,exec-2", 1, 25, "", {}, "goal", "movement"],
      ["simulation-live-run", "exec-1"],
      ["simulation-live-trial", "exec-1", "call-1"],
      environmentRunTestKey("rt-1"),
      [...myEnvironmentsListKey(), { page: 1, limit: 25 }],
    ];
    const unrelatedKeys = [
      ["run-test-executions", "rt-other", 0, 10, null],
      ["harness-run-compare", "env-other", "exec-9,exec-10", 1, 25, "", {}, "goal", "movement"],
    ];
    [...runKeys, ...unrelatedKeys].forEach((key) =>
      client.setQueryData(key, { cached: true }),
    );
    const invalidateSpy = vi.spyOn(client, "invalidateQueries");

    const { result } = renderHook(() => useRemoveAppliedEvaluation(), { wrapper });
    result.current.mutate({ id: "env-1", evalConfigId: "eval-1" });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(deleteAppliedEvaluation).toHaveBeenCalledWith("env-1", "eval-1");
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: harnessEnvironmentKey("env-1"),
    });
    runKeys.forEach((key) =>
      expect(client.getQueryState(key)?.isInvalidated).toBe(true),
    );
    unrelatedKeys.forEach((key) =>
      expect(client.getQueryState(key)?.isInvalidated).toBe(false),
    );
  });

  it("falls back to invalidating all run-test-executions when runTestId is not cached", async () => {
    deleteAppliedEvaluation.mockResolvedValue(undefined);
    const { client, wrapper } = makeWrapper();
    client.setQueryData(["run-test-executions", "rt-unknown", 0, 10, null], {
      runs: [],
    });

    const { result } = renderHook(() => useRemoveAppliedEvaluation(), { wrapper });
    await result.current.mutateAsync({ id: "env-1", evalConfigId: "eval-1" });

    expect(
      client.getQueryState(["run-test-executions", "rt-unknown", 0, 10, null])
        ?.isInvalidated,
    ).toBe(true);
  });

  it("reconciles run verdicts on 404 but leaves active run caches untouched on 409/403 refusals", async () => {
    const { client, wrapper } = makeWrapper();
    client.setQueryData(harnessEnvironmentKey("env-1"), {
      overview: { run: { run_test_id: "rt-1" } },
    });
    const runKey = ["simulation-run-results-v3", "exec-1", "summary"];
    const listKey = [...myEnvironmentsListKey(), { page: 1, limit: 25 }];
    const runTestKey = environmentRunTestKey("rt-1");
    [runKey, listKey, runTestKey].forEach((key) =>
      client.setQueryData(key, { cached: true }),
    );

    deleteAppliedEvaluation.mockRejectedValueOnce({
      statusCode: 409,
      detail: "Still building",
    });
    const { result } = renderHook(() => useRemoveAppliedEvaluation(), { wrapper });
    await expect(
      result.current.mutateAsync({ id: "env-1", evalConfigId: "eval-1" }),
    ).rejects.toBeTruthy();

    expect(
      client.getQueryState(harnessEnvironmentKey("env-1"))?.isInvalidated,
    ).toBe(true);
    expect(client.getQueryState(runTestKey)?.isInvalidated).toBe(true);
    expect(client.getQueryState(runKey)?.isInvalidated).toBe(false);
    expect(client.getQueryState(listKey)?.isInvalidated).toBe(false);

    deleteAppliedEvaluation.mockRejectedValueOnce({
      statusCode: 404,
      detail: "Already removed",
    });
    await expect(
      result.current.mutateAsync({ id: "env-1", evalConfigId: "eval-1" }),
    ).rejects.toBeTruthy();

    expect(client.getQueryState(runKey)?.isInvalidated).toBe(true);
    expect(client.getQueryState(listKey)?.isInvalidated).toBe(true);
  });
});

describe("useSetEvaluationRequirement", () => {
  beforeEach(() => vi.clearAllMocks());

  it("seeds environment detail and invalidates run-verdict, compare, call-detail, and run-test caches", async () => {
    const updatedDetail = {
      id: "env-1",
      overview: { run: { run_test_id: "rt-1" } },
      evaluations: {
        selected: [{ id: "eval-1", required: true, pass_threshold: 0.8 }],
      },
    };
    setEvaluationRequirement.mockResolvedValue(updatedDetail);
    const { client, wrapper } = makeWrapper();

    const affectedKeys = [
      ["run-test-executions", "rt-1", 0, 10, null],
      ["run-test-executions", "rt-1", "filter-index"],
      ["simulation-run-results-v3", "exec-1", "summary"],
      ["simulation-run-results-v3", "exec-1", 1, 25],
      ["simulation-run-analytics-v3", "exec-1"],
      ["simulation-run-analytics-v3", "exec-1", "reliability"],
      ["simulation-call-detail-v3", "call-1"],
      ["harness-run-compare", "env-1", "exec-1,exec-2", 1, 25, "", {}, "goal", "movement"],
      ["simulation-live-run", "exec-1"],
      ["simulation-live-trial", "exec-1", "call-1"],
      ["harness-environment", "env-1", "scenarios-history", {}],
      ["harness-environment", "env-1", "scenario-runs", "sc-1", 10],
      environmentRunTestKey("rt-1"),
      [...myEnvironmentsListKey(), { page: 1, limit: 25 }],
    ];
    const unrelatedKeys = [
      ["run-test-executions", "rt-other", 0, 10, null],
      ["harness-run-compare", "env-other", "exec-9,exec-10", 1, 25, "", {}, "goal", "movement"],
    ];
    [...affectedKeys, ...unrelatedKeys].forEach((key) =>
      client.setQueryData(key, { cached: true }),
    );

    const { result } = renderHook(() => useSetEvaluationRequirement(), {
      wrapper,
    });
    await result.current.mutateAsync({
      id: "env-1",
      evalConfigId: "eval-1",
      required: true,
      passThreshold: 0.8,
    });

    expect(setEvaluationRequirement).toHaveBeenCalledWith("env-1", "eval-1", {
      required: true,
      passThreshold: 0.8,
    });
    expect(client.getQueryData(harnessEnvironmentKey("env-1"))).toEqual(
      updatedDetail,
    );
    expect(
      client.getQueryState(harnessEnvironmentKey("env-1"))?.isInvalidated,
    ).toBe(false);
    affectedKeys.forEach((key) =>
      expect(client.getQueryState(key)?.isInvalidated).toBe(true),
    );
    unrelatedKeys.forEach((key) =>
      expect(client.getQueryState(key)?.isInvalidated).toBe(false),
    );
  });

  it("invalidates environment detail and all run-test-executions when response omits detail", async () => {
    setEvaluationRequirement.mockResolvedValue(undefined);
    const { client, wrapper } = makeWrapper();
    client.setQueryData(harnessEnvironmentKey("env-1"), { id: "env-1" });
    client.setQueryData(["run-test-executions", "rt-1", 0, 10, null], {
      runs: [],
    });

    const { result } = renderHook(() => useSetEvaluationRequirement(), {
      wrapper,
    });
    await result.current.mutateAsync({
      id: "env-1",
      evalConfigId: "eval-1",
      required: false,
    });

    expect(
      client.getQueryState(harnessEnvironmentKey("env-1"))?.isInvalidated,
    ).toBe(true);
    expect(
      client.getQueryState(["run-test-executions", "rt-1", 0, 10, null])
        ?.isInvalidated,
    ).toBe(true);
  });

  it("leaves cached run verdicts untouched when the update fails", async () => {
    setEvaluationRequirement.mockRejectedValue({
      statusCode: 400,
      detail: "Invalid pass threshold",
    });
    const { client, wrapper } = makeWrapper();
    const key = ["simulation-run-results-v3", "exec-1", "summary"];
    client.setQueryData(key, { pass_rate: 50 });

    const { result } = renderHook(() => useSetEvaluationRequirement(), {
      wrapper,
    });
    await expect(
      result.current.mutateAsync({
        id: "env-1",
        evalConfigId: "eval-1",
        passThreshold: 2,
      }),
    ).rejects.toBeTruthy();

    expect(client.getQueryState(key)?.isInvalidated).toBe(false);
  });
});

describe("useEditAppliedEvaluation", () => {
  beforeEach(() => vi.clearAllMocks());

  const RAW = {
    id: "rt-1",
    simulate_eval_configs_detail: [
      { id: "eval-1", name: "a", mapping: { conversation: "transcript" } },
      { id: "eval-2", name: "b", mapping: {} },
    ],
  };
  const UPDATED = {
    id: "eval-1",
    name: "a",
    mapping: { conversation: "voice_recording" },
  };
  const vars = {
    id: "env-1",
    evalConfigId: "eval-1",
    runTestId: "rt-1",
    body: { mapping: { conversation: "voice_recording" } },
  };

  it("sends the edit and resolves the updated eval", async () => {
    updateAppliedEvaluation.mockResolvedValue(UPDATED);
    const { wrapper } = makeWrapper();
    const { result } = renderHook(() => useEditAppliedEvaluation(), {
      wrapper,
    });

    await expect(result.current.mutateAsync(vars)).resolves.toEqual(UPDATED);
    expect(updateAppliedEvaluation).toHaveBeenCalledWith(
      "env-1",
      "eval-1",
      vars.body,
    );
  });

  it("replaces only the edited row in the cached run test", async () => {
    updateAppliedEvaluation.mockResolvedValue(UPDATED);
    const { client, wrapper } = makeWrapper();
    client.setQueryData(environmentRunTestKey("rt-1"), RAW);
    const { result } = renderHook(() => useEditAppliedEvaluation(), {
      wrapper,
    });

    await result.current.mutateAsync(vars);
    const cached = client.getQueryData(environmentRunTestKey("rt-1"));
    expect(cached.id).toBe("rt-1");
    expect(cached.simulate_eval_configs_detail).toEqual([
      UPDATED,
      RAW.simulate_eval_configs_detail[1],
    ]);
  });

  it("writes nothing when the run test isn't cached", async () => {
    updateAppliedEvaluation.mockResolvedValue(UPDATED);
    const { client, wrapper } = makeWrapper();
    const { result } = renderHook(() => useEditAppliedEvaluation(), {
      wrapper,
    });

    await result.current.mutateAsync(vars);
    expect(client.getQueryData(environmentRunTestKey("rt-1"))).toBeUndefined();
  });

  it("refreshes the environment detail and every run test's eval list", async () => {
    updateAppliedEvaluation.mockResolvedValue(UPDATED);
    const { client, wrapper } = makeWrapper();
    const invalidateSpy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useEditAppliedEvaluation(), {
      wrapper,
    });

    await result.current.mutateAsync(vars);
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: harnessEnvironmentKey("env-1"),
    });
    // A run page and the picker can each hold a run test's list.
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: [...SIMULATE_ENVIRONMENTS_KEY, "run-test"],
    });
  });

  it("refreshes every run verdict once the edit is saved", async () => {
    updateAppliedEvaluation.mockResolvedValue(UPDATED);
    const { client, wrapper } = makeWrapper();
    seedRunVerdicts(client);
    const { result } = renderHook(() => useEditAppliedEvaluation(), {
      wrapper,
    });

    await result.current.mutateAsync(vars);
    expectRunVerdictsInvalidated(client, true);
  });

  it("refreshes run verdicts for a row that is gone, not for a refused edit", async () => {
    const { client, wrapper } = makeWrapper();
    seedRunVerdicts(client);
    const { result } = renderHook(() => useEditAppliedEvaluation(), {
      wrapper,
    });

    updateAppliedEvaluation.mockRejectedValueOnce({ statusCode: 400 });
    await expect(result.current.mutateAsync(vars)).rejects.toBeTruthy();
    expectRunVerdictsInvalidated(client, false);

    updateAppliedEvaluation.mockRejectedValueOnce({ statusCode: 404 });
    await expect(result.current.mutateAsync(vars)).rejects.toBeTruthy();
    expectRunVerdictsInvalidated(client, true);
  });

  it("marks its errors as handled by the caller", () => {
    const { client, wrapper } = makeWrapper();
    renderHook(() => useEditAppliedEvaluation(), { wrapper });
    // The drawer shows the refusal itself; the global toast must stay quiet.
    const { result } = renderHook(() => useEditAppliedEvaluation(), {
      wrapper,
    });
    result.current.mutate(vars);
    expect(
      client.getMutationCache().getAll().at(-1).options.meta,
    ).toEqual({ errorHandled: true });
  });

  it("re-reads both lists when the edit fails, so a row gone elsewhere drops out", async () => {
    updateAppliedEvaluation.mockRejectedValue({
      statusCode: 404,
      detail: "Evaluation not found",
    });
    const { client, wrapper } = makeWrapper();
    const invalidateSpy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useEditAppliedEvaluation(), {
      wrapper,
    });

    await expect(result.current.mutateAsync(vars)).rejects.toBeTruthy();
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: [...SIMULATE_ENVIRONMENTS_KEY, "run-test"],
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: harnessEnvironmentKey("env-1"),
    });
  });

  it("leaves the cached list alone when the edit is refused", async () => {
    updateAppliedEvaluation.mockRejectedValue({
      statusCode: 400,
      detail: "Nothing to change",
    });
    const { client, wrapper } = makeWrapper();
    client.setQueryData(environmentRunTestKey("rt-1"), RAW);
    const { result } = renderHook(() => useEditAppliedEvaluation(), {
      wrapper,
    });

    await expect(result.current.mutateAsync(vars)).rejects.toBeTruthy();
    expect(client.getQueryData(environmentRunTestKey("rt-1"))).toBe(RAW);
  });
});

describe("useAddSuggestedEvaluation", () => {
  beforeEach(() => vi.clearAllMocks());

  const vars = { id: "env-1", name: "resolution", required: true };

  it("refreshes every run verdict once the evaluation is added", async () => {
    addSuggestedEvaluation.mockResolvedValue({
      id: "env-1",
      overview: { run: { run_test_id: "rt-1" } },
    });
    const { client, wrapper } = makeWrapper();
    seedRunVerdicts(client);
    const { result } = renderHook(() => useAddSuggestedEvaluation(), {
      wrapper,
    });

    await result.current.mutateAsync(vars);
    expectRunVerdictsInvalidated(client, true);
  });

  it("leaves run verdicts cached when the add is refused", async () => {
    addSuggestedEvaluation.mockRejectedValue({ statusCode: 409 });
    const { client, wrapper } = makeWrapper();
    seedRunVerdicts(client);
    const { result } = renderHook(() => useAddSuggestedEvaluation(), {
      wrapper,
    });

    await expect(result.current.mutateAsync(vars)).rejects.toBeTruthy();
    expectRunVerdictsInvalidated(client, false);
  });
});
