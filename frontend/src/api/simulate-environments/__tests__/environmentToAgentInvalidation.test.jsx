import { describe, it, expect, vi, beforeEach } from "vitest";
import PropTypes from "prop-types";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("src/api/harness/harness", () => ({
  createHarnessJob: vi.fn(),
  cancelHarnessJob: vi.fn(),
  harnessIdempotencyKey: () => "idem-xtab",
  uploadHarnessSecretFile: vi.fn(),
}));

vi.mock("src/api/simulate-environments/harnessEnvironments", () => ({
  listHarnessEnvironments: vi.fn(),
  deleteHarnessEnvironment: vi.fn(),
  renameHarnessEnvironment: vi.fn(),
  updateHarnessEnvironmentEgressDomains: vi.fn(),
  addSuggestedEvaluation: vi.fn(),
  deleteAppliedEvaluation: vi.fn(),
  setEvaluationRequirement: vi.fn(),
  updateAppliedEvaluation: vi.fn(),
  addRunEvaluation: vi.fn(),
}));

vi.mock("src/api/simulate-environments/scenarios", () => ({
  listScenarios: vi.fn(),
  scenarioFromApi: (row) => row,
  amendScenarios: vi.fn(),
  scenarioCoverage: vi.fn(),
  validateScenarios: vi.fn(),
  getScenarioValidation: vi.fn(),
  getRunningScenarioValidation: vi.fn(),
  archiveScenario: vi.fn(),
  bulkArchiveScenarios: vi.fn(),
  restoreScenario: vi.fn(),
  getSourceChanges: vi.fn(),
}));

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

const axios = (await import("src/utils/axios")).default;
const { createHarnessJob, cancelHarnessJob } = await import(
  "src/api/harness/harness"
);
const {
  deleteHarnessEnvironment,
  renameHarnessEnvironment,
  deleteAppliedEvaluation,
  setEvaluationRequirement,
} = await import("src/api/simulate-environments/harnessEnvironments");
const { amendScenarios, archiveScenario, bulkArchiveScenarios } = await import(
  "src/api/simulate-environments/scenarios"
);
const {
  useDeleteEnvironment,
  useRenameEnvironment,
  useRemoveAppliedEvaluation,
  useBuildEnvironment,
  useSetEvaluationRequirement,
  myEnvironmentsListKey,
  environmentRunTestKey,
} = await import("src/api/simulate-environments/environments");
const { useRetryBuild } = await import(
  "src/api/simulate-environments/retryBuild"
);
const { useCancelHarnessJob } = await import(
  "src/api/simulate-environments/cancelBuild"
);
const { refreshAfterRunStart } = await import(
  "src/api/simulate-environments/runs"
);
const {
  useMoveDefault,
  useDiscardAgentVersion,
  useCreateAgentVersion,
  useSaveDrafts,
  useLockVersion,
  useUnlockVersion,
} = await import("src/api/simulate-environments/versions");
const {
  useAmendScenarios,
  useArchiveScenario,
  useBulkArchiveScenarios,
} = await import("src/api/simulate-environments/scenariosHooks");
const {
  useApproveDesign,
  useDiscardDesign,
  useRemoveDesignSource,
  useRetryDesignSources,
} = await import("src/api/simulate-environments/designReview");
const { designEditsKey, useApproveDesignWithEdits } = await import(
  "src/api/simulate-environments/designEdits"
);
const { useCreateRunGroup } = await import(
  "src/api/simulate-environments/runGroups"
);
const { useRerunCallsInRun, useRerunEvalsInRun, useResumeRun } = await import(
  "src/api/simulate-environments/rerunScenarios"
);
const { LIVE_VIEW_FIXTURES } = await import(
  "src/api/simulate-environments/__mocks__/liveView"
);
const { harnessEnvironmentKey } = await import(
  "src/api/simulate-environments/environment"
);
const { harnessJobKeys } = await import(
  "src/api/simulate-environments/harnessJobKeys"
);
const { agentKeys } = await import("src/api/agents/agentKeys");

const makeWrapper = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const Wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  Wrapper.propTypes = { children: PropTypes.node };
  return { client, Wrapper };
};

const seedCaches = (client, keys) => {
  keys.forEach((key) => client.setQueryData(key, { seeded: true }));
};

const expectInvalidated = (client, keys) => {
  keys.forEach((key) =>
    expect(client.getQueryState(key)?.isInvalidated).toBe(true),
  );
};

describe("Environment Tab mutations -> Agent Tab cache invalidation", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("useDeleteEnvironment removes deleted env/job caches and invalidates agent caches", async () => {
    deleteHarnessEnvironment.mockResolvedValue(undefined);
    const { client, Wrapper } = makeWrapper();
    const envKey = harnessEnvironmentKey("env-1");
    const jobKey = harnessJobKeys.detail("env-1");
    const otherEnvKey = harnessEnvironmentKey("env-2");
    const agentCacheKeys = [
      agentKeys.connected,
      agentKeys.detail("agent-1"),
      agentKeys.environments("agent-1"),
      agentKeys.runs("agent-1"),
      agentKeys.versionList("agent-1"),
      [...myEnvironmentsListKey(), { page: 1, limit: 25 }],
    ];
    seedCaches(client, [envKey, jobKey, otherEnvKey, ...agentCacheKeys]);

    const { result } = renderHook(() => useDeleteEnvironment(), {
      wrapper: Wrapper,
    });
    await result.current.mutateAsync("env-1");

    expect(client.getQueryData(envKey)).toBeUndefined();
    expect(client.getQueryData(jobKey)).toBeUndefined();
    expect(client.getQueryData(otherEnvKey)).toEqual({ seeded: true });
    expectInvalidated(client, agentCacheKeys);
  });

  it("useRenameEnvironment invalidates agent environments, runs, and detail", async () => {
    renameHarnessEnvironment.mockResolvedValue({
      id: "env-1",
      overview: { name: "Renamed" },
    });
    const { client, Wrapper } = makeWrapper();
    const keys = [
      agentKeys.environments("agent-1"),
      agentKeys.runs("agent-1"),
      agentKeys.detail("agent-1"),
      [...myEnvironmentsListKey(), { page: 1, limit: 25 }],
    ];
    seedCaches(client, keys);

    const { result } = renderHook(() => useRenameEnvironment(), {
      wrapper: Wrapper,
    });
    await result.current.mutateAsync({ id: "env-1", name: "Renamed" });

    expectInvalidated(client, keys);
  });

  it("useBuildEnvironment invalidates connected agents, detail, and agent environments", async () => {
    createHarnessJob.mockResolvedValue({ job: { job_id: "env-new" } });
    const { client, Wrapper } = makeWrapper();
    const keys = [
      agentKeys.connected,
      agentKeys.detail("agent-1"),
      agentKeys.environments("agent-1"),
      [...myEnvironmentsListKey(), { page: 1, limit: 25 }],
    ];
    seedCaches(client, keys);

    const { result } = renderHook(() => useBuildEnvironment(), {
      wrapper: Wrapper,
    });
    await result.current.mutateAsync({
      draft: {
        kind: "repo",
        value: "acme/agent",
      },
    });

    expectInvalidated(client, keys);
  });

  it("useSetEvaluationRequirement invalidates run-test, environments list, and agent runs/environments", async () => {
    setEvaluationRequirement.mockResolvedValue({ id: "env-1" });
    const { client, Wrapper } = makeWrapper();
    const keys = [
      environmentRunTestKey("rt-1"),
      [...myEnvironmentsListKey(), { page: 1, limit: 25 }],
      agentKeys.runs("agent-1"),
      agentKeys.environments("agent-1"),
    ];
    seedCaches(client, keys);

    const { result } = renderHook(() => useSetEvaluationRequirement(), {
      wrapper: Wrapper,
    });
    await result.current.mutateAsync({
      id: "env-1",
      evalConfigId: "eval-1",
      required: true,
    });

    expectInvalidated(client, keys);
  });

  it("useRemoveAppliedEvaluation invalidates agent runs/environments on success and 404, not on 409 refusal", async () => {
    const { client, Wrapper } = makeWrapper();
    const gatedKeys = [
      [...myEnvironmentsListKey(), { page: 1, limit: 25 }],
      agentKeys.runs("agent-1"),
      agentKeys.environments("agent-1"),
    ];
    seedCaches(client, [
      harnessEnvironmentKey("env-1"),
      environmentRunTestKey("rt-1"),
      ...gatedKeys,
    ]);

    deleteAppliedEvaluation.mockRejectedValueOnce({
      statusCode: 409,
      detail: "Still building",
    });
    const { result } = renderHook(() => useRemoveAppliedEvaluation(), {
      wrapper: Wrapper,
    });
    await expect(
      result.current.mutateAsync({ id: "env-1", evalConfigId: "eval-1" }),
    ).rejects.toBeTruthy();

    expect(
      client.getQueryState(harnessEnvironmentKey("env-1"))?.isInvalidated,
    ).toBe(true);
    gatedKeys.forEach((key) =>
      expect(client.getQueryState(key)?.isInvalidated).toBe(false),
    );

    deleteAppliedEvaluation.mockRejectedValueOnce({
      statusCode: 404,
      detail: "Already removed",
    });
    await expect(
      result.current.mutateAsync({ id: "env-1", evalConfigId: "eval-1" }),
    ).rejects.toBeTruthy();

    expectInvalidated(client, gatedKeys);
  });

  it("useRetryBuild and useCancelHarnessJob invalidate agent environments, detail, and connected agents", async () => {
    axios.post.mockResolvedValue({ data: { queued: true } });
    cancelHarnessJob.mockResolvedValue({ status: { stage: "canceled" } });

    const retryEnv = makeWrapper();
    const retryKeys = [
      agentKeys.environments("agent-1"),
      agentKeys.detail("agent-1"),
      agentKeys.connected,
    ];
    seedCaches(retryEnv.client, retryKeys);
    const retryHook = renderHook(() => useRetryBuild("env-1"), {
      wrapper: retryEnv.Wrapper,
    });
    retryHook.result.current.mutate();
    await waitFor(() => expect(retryHook.result.current.isSuccess).toBe(true));
    expectInvalidated(retryEnv.client, retryKeys);

    const cancelEnv = makeWrapper();
    seedCaches(cancelEnv.client, retryKeys);
    const cancelHook = renderHook(() => useCancelHarnessJob("env-1"), {
      wrapper: cancelEnv.Wrapper,
    });
    cancelHook.result.current.mutate("stop");
    await waitFor(() => expect(cancelHook.result.current.isSuccess).toBe(true));
    expectInvalidated(cancelEnv.client, retryKeys);
  });

  it("refreshAfterRunStart invalidates my environments list and agent runs, environments, and detail", () => {
    const { client } = makeWrapper();
    const keys = [
      ["run-test-executions", "rt-1", 0, 10, null],
      harnessEnvironmentKey("env-1"),
      [...myEnvironmentsListKey(), { page: 1, limit: 25 }],
      agentKeys.runs("agent-1"),
      agentKeys.environments("agent-1"),
      agentKeys.detail("agent-1"),
    ];
    seedCaches(client, keys);

    refreshAfterRunStart(client, "env-1", "rt-1");

    expectInvalidated(client, keys);
  });

  it("versions mutations invalidate agent version, detail, environments, and my environments list caches", async () => {
    axios.post.mockResolvedValue({
      data: { agent: [], environment: [], suite: [], versions: { agent: [] } },
    });

    const moveCtx = makeWrapper();
    const moveKeys = [
      [...myEnvironmentsListKey(), { page: 1, limit: 25 }],
      agentKeys.environments("agent-1"),
      agentKeys.detail("agent-1"),
      agentKeys.versionList("agent-1"),
      agentKeys.version("agent-1", "v1"),
    ];
    seedCaches(moveCtx.client, moveKeys);
    const moveHook = renderHook(() => useMoveDefault("env-1"), {
      wrapper: moveCtx.Wrapper,
    });
    await moveHook.result.current.mutateAsync({
      piece: "agent",
      versionId: "v2",
      expectedDefaultId: "v1",
    });
    expectInvalidated(moveCtx.client, moveKeys);

    const discardCtx = makeWrapper();
    const versionKeys = [
      agentKeys.detail("agent-1"),
      agentKeys.environments("agent-1"),
      agentKeys.versionList("agent-1"),
      agentKeys.version("agent-1", "v2"),
      agentKeys.buildPreflight("agent-1", "v2"),
    ];
    seedCaches(discardCtx.client, versionKeys);
    const discardHook = renderHook(() => useDiscardAgentVersion("env-1"), {
      wrapper: discardCtx.Wrapper,
    });
    await discardHook.result.current.mutateAsync({ versionId: "v2" });
    expectInvalidated(discardCtx.client, versionKeys);

    const createCtx = makeWrapper();
    const createKeys = [
      ...versionKeys,
      agentKeys.connected,
      [...myEnvironmentsListKey(), { page: 1, limit: 25 }],
    ];
    seedCaches(createCtx.client, createKeys);
    const createHook = renderHook(() => useCreateAgentVersion("env-1"), {
      wrapper: createCtx.Wrapper,
    });
    await createHook.result.current.mutateAsync({ prompt: "updated" });
    expectInvalidated(createCtx.client, createKeys);

    const draftCtx = makeWrapper();
    const draftKeys = [
      [...myEnvironmentsListKey(), { page: 1, limit: 25 }],
      agentKeys.environments("agent-1"),
      agentKeys.detail("agent-1"),
    ];
    seedCaches(draftCtx.client, draftKeys);
    const draftHook = renderHook(() => useSaveDrafts("env-1"), {
      wrapper: draftCtx.Wrapper,
    });
    await draftHook.result.current.mutateAsync({
      drafts: [{ piece: "suite", parentId: "s1", revision: 1 }],
    });
    expectInvalidated(draftCtx.client, draftKeys);
  });

  it("scenario amend and archive mutations invalidate my environments list and agent detail/environments", async () => {
    amendScenarios.mockResolvedValue({ ok: true });
    archiveScenario.mockResolvedValue({ live: true });
    bulkArchiveScenarios.mockResolvedValue({ archived: 2 });

    const keys = [
      [...myEnvironmentsListKey(), { page: 1, limit: 25 }],
      agentKeys.detail("agent-1"),
      agentKeys.environments("agent-1"),
    ];

    const amendCtx = makeWrapper();
    seedCaches(amendCtx.client, keys);
    const amendHook = renderHook(() => useAmendScenarios("env-1"), {
      wrapper: amendCtx.Wrapper,
    });
    await amendHook.result.current.mutateAsync({ operations: [] });
    expectInvalidated(amendCtx.client, keys);

    const archiveCtx = makeWrapper();
    seedCaches(archiveCtx.client, keys);
    const archiveHook = renderHook(() => useArchiveScenario("env-1"), {
      wrapper: archiveCtx.Wrapper,
    });
    await archiveHook.result.current.mutateAsync({ key: "sc-1" });
    expectInvalidated(archiveCtx.client, keys);

    const bulkCtx = makeWrapper();
    seedCaches(bulkCtx.client, keys);
    const bulkHook = renderHook(() => useBulkArchiveScenarios("env-1"), {
      wrapper: bulkCtx.Wrapper,
    });
    await bulkHook.result.current.mutateAsync({ scenarioKeys: ["sc-1", "sc-2"] });
    expectInvalidated(bulkCtx.client, keys);
  });

  it("approving a design invalidates my environments list and agent environments and detail", async () => {
    axios.post.mockResolvedValue({ data: { status: "approved" } });
    const { client, Wrapper } = makeWrapper();
    const keys = [
      [...myEnvironmentsListKey(), { page: 1, limit: 25 }],
      agentKeys.environments("agent-1"),
      agentKeys.detail("agent-1"),
    ];
    seedCaches(client, keys);

    const { result } = renderHook(() => useApproveDesign("env-1"), {
      wrapper: Wrapper,
    });
    await result.current.mutateAsync("a".repeat(64));

    expectInvalidated(client, keys);
  });

  it("approving a design with edits keeps the returned edits and invalidates the environment, job, and agent caches", async () => {
    const approved = {
      environment_id: "env-1",
      status: "approved",
      accepted: false,
      question_id: "question-1",
      proposal_digest: "digest-1",
      max_rule_chars: 500,
      edits: [],
      revision: "b".repeat(64),
      approved_at: "2026-12-29T06:00:00Z",
      refused: null,
    };
    axios.post.mockResolvedValue({ data: approved });
    const { client, Wrapper } = makeWrapper();
    const keys = [
      harnessEnvironmentKey("env-1"),
      harnessJobKeys.detail("env-1"),
      [...myEnvironmentsListKey(), { page: 1, limit: 25 }],
      agentKeys.environments("agent-1"),
      agentKeys.detail("agent-1"),
    ];
    seedCaches(client, keys);

    const { result } = renderHook(
      () => useApproveDesignWithEdits("env-1", "question-1"),
      { wrapper: Wrapper },
    );
    await result.current.mutateAsync("a".repeat(64));

    const editsKey = designEditsKey("env-1", "question-1");
    expect(client.getQueryData(editsKey)).toEqual(approved);
    expect(client.getQueryState(editsKey).isInvalidated).toBe(false);
    expectInvalidated(client, keys);
  });

  it.each([
    ["retrying", () => useRetryDesignSources("env-1"), undefined],
    ["removing", () => useRemoveDesignSource("env-1"), "source-1"],
  ])(
    "%s a design source invalidates my environments list and agent environments and detail",
    async (_action, hook, variables) => {
      axios.post.mockResolvedValue({ data: { source_review_id: "review-1" } });
      const { client, Wrapper } = makeWrapper();
      const keys = [
        [...myEnvironmentsListKey(), { page: 1, limit: 25 }],
        agentKeys.environments("agent-1"),
        agentKeys.detail("agent-1"),
      ];
      seedCaches(client, keys);

      const { result } = renderHook(hook, { wrapper: Wrapper });
      await result.current.mutateAsync(variables);

      expectInvalidated(client, keys);
    },
  );

  it("discarding a design removes the environment and job caches and invalidates agent caches", async () => {
    axios.post.mockResolvedValue({ data: { status: "discarded" } });
    const { client, Wrapper } = makeWrapper();
    const envKey = harnessEnvironmentKey("env-1");
    const jobKey = harnessJobKeys.detail("env-1");
    const keys = [
      [...myEnvironmentsListKey(), { page: 1, limit: 25 }],
      agentKeys.connected,
      agentKeys.detail("agent-1"),
      agentKeys.environments("agent-1"),
      agentKeys.runs("agent-1"),
      agentKeys.versionList("agent-1"),
    ];
    seedCaches(client, [envKey, jobKey, ...keys]);

    const { result } = renderHook(() => useDiscardDesign("env-1"), {
      wrapper: Wrapper,
    });
    await result.current.mutateAsync();

    expect(client.getQueryData(envKey)).toBeUndefined();
    expect(client.getQueryData(jobKey)).toBeUndefined();
    expectInvalidated(client, keys);
  });

  it.each([
    [
      "launching in more environments",
      () => useCreateRunGroup(),
      { payload: LIVE_VIEW_FIXTURES.runGroupCreateRequest },
      LIVE_VIEW_FIXTURES.runGroupCreateResponse,
    ],
    [
      "resuming a run",
      () => useResumeRun("exec-1"),
      undefined,
      { success_count: 1 },
    ],
    [
      "re-running calls",
      () => useRerunCallsInRun("exec-1"),
      ["call-1"],
      { success_count: 1 },
    ],
    [
      "re-running evals",
      () => useRerunEvalsInRun("exec-1"),
      ["call-1"],
      { success_count: 1 },
    ],
  ])(
    "%s invalidates my environments list and agent runs, environments, and detail",
    async (_action, hook, variables, data) => {
      axios.post.mockResolvedValue({ data });
      const { client, Wrapper } = makeWrapper();
      const keys = [
        [...myEnvironmentsListKey(), { page: 1, limit: 25 }],
        [...agentKeys.runs("agent-1"), 5],
        agentKeys.environments("agent-1"),
        agentKeys.detail("agent-1"),
      ];
      seedCaches(client, keys);

      const { result } = renderHook(hook, { wrapper: Wrapper });
      await result.current.mutateAsync(variables);

      expectInvalidated(client, keys);
    },
  );

  it.each([
    [
      "locking",
      () => useLockVersion("env-1"),
      { environmentVersionId: "e2", suiteVersionId: "s3" },
    ],
    ["unlocking", () => useUnlockVersion("env-1"), { lockedVersionId: "l1" }],
  ])(
    "%s a version invalidates my environments list and agent environments",
    async (_action, hook, variables) => {
      axios.post.mockResolvedValue({
        data: { environment: [], suite: [], agent: [], locked_versions: [] },
      });
      const { client, Wrapper } = makeWrapper();
      const keys = [
        [...myEnvironmentsListKey(), { page: 1, limit: 25 }],
        agentKeys.environments("agent-1"),
      ];
      seedCaches(client, keys);

      const { result } = renderHook(hook, { wrapper: Wrapper });
      await result.current.mutateAsync(variables);

      expectInvalidated(client, keys);
    },
  );
});
