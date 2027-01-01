import { describe, it, expect, vi, beforeEach } from "vitest";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import * as epoch from "src/hooks/useEpochSocket";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));
// Save keys are counted so a test can tell a reused key from a fresh one.
let keyCount = 0;
vi.mock("src/api/harness/harness", async (importOriginal) => ({
  ...(await importOriginal()),
  harnessIdempotencyKey: vi.fn(() => {
    keyCount += 1;
    return `key-${keyCount}`;
  }),
}));

const { default: axios } = await import("src/utils/axios");
const {
  useEnvironmentVersions,
  useLockPreview,
  useLockVersion,
  useUnlockVersion,
  lockPreviewKey,
  useVersionDiff,
  useSuiteMembers,
  getSuiteMembersPage,
  useRunPlan,
  useMoveDefault,
  useDiscardAgentVersion,
  useRetryAgentVersion,
  useChangeCredentials,
  useCreateAgentVersion,
  useRefreshWhenChecked,
  useNudges,
  useAnswerNudge,
  useStopNudge,
  useDrafts,
  useDecideChanges,
  useSaveDrafts,
  useSaveCandidates,
  useValidateDrafts,
  useDiscardDraft,
  useEditActor,
  useHandEdit,
  useUndoHandEdit,
  draftFromApi,
  useSetFileRole,
  useActorCheck,
  checkActor,
  actorsKey,
  draftsKey,
  toDrafts,
  nudgesKey,
  nudgeFromApi,
  toNudges,
  canMakeDefault,
  isReadinessNotApplicable,
  lockFromApi,
  lockedVersionFromApi,
  runPlanKey,
  environmentVersionsKey,
  versionDiffKey,
  suiteMembersKey,
  toVersions,
  versionFromApi,
  isVersioningDisabled,
  isStuck,
  movingAgent,
  refreshDrafts,
  draftReviewKey,
  currentLockedVersion,
} = await import("../versions");
const { harnessEnvironmentKey, harnessJobQuery } = await import(
  "../environment"
);
const { myEnvironmentsListKey } = await import("../environments");
const { agentKeys } = await import("src/api/agents/agentKeys");
const { harnessScenariosListKey, useHarnessScenarios } = await import(
  "../scenariosHooks"
);
const { sourceSummaryKey } = await import("../sourceImports");
const { useNudgeActions } = await import("../nudgeActions");
const { evidenceImportsKey } = await import("../evidenceImports");
const { INTERACTIVE_REQUEST_TIMEOUT_MS } = await import(
  "src/config/runtime_limits"
);

let client;
const wrapper = ({ children }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);
wrapper.propTypes = { children: PropTypes.node };

const RESPONSE = {
  agent: [
    {
      id: "a1",
      label: "v4",
      status: "active",
      is_default: true,
      created_at: "2026-10-15T10:00:00Z",
    },
  ],
  environment: [
    {
      id: "e2",
      label: "v2",
      name: "Refunds 14 days",
      status: "active",
      is_default: true,
      created_by: { id: "u1", name: "Asha" },
      origin: "chat",
      summary: "1 tool added",
      parent_id: "e1",
      derived_from_agent_version_id: "a1",
    },
    {
      id: "e1",
      label: "v1",
      status: "active",
      is_default: false,
      origin: "backfill",
    },
  ],
  suite: [
    {
      id: "s3",
      label: "v3",
      status: "draft",
      is_default: true,
      scenario_count: 12,
    },
  ],
};

beforeEach(() => {
  // The hooks bring their own retry rule; no delay keeps retries fast here.
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, retryDelay: 0 } },
  });
  axios.get.mockReset();
  axios.post.mockReset();
  axios.delete.mockReset();
  keyCount = 0;
});

describe("versionFromApi / toVersions", () => {
  it("maps the wire shape to camelCase", () => {
    expect(versionFromApi(RESPONSE.environment[0])).toEqual({
      id: "e2",
      label: "v2",
      name: "Refunds 14 days",
      status: "active",
      candidateState: null,
      isDefault: true,
      createdAt: null,
      createdBy: "Asha",
      origin: "chat",
      summary: "1 tool added",
      hash: null,
      parentId: "e1",
      derivedFromAgentVersionId: "a1",
      scenarioCount: null,
      source: null,
      sourceKind: null,
      bundleDigest: null,
      builtAt: null,
      prompt: null,
      preflightStatus: null,
      preflightReport: null,
      preflightedAt: null,
      checkStartedAt: null,
      credentialNames: null,
      requiredVariableNames: null,
      activationOutcome: null,
      requestedHere: false,
      pickable: null,
      discardable: false,
      savedWithoutCheck: false,
    });
  });

  it("maps an agent version's check, credential names and activation", () => {
    const report = {
      checks: [
        {
          id: "credentials_present",
          label: "Target credentials",
          status: "failed",
          missing: ["API_KEY"],
        },
      ],
      missing: ["API_KEY"],
      invalid: [],
      error: null,
    };
    expect(
      versionFromApi({
        id: "a2",
        status: "draft",
        preflight_status: "failed",
        preflight_report: report,
        preflighted_at: "2026-10-16T10:00:00Z",
        check_started_at: "2026-10-16T10:05:00Z",
        credential_names: ["API_KEY", "REGION"],
        required_variable_names: ["API_KEY"],
        activation_outcome: "environment_busy",
        requested_here: true,
        pickable: false,
      }),
    ).toMatchObject({
      preflightStatus: "failed",
      preflightReport: report,
      preflightedAt: "2026-10-16T10:00:00Z",
      checkStartedAt: "2026-10-16T10:05:00Z",
      credentialNames: ["API_KEY", "REGION"],
      requiredVariableNames: ["API_KEY"],
      activationOutcome: "environment_busy",
      requestedHere: true,
      pickable: false,
    });
    expect(versionFromApi({ id: "a3", pickable: true }).pickable).toBe(true);
    expect(versionFromApi({ id: "a3", discardable: true }).discardable).toBe(
      true,
    );
  });

  it("finds each piece's default and tells an empty history apart", () => {
    const versions = toVersions(RESPONSE);
    expect(versions.defaults.environment.label).toBe("v2");
    expect(versions.defaults.agent.label).toBe("v4");
    expect(versions.defaults.suite.scenarioCount).toBe(12);
    expect(versions.empty).toBe(false);

    const none = toVersions({ agent: [], environment: [], suite: [] });
    expect(none.empty).toBe(true);
    expect(none.defaults.environment).toBeNull();
    expect(toVersions(undefined).empty).toBe(true);
  });
});

describe("currentLockedVersion", () => {
  const lockedVersion = (overrides) => ({
    id: "r1",
    environmentVersionId: "e2",
    suiteVersionId: "s3",
    unlockedAt: null,
    ...overrides,
  });

  it("finds the pair's locked version, never an unlocked one", () => {
    const unlocked = lockedVersion({
      id: "r0",
      unlockedAt: "2026-11-01T09:00:00Z",
    });
    const locked = lockedVersion();
    expect(currentLockedVersion([unlocked, locked], "e2", "s3")).toBe(locked);
    expect(currentLockedVersion([unlocked], "e2", "s3")).toBeNull();
    expect(currentLockedVersion([locked], "e1", "s3")).toBeNull();
    expect(currentLockedVersion(undefined, "e2", "s3")).toBeNull();
  });
});

describe("useEnvironmentVersions", () => {
  it("reads the environment's versions under its own key", async () => {
    axios.get.mockResolvedValue({ data: RESPONSE });
    const { result } = renderHook(() => useEnvironmentVersions("env-1"), {
      wrapper,
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/versions/",
      { signal: expect.any(AbortSignal) },
    );
    expect(result.current.data.environment.map((v) => v.label)).toEqual([
      "v2",
      "v1",
    ]);
    expect(client.getQueryData(environmentVersionsKey("env-1"))).toEqual(
      RESPONSE,
    );
    expect(environmentVersionsKey("env-1")).toEqual([
      "harness-env-versions",
      "env-1",
    ]);
  });

  it("asks nothing while versioning is off or without an id", () => {
    renderHook(() => useEnvironmentVersions("env-1", { enabled: false }), {
      wrapper,
    });
    renderHook(() => useEnvironmentVersions(undefined), { wrapper });
    expect(axios.get).not.toHaveBeenCalled();
  });
});

describe("useLockPreview", () => {
  const PREVIEW = {
    environment_version_id: "e2",
    suite_version_id: "s3",
    proved: false,
    can_lock: true,
    refusal: null,
    train: 14,
    test: 6,
    test_target: 6,
  };
  // A read of the preview, cached and fresh, to see which actions mark it stale.
  const cachedPreview = () => {
    client.setQueryData(lockPreviewKey("env-1"), PREVIEW);
    return () => client.getQueryState(lockPreviewKey("env-1")).isInvalidated;
  };

  it("reads the preview from lock-preview, under the versions", async () => {
    axios.get.mockResolvedValue({ data: PREVIEW });
    const { result } = renderHook(() => useLockPreview("env-1"), { wrapper });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/versions/lock-preview/",
      { signal: expect.any(AbortSignal) },
    );
    expect(result.current.data).toEqual({
      environmentVersionId: "e2",
      suiteVersionId: "s3",
      proved: false,
      referenceStatus: null,
      canLock: true,
      refusal: null,
      train: 14,
      test: 6,
      testTarget: 6,
      // Authored: no ready release's split applies.
      readyRelease: null,
      comparableWithReady: null,
    });
    expect(lockPreviewKey("env-1")).toEqual([
      ...environmentVersionsKey("env-1"),
      "lock-preview",
    ]);
  });

  it("asks nothing while versioning is off or without an id", () => {
    renderHook(() => useLockPreview("env-1", { enabled: false }), { wrapper });
    renderHook(() => useLockPreview(undefined), { wrapper });
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("leaves the preview out of the versions", () => {
    expect(toVersions({ ...RESPONSE, lock: PREVIEW })).not.toHaveProperty(
      "lock",
    );
  });

  it.each([
    [
      "a lock",
      () => useLockVersion("env-1"),
      { environmentVersionId: "e2", suiteVersionId: "s3" },
    ],
    ["an unlock", () => useUnlockVersion("env-1"), { lockedVersionId: "l1" }],
  ])(
    "%s seeds the versions and asks for the preview again",
    async (_action, hook, variables) => {
      axios.post.mockResolvedValue({ data: RESPONSE });
      const stale = cachedPreview();
      const { result } = renderHook(hook, { wrapper });

      await act(() => result.current.mutateAsync(variables));

      expect(client.getQueryData(environmentVersionsKey("env-1"))).toEqual(
        RESPONSE,
      );
      expect(stale()).toBe(true);
    },
  );

  it("a default move asks for the preview again", async () => {
    axios.post.mockResolvedValue({ data: RESPONSE });
    const stale = cachedPreview();
    const { result } = renderHook(() => useMoveDefault("env-1"), { wrapper });

    await act(() =>
      result.current.mutateAsync({
        piece: "suite",
        versionId: "s1",
        expectedDefaultId: "s3",
      }),
    );

    expect(stale()).toBe(true);
  });

  it("a draft save asks for the preview again", async () => {
    axios.post.mockResolvedValue({ data: { saved: {}, versions: RESPONSE } });
    const stale = cachedPreview();
    const { result } = renderHook(() => useSaveDrafts("env-1"), { wrapper });

    await act(() =>
      result.current.mutateAsync({
        drafts: [{ piece: "suite", parentId: "s3" }],
      }),
    );

    expect(stale()).toBe(true);
  });

  it("a refused lock asks for the preview again, for the current reason", async () => {
    axios.post.mockRejectedValue({
      statusCode: 409,
      error: "version_already_locked",
    });
    const stale = cachedPreview();
    const { result } = renderHook(() => useLockVersion("env-1"), { wrapper });

    await act(() =>
      result.current
        .mutateAsync({ environmentVersionId: "e2", suiteVersionId: "s3" })
        .catch(() => {}),
    );

    expect(stale()).toBe(true);
  });
});

describe("useVersionDiff", () => {
  it("reads one version's changes against its parent", async () => {
    axios.get.mockResolvedValue({
      data: { summary: "1 tool added", diff: {} },
    });
    const { result } = renderHook(
      () => useVersionDiff("env-1", "environment", "e2"),
      { wrapper },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/versions/environment/e2/diff/",
      { params: undefined, signal: expect.any(AbortSignal) },
    );
  });

  it("passes the version to compare against and keys on it", async () => {
    axios.get.mockResolvedValue({ data: { summary: "", diff: null } });
    const { result } = renderHook(
      () => useVersionDiff("env-1", "suite", "s3", "s1"),
      { wrapper },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/versions/suite/s3/diff/",
      { params: { against: "s1" }, signal: expect.any(AbortSignal) },
    );
    expect(versionDiffKey("env-1", "suite", "s3", "s1")).toEqual([
      "harness-env-versions",
      "env-1",
      "diff",
      "suite",
      "s3",
      "s1",
    ]);
  });

  it("keeps the last comparison while another one loads", async () => {
    axios.get.mockResolvedValueOnce({ data: { summary: "against s2" } });
    const { result, rerender } = renderHook(
      ({ against }) => useVersionDiff("env-1", "suite", "s3", against),
      { wrapper, initialProps: { against: "s2" } },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    axios.get.mockReturnValueOnce(new Promise(() => {}));
    rerender({ against: "s1" });
    // No empty state between the two: the old answer shows, marked as stale.
    expect(result.current.data).toEqual({ summary: "against s2" });
    expect(result.current.isPlaceholderData).toBe(true);
  });

  it("waits for a version id", () => {
    renderHook(() => useVersionDiff("env-1", "suite", undefined), { wrapper });
    expect(axios.get).not.toHaveBeenCalled();
  });
});

describe("useSuiteMembers", () => {
  it("reads a suite version's scenarios", async () => {
    const members = [
      {
        scenario_key: "refund",
        number: 1,
        name: "Refund",
        use_case: "billing",
      },
    ];
    axios.get.mockResolvedValue({ data: members });
    const { result } = renderHook(() => useSuiteMembers("env-1", "s3"), {
      wrapper,
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/versions/suite/s3/members/",
      { signal: expect.any(AbortSignal) },
    );
    expect(result.current.data).toEqual(members);
    expect(suiteMembersKey("env-1", "s3")).toEqual([
      "harness-env-versions",
      "env-1",
      "members",
      "s3",
    ]);
  });

  it("treats an odd response as no scenarios", async () => {
    axios.get.mockResolvedValue({ data: { unexpected: true } });
    const { result } = renderHook(() => useSuiteMembers("env-1", "s3"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual([]);
  });
});

describe("getSuiteMembersPage", () => {
  it("resolves a split against the picked environment and agent versions only", async () => {
    axios.get.mockResolvedValue({ data: { items: [] } });
    const picks = { agent: "a1", environment: "e1", suite: "s3" };
    const path =
      "/simulate/api/harness-environments/env-1/versions/suite/s3/members/page/";

    await getSuiteMembersPage("env-1", "s3", { split: "test", picks });
    await getSuiteMembersPage("env-1", "s3", { picks });

    expect(axios.get.mock.calls).toEqual([
      [
        path,
        {
          params: {
            limit: 50,
            split: "test",
            agent_version_id: "a1",
            environment_version_id: "e1",
          },
        },
      ],
      [path, { params: { limit: 50 } }],
    ]);
  });
});

describe("useRunPlan", () => {
  const PLAN = {
    versions: {
      agent: { id: "a1", label: "v4" },
      environment: { id: "e1", label: "v1" },
      suite: { id: "s3", label: "v3" },
    },
    warnings: [
      { code: "suite_unproved", message: "Suite v3 unproved", piece: "suite" },
    ],
    bundle_cached: false,
  };

  it("asks with only the picks that are set, keyed under the versions", async () => {
    axios.get.mockResolvedValue({ data: PLAN });
    const { result } = renderHook(
      () => useRunPlan("env-1", { environment: "e1", suite: undefined }),
      { wrapper },
    );

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/run-plan/",
      {
        params: { environment_version_id: "e1" },
        signal: expect.any(AbortSignal),
      },
    );
    expect(result.current.data).toEqual(PLAN);
    expect(runPlanKey("env-1", { environment: "e1" })).toEqual([
      "harness-env-versions",
      "env-1",
      "run-plan",
      null,
      "e1",
      null,
      null,
      null,
    ]);
    expect(
      client.getQueryData(runPlanKey("env-1", { environment: "e1" })),
    ).toEqual(PLAN);
  });

  it("asks about the chosen scenarios only, by their keys", async () => {
    axios.get.mockResolvedValue({ data: PLAN });
    const { result } = renderHook(
      () => useRunPlan("env-1", {}, { scenarioKeys: ["k1", "k2"] }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/run-plan/",
      { params: { scenario_keys: "k1,k2" }, signal: expect.any(AbortSignal) },
    );
  });

  it("asks with the trials, so the plan counts the run's calls", async () => {
    axios.get.mockResolvedValue({ data: PLAN });
    const { result } = renderHook(
      () => useRunPlan("env-1", {}, { scenarioKeys: ["k1"], trials: 3 }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/run-plan/",
      {
        params: { scenario_keys: "k1", trials: 3 },
        signal: expect.any(AbortSignal),
      },
    );
  });

  it("asks about a split, keyed apart from the whole suite", async () => {
    axios.get.mockResolvedValue({ data: PLAN });
    const { result } = renderHook(
      () => useRunPlan("env-1", {}, { split: "test" }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/run-plan/",
      { params: { split: "test" }, signal: expect.any(AbortSignal) },
    );
    expect(runPlanKey("env-1", {}, null, "test")).not.toEqual(
      runPlanKey("env-1", {}, null),
    );
  });

  it("sends trials param and keys by trials when provided", async () => {
    axios.get.mockResolvedValue({ data: { ...PLAN, conversations: 12 } });
    const { result } = renderHook(
      () => useRunPlan("env-1", {}, { trials: 3 }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/run-plan/",
      { params: { trials: 3 }, signal: expect.any(AbortSignal) },
    );
    expect(runPlanKey("env-1", {}, null, null, null, 3)).not.toEqual(
      runPlanKey("env-1", {}, null, null, null, 1),
    );
  });

  it("asks with no params for the defaults", async () => {
    axios.get.mockResolvedValue({ data: PLAN });
    const { result } = renderHook(() => useRunPlan("env-1", {}), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/run-plan/",
      { params: {}, signal: expect.any(AbortSignal) },
    );
  });

  it("asks nothing until enabled", () => {
    renderHook(() => useRunPlan("env-1", {}, { enabled: false }), {
      wrapper,
    });
    expect(axios.get).not.toHaveBeenCalled();
  });

  it.each([
    ["a refusal", { statusCode: 422, error: "version_not_runnable" }, 1],
    ["a conflict", { statusCode: 409 }, 1],
    ["a server failure", { statusCode: 500 }, 3],
    ["a network failure", { message: "Network Error" }, 3],
  ])(
    "asks again only after a server or network failure: %s",
    async (_, error, calls) => {
      axios.get.mockRejectedValue(error);
      const { result } = renderHook(() => useRunPlan("env-1", {}), { wrapper });
      await waitFor(() => expect(result.current.isError).toBe(true));
      expect(axios.get).toHaveBeenCalledTimes(calls);
    },
  );
});

describe("useMoveDefault", () => {
  const PATH =
    "/simulate/api/harness-environments/env-1/versions/environment/e1/default/";
  // The factories the followers' queries use, so a drifted literal fails here.
  const FOLLOWERS = [
    environmentVersionsKey("env-1"),
    harnessEnvironmentKey("env-1"),
    harnessJobQuery("env-1").queryKey,
    harnessScenariosListKey("env-1"),
    sourceSummaryKey("env-1"),
    myEnvironmentsListKey(),
    agentKeys.allEnvironments,
    agentKeys.details,
    agentKeys.allVersionLists,
    agentKeys.allVersionReads,
  ];
  const invalidated = (spy) => spy.mock.calls.map(([filters]) => filters);

  it("posts the default the user saw and seeds the versions with the answer", async () => {
    axios.post.mockResolvedValue({ data: RESPONSE });
    const spy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useMoveDefault("env-1"), { wrapper });

    await act(() =>
      result.current.mutateAsync({
        piece: "environment",
        versionId: "e1",
        expectedDefaultId: "e2",
      }),
    );

    expect(axios.post).toHaveBeenCalledWith(PATH, {
      expected_default_id: "e2",
    });
    expect(client.getQueryData(environmentVersionsKey("env-1"))).toEqual(
      RESPONSE,
    );
    // Prefixes, never exact: the run plan, diffs and members sit under them.
    expect(invalidated(spy)).toEqual(
      FOLLOWERS.map((queryKey) => ({ queryKey })),
    );
  });

  it("seeds the versions from an agent move that waits for its check", async () => {
    axios.post.mockResolvedValue({
      data: { versions: RESPONSE, validation: { state: "validating" } },
    });
    const { result } = renderHook(() => useMoveDefault("env-1"), { wrapper });

    await act(() =>
      result.current.mutateAsync({
        piece: "agent",
        versionId: "a2",
        expectedDefaultId: "a1",
      }),
    );

    expect(client.getQueryData(environmentVersionsKey("env-1"))).toEqual(
      RESPONSE,
    );
  });

  it("refreshes the nested queries a move makes stale", async () => {
    axios.post.mockResolvedValue({ data: RESPONSE });
    const planKey = runPlanKey("env-1", { environment: "e1" });
    client.setQueryData(planKey, { warnings: [] });
    client.setQueryData(["harness-scenarios", "env-1", { page: 0 }], {});
    const { result } = renderHook(() => useMoveDefault("env-1"), { wrapper });

    await act(() =>
      result.current.mutateAsync({
        piece: "suite",
        versionId: "s1",
        expectedDefaultId: null,
      }),
    );

    expect(client.getQueryState(planKey).isInvalidated).toBe(true);
    expect(
      client.getQueryState(["harness-scenarios", "env-1", { page: 0 }])
        .isInvalidated,
    ).toBe(true);
  });

  it("sends a null default when none was shown", async () => {
    axios.post.mockResolvedValue({ data: RESPONSE });
    const { result } = renderHook(() => useMoveDefault("env-1"), { wrapper });
    await act(() =>
      result.current.mutateAsync({ piece: "environment", versionId: "e1" }),
    );
    expect(axios.post).toHaveBeenCalledWith(PATH, {
      expected_default_id: null,
    });
  });

  it("refreshes after a conflict so the user picks from what is current", async () => {
    const conflict = {
      statusCode: 409,
      error: "version_conflict",
      message: "The default changed to v3 since you opened this; pick again",
      piece: "environment",
    };
    axios.post.mockRejectedValue(conflict);
    const spy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useMoveDefault("env-1"), { wrapper });

    await act(() =>
      result.current
        .mutateAsync({
          piece: "environment",
          versionId: "e1",
          expectedDefaultId: "e2",
        })
        .catch(() => {}),
    );

    await waitFor(() => expect(result.current.error).toEqual(conflict));
    expect(invalidated(spy)).toEqual(
      FOLLOWERS.map((queryKey) => ({ queryKey })),
    );
  });

  it("refreshes the versions when the version can no longer be picked", async () => {
    axios.post.mockRejectedValue({
      statusCode: 422,
      error: "version_not_pickable",
      message: "This version was discarded",
      piece: "environment",
    });
    const spy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useMoveDefault("env-1"), { wrapper });

    await act(() =>
      result.current
        .mutateAsync({
          piece: "environment",
          versionId: "e1",
          expectedDefaultId: "e2",
        })
        .catch(() => {}),
    );

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(invalidated(spy)).toEqual([
      { queryKey: environmentVersionsKey("env-1") },
    ]);
  });

  it.each([
    [
      "the combination isn't prepared",
      {
        statusCode: 422,
        error: "rollback_unavailable",
        message: "This combination hasn't been prepared yet",
        piece: "environment",
      },
    ],
    [
      "the environment is busy",
      {
        statusCode: 409,
        error: "environment_busy",
        message:
          "The environment is being built or extended; try again when it finishes",
      },
    ],
  ])("leaves the cache alone when %s", async (_, refusal) => {
    axios.post.mockRejectedValue(refusal);
    const spy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useMoveDefault("env-1"), { wrapper });

    await act(() =>
      result.current
        .mutateAsync({
          piece: "environment",
          versionId: "e1",
          expectedDefaultId: "e2",
        })
        .catch(() => {}),
    );

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(spy).not.toHaveBeenCalled();
  });

  it("handles its own errors, so no generic toast shows", () => {
    const { result } = renderHook(() => useMoveDefault("env-1"), { wrapper });
    act(() => {
      result.current.mutate({ piece: "environment", versionId: "e1" });
    });
    const [mutation] = client.getMutationCache().getAll();
    expect(mutation.options.meta).toEqual({ errorHandled: true });
  });
});

describe("canMakeDefault", () => {
  const version = (overrides) =>
    versionFromApi({ id: "x", status: "active", ...overrides });

  it("offers an active agent, environment or suite version that isn't the default", () => {
    expect(canMakeDefault("agent", version({ pickable: true }))).toBe(true);
    expect(canMakeDefault("environment", version())).toBe(true);
    expect(canMakeDefault("suite", version())).toBe(true);
  });

  it("offers an agent version only when the server says it can be picked", () => {
    expect(canMakeDefault("agent", version())).toBe(false);
    expect(canMakeDefault("agent", version({ pickable: false }))).toBe(false);
  });

  it("offers no roll back of a version the server says can't be picked", () => {
    // A release-backed version of an environment started from a prebuilt one.
    expect(
      canMakeDefault(
        "environment",
        version({ pickable: false, origin: "release" }),
      ),
    ).toBe(false);
    expect(
      canMakeDefault("suite", version({ pickable: false, origin: "release" })),
    ).toBe(false);
  });

  it("offers nothing for the default, a draft or a discarded one", () => {
    expect(canMakeDefault("environment", version({ is_default: true }))).toBe(
      false,
    );
    expect(canMakeDefault("environment", version({ status: "draft" }))).toBe(
      false,
    );
    expect(canMakeDefault("suite", version({ status: "discarded" }))).toBe(
      false,
    );
    expect(canMakeDefault("agent", version({ status: "draft" }))).toBe(false);
    expect(canMakeDefault("piece", version())).toBe(false);
  });
});

describe("a ready release's lock line", () => {
  it("maps the ready release and whether scores compare with it", () => {
    const ready = { id: "r-1", name: "Retail returns" };

    expect(
      lockedVersionFromApi({
        id: "lv",
        ready_release: ready,
        comparable_with_ready: false,
      }),
    ).toMatchObject({ readyRelease: ready, comparableWithReady: false });
    expect(
      lockFromApi({
        can_lock: false,
        ready_release: ready,
        comparable_with_ready: true,
      }),
    ).toMatchObject({ readyRelease: ready, comparableWithReady: true });
    expect(lockFromApi({})).toBeNull();
  });

  it("reads readiness_not_applicable as nothing to check", () => {
    expect(
      isReadinessNotApplicable({
        statusCode: 404,
        error: "readiness_not_applicable",
      }),
    ).toBe(true);
    expect(
      isReadinessNotApplicable({
        statusCode: 404,
        error: "versioning_disabled",
      }),
    ).toBe(false);
  });
});

describe("errors", () => {
  const notFound = Object.assign(new Error("not found"), { statusCode: 404 });
  const serverError = Object.assign(new Error("boom"), { statusCode: 500 });

  it("does not ask again after a 404 (versioning off or gone)", async () => {
    axios.get.mockRejectedValue(notFound);
    const { result } = renderHook(() => useEnvironmentVersions("env-1"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(axios.get).toHaveBeenCalledTimes(1);
  });

  it("retries other failures twice", async () => {
    axios.get.mockRejectedValue(serverError);
    const { result } = renderHook(
      () => useVersionDiff("env-1", "environment", "e2"),
      { wrapper },
    );
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(axios.get).toHaveBeenCalledTimes(3);
  });

  it("marks every query as handled so no generic error toast shows", async () => {
    axios.get.mockResolvedValue({ data: [] });
    renderHook(() => useEnvironmentVersions("env-1"), { wrapper });
    renderHook(() => useVersionDiff("env-1", "suite", "s3"), { wrapper });
    renderHook(() => useSuiteMembers("env-1", "s3"), { wrapper });
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(3));
    const metas = client
      .getQueryCache()
      .getAll()
      .map((query) => query.meta?.errorHandled);
    expect(metas).toEqual([true, true, true]);
  });
});

describe("isVersioningDisabled", () => {
  it("recognises the server switching versioning off", () => {
    expect(
      isVersioningDisabled({ statusCode: 404, error: "versioning_disabled" }),
    ).toBe(true);
  });

  it("does not treat any other failure as versioning off", () => {
    expect(isVersioningDisabled({ statusCode: 404 })).toBe(false);
    expect(
      isVersioningDisabled({ statusCode: 404, error: "version_not_found" }),
    ).toBe(false);
    expect(
      isVersioningDisabled({ statusCode: 500, error: "versioning_disabled" }),
    ).toBe(false);
    expect(isVersioningDisabled(undefined)).toBe(false);
    expect(isVersioningDisabled(null)).toBe(false);
  });
});

describe("agent version checks", () => {
  const agentItem = (overrides) => ({
    id: "a5",
    label: "v5",
    status: "draft",
    is_default: false,
    ...overrides,
  });
  const intervalOf = () => {
    const query = client
      .getQueryCache()
      .find({ queryKey: environmentVersionsKey("env-1"), exact: true });
    return query.options.refetchInterval(query);
  };

  const pendingHere = (overrides) =>
    agentItem({
      preflight_status: "pending",
      requested_here: true,
      created_at: new Date().toISOString(),
      ...overrides,
    });
  const intervalFor = async (agent) => {
    client.clear();
    axios.get.mockResolvedValue({
      data: { ...RESPONSE, agent: [...agent, ...RESPONSE.agent] },
    });
    const { result, unmount } = renderHook(
      () => useEnvironmentVersions("env-1"),
      { wrapper },
    );
    try {
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      return intervalOf();
    } finally {
      unmount();
    }
  };

  it("polls the versions while a check this environment asked for runs", async () => {
    expect(await intervalFor([pendingHere()])).toBe(5000);
  });

  it("does not poll for another environment's check", async () => {
    expect(await intervalFor([pendingHere({ requested_here: false })])).toBe(
      false,
    );
  });

  const longAgo = () => new Date(Date.now() - 16 * 60 * 1000).toISOString();

  it("stops polling once a check is stuck", async () => {
    expect(await intervalFor([pendingHere({ created_at: longAgo() })])).toBe(
      false,
    );
  });

  it("dates a stuck check from its last start", async () => {
    const restarted = pendingHere({
      created_at: longAgo(),
      preflighted_at: new Date().toISOString(),
    });
    expect(await intervalFor([restarted])).toBe(5000);
  });

  it("dates a check asked for again from the server's record, so a reload keeps polling", async () => {
    const restarted = pendingHere({
      created_at: longAgo(),
      preflighted_at: longAgo(),
      check_started_at: new Date().toISOString(),
    });
    expect(await intervalFor([restarted])).toBe(5000);
    expect(isStuck(versionFromApi(restarted))).toBe(false);
    expect(
      isStuck(versionFromApi({ ...restarted, check_started_at: longAgo() })),
    ).toBe(true);
  });

  it("polls until a passed check's move of the default is recorded", async () => {
    const passedHere = pendingHere({
      preflight_status: "passed",
      preflighted_at: new Date().toISOString(),
    });
    expect(await intervalFor([passedHere])).toBe(5000);
    expect(
      await intervalFor([{ ...passedHere, activation_outcome: "activated" }]),
    ).toBe(false);
  });

  it.each(["passed", "failed", "legacy", "discarded", null])(
    "does not poll when no agent version is pending (%s)",
    async (status) => {
      axios.get.mockResolvedValue({
        data: {
          ...RESPONSE,
          agent: [agentItem({ preflight_status: status })],
        },
      });
      const { result } = renderHook(() => useEnvironmentVersions("env-1"), {
        wrapper,
      });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(intervalOf()).toBe(false);
    },
  );

  it("refreshes the detail, the job and the lock preview once the last check lands", () => {
    const spy = vi.spyOn(client, "invalidateQueries");
    const pending = [
      versionFromApi(
        agentItem({ preflight_status: "pending", requested_here: true }),
      ),
    ];
    const passed = [versionFromApi(agentItem({ preflight_status: "passed" }))];
    const { rerender } = renderHook(
      ({ versions }) => useRefreshWhenChecked("env-1", versions),
      { wrapper, initialProps: { versions: pending } },
    );
    expect(spy).not.toHaveBeenCalled();
    rerender({ versions: passed });
    expect(spy.mock.calls.map(([filters]) => filters)).toEqual([
      { queryKey: harnessEnvironmentKey("env-1") },
      { queryKey: harnessJobQuery("env-1").queryKey },
      { queryKey: nudgesKey("env-1") },
      // The landed check may have moved the default agent, whose bundle the
      // lock preview plans with.
      { queryKey: lockPreviewKey("env-1") },
      { queryKey: myEnvironmentsListKey() },
      { queryKey: agentKeys.details },
      { queryKey: agentKeys.allEnvironments },
      { queryKey: agentKeys.allVersionLists },
      { queryKey: agentKeys.allVersionReads },
      { queryKey: agentKeys.allBuildPreflights },
    ]);
    rerender({ versions: passed });
    expect(spy).toHaveBeenCalledTimes(10);
  });

  const moving = (overrides) =>
    agentItem({
      status: "active",
      preflight_status: "passed",
      activation_outcome: "validating",
      ...overrides,
    });

  it("asks again every 15 seconds while an agent move waits on its check", async () => {
    expect(await intervalFor([moving()])).toBe(15000);
    expect(await intervalFor([pendingHere({ id: "a6" }), moving()])).toBe(5000);
    expect(await intervalFor([moving({ is_default: true })])).toBe(false);
  });

  it("names the newest active version a move waits on", () => {
    const list = (...items) => items.map(versionFromApi);
    expect(
      movingAgent(list(moving({ id: "a7" }), moving({ id: "a6" })))?.id,
    ).toBe("a7");
    expect(movingAgent(list(moving({ is_default: true })))).toBeNull();
    expect(movingAgent(list(moving({ status: "discarded" })))).toBeNull();
  });

  it("refreshes what follows the default once a move's check ends", () => {
    const spy = vi.spyOn(client, "invalidateQueries");
    const { rerender } = renderHook(
      ({ versions }) => useRefreshWhenChecked("env-1", versions),
      {
        wrapper,
        initialProps: { versions: [versionFromApi(moving())] },
      },
    );
    expect(spy).not.toHaveBeenCalled();
    rerender({
      versions: [
        versionFromApi(
          moving({ is_default: true, activation_outcome: "activated" }),
        ),
      ],
    });
    const keys = spy.mock.calls.map(([filters]) => filters.queryKey);
    expect(keys).toEqual(
      expect.arrayContaining([
        environmentVersionsKey("env-1"),
        harnessEnvironmentKey("env-1"),
        harnessJobQuery("env-1").queryKey,
        ["harness-scenarios", "env-1"],
        nudgesKey("env-1"),
      ]),
    );
  });

  it("refreshes nothing when nothing was pending", () => {
    const spy = vi.spyOn(client, "invalidateQueries");
    const passed = [versionFromApi(agentItem({ preflight_status: "passed" }))];
    const { rerender } = renderHook(
      ({ versions }) => useRefreshWhenChecked("env-1", versions),
      { wrapper, initialProps: { versions: undefined } },
    );
    rerender({ versions: passed });
    expect(spy).not.toHaveBeenCalled();
  });
});

describe("agent version actions", () => {
  const invalidated = (spy) => spy.mock.calls.map(([filters]) => filters);

  it("moves the agent default through the shared default path", async () => {
    axios.post.mockResolvedValue({ data: RESPONSE });
    const { result } = renderHook(() => useMoveDefault("env-1"), { wrapper });
    await act(() =>
      result.current.mutateAsync({
        piece: "agent",
        versionId: "a3",
        expectedDefaultId: "a1",
      }),
    );
    expect(axios.post).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/versions/agent/a3/default/",
      { expected_default_id: "a1" },
    );
  });

  it.each([
    ["discards", useDiscardAgentVersion, "discard"],
    ["checks again", useRetryAgentVersion, "retry"],
  ])(
    "%s a version and seeds the versions with the answer",
    async (_, useAction, action) => {
      axios.post.mockResolvedValue({ data: RESPONSE });
      const spy = vi.spyOn(client, "invalidateQueries");
      const planKey = runPlanKey("env-1", { agent: "a3" });
      client.setQueryData(planKey, { warnings: [] });
      const { result } = renderHook(() => useAction("env-1"), { wrapper });

      await act(() => result.current.mutateAsync({ versionId: "a3" }));

      expect(axios.post).toHaveBeenCalledWith(
        `/simulate/api/harness-environments/env-1/versions/agent/a3/${action}/`,
        {},
      );
      expect(client.getQueryData(environmentVersionsKey("env-1"))).toEqual(
        RESPONSE,
      );
      // A prefix, so the run plan under it is asked again too.
      expect(invalidated(spy)).toEqual([
        { queryKey: environmentVersionsKey("env-1") },
        { queryKey: agentKeys.details },
        { queryKey: agentKeys.allEnvironments },
        { queryKey: agentKeys.allVersionLists },
        { queryKey: agentKeys.allVersionReads },
        { queryKey: agentKeys.allBuildPreflights },
      ]);
      expect(client.getQueryState(planKey).isInvalidated).toBe(true);
    },
  );

  it.each([
    [useDiscardAgentVersion, "agent_version_in_use"],
    [useDiscardAgentVersion, "version_not_discardable"],
    [useRetryAgentVersion, "version_not_retryable"],
  ])("refreshes the versions after a 422 (%#)", async (useAction, code) => {
    axios.post.mockRejectedValue({ statusCode: 422, error: code });
    const spy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useAction("env-1"), { wrapper });
    await act(() =>
      result.current.mutateAsync({ versionId: "a3" }).catch(() => {}),
    );
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(invalidated(spy)).toEqual([
      { queryKey: environmentVersionsKey("env-1") },
      { queryKey: agentKeys.details },
      { queryKey: agentKeys.allEnvironments },
      { queryKey: agentKeys.allVersionLists },
      { queryKey: agentKeys.allVersionReads },
      { queryKey: agentKeys.allBuildPreflights },
    ]);
  });

  it("leaves the cache alone after a server failure", async () => {
    axios.post.mockRejectedValue({ statusCode: 500 });
    const spy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useRetryAgentVersion("env-1"), {
      wrapper,
    });
    await act(() =>
      result.current.mutateAsync({ versionId: "a3" }).catch(() => {}),
    );
    expect(spy).not.toHaveBeenCalled();
  });
});

describe("versionFromApi source and prompt", () => {
  it("maps an agent version's source and the default's prompt", () => {
    const source = {
      kind: "github",
      repository: "acme/agent",
      ref: "main",
      commit_sha: "a1b2c3d4e5",
      visibility: "public",
    };
    expect(
      versionFromApi({ id: "a2", source, prompt: "Be brief." }),
    ).toMatchObject({ source, prompt: "Be brief." });
    expect(
      versionFromApi({ id: "a2", source: null, prompt: null }),
    ).toMatchObject({ source: null, prompt: null });
    expect(versionFromApi({ id: "a2", prompt: "" }).prompt).toBe("");
  });
});

describe("useCreateAgentVersion", () => {
  const PATH = "/simulate/api/harness-environments/env-1/versions/agent/";

  it("posts the change for the environment and refreshes what follows it", async () => {
    const answer = { agent_version: { id: "a7", label: "v7" } };
    axios.post.mockResolvedValue({ data: answer });
    const spy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useCreateAgentVersion("env-1"), {
      wrapper,
    });

    let data;
    await act(async () => {
      data = await result.current.mutateAsync({ prompt: "Be brief." });
    });

    expect(axios.post).toHaveBeenCalledWith(PATH, { prompt: "Be brief." });
    expect(data).toEqual(answer);
    expect(spy.mock.calls.map(([filters]) => filters)).toEqual([
      { queryKey: environmentVersionsKey("env-1") },
      { queryKey: ["harness-environment", "env-1"] },
      { queryKey: ["harness-job", "env-1"] },
      { queryKey: myEnvironmentsListKey() },
      { queryKey: agentKeys.connected },
      { queryKey: agentKeys.details },
      { queryKey: agentKeys.allEnvironments },
      { queryKey: agentKeys.allVersionLists },
      { queryKey: agentKeys.allVersionReads },
      { queryKey: agentKeys.allBuildPreflights },
    ]);
  });

  it("refreshes nothing when the change is refused", async () => {
    axios.post.mockRejectedValue({ statusCode: 422, error: "agent_unchanged" });
    const spy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useCreateAgentVersion("env-1"), {
      wrapper,
    });
    await act(async () => {
      await result.current
        .mutateAsync({ archive_artifact_id: "src-1" })
        .catch(() => {});
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(spy).not.toHaveBeenCalled();
  });
});

describe("useChangeCredentials", () => {
  const PATH = "/simulate/api/harness-jobs/secret-values/";
  const NEW_VERSION = { id: "a6", label: "v6", status: "draft" };

  it("posts the values for the environment and refreshes what follows them", async () => {
    axios.post.mockResolvedValue({ data: { agent_version: NEW_VERSION } });
    const spy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useChangeCredentials("env-1"), {
      wrapper,
    });

    let answer;
    await act(async () => {
      answer = await result.current.mutateAsync({
        values: { API_KEY: "sk-secret" },
      });
    });

    expect(axios.post).toHaveBeenCalledWith(PATH, {
      environment_id: "env-1",
      environment_values: { API_KEY: "sk-secret" },
    });
    expect(answer).toEqual({ agent_version: NEW_VERSION });
    // By prefix: every query under the environment detail and job follows.
    expect(spy.mock.calls.map(([filters]) => filters)).toEqual([
      { queryKey: environmentVersionsKey("env-1") },
      { queryKey: ["harness-environment", "env-1"] },
      { queryKey: ["harness-job", "env-1"] },
      { queryKey: myEnvironmentsListKey() },
      { queryKey: agentKeys.connected },
      { queryKey: agentKeys.details },
      { queryKey: agentKeys.allEnvironments },
      { queryKey: agentKeys.allVersionLists },
      { queryKey: agentKeys.allVersionReads },
      { queryKey: agentKeys.allBuildPreflights },
    ]);
  });

  it("sends staged credential files by their refs", async () => {
    axios.post.mockResolvedValue({ data: { agent_version: NEW_VERSION } });
    const ref = {
      manager: "platform-vault",
      key: "harness-google-adc-1",
      version: "1",
      purpose: "target_provider",
    };
    const { result } = renderHook(() => useChangeCredentials("env-1"), {
      wrapper,
    });
    await act(() => result.current.mutateAsync({ values: {}, files: [ref] }));
    expect(axios.post).toHaveBeenCalledWith(PATH, {
      environment_id: "env-1",
      environment_values: {},
      files: [ref],
    });
  });

  it("keeps no settled request, values included, in the cache", async () => {
    axios.post.mockResolvedValue({ data: { agent_version: NEW_VERSION } });
    const { result, unmount } = renderHook(
      () => useChangeCredentials("env-1"),
      { wrapper },
    );
    await act(() =>
      result.current.mutateAsync({ values: { API_KEY: "sk-secret" } }),
    );
    const [mutation] = client.getMutationCache().getAll();
    expect(mutation.options.meta).toEqual({ errorHandled: true });
    expect(mutation.options.gcTime).toBe(0);
    unmount();
    await waitFor(() =>
      expect(client.getMutationCache().getAll()).toHaveLength(0),
    );
  });

  it("refreshes nothing when the values are refused", async () => {
    axios.post.mockRejectedValue({
      statusCode: 413,
      error: "credential_blob_too_large",
    });
    const spy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useChangeCredentials("env-1"), {
      wrapper,
    });
    await act(() =>
      result.current.mutateAsync({ values: { API_KEY: "x" } }).catch(() => {}),
    );
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(spy).not.toHaveBeenCalled();
  });
});

describe("nudges", () => {
  const PATH = "/simulate/api/harness-environments/env-1/nudges/";
  const NUDGE = {
    id: "n1",
    target: "environment",
    state: "pending",
    facts: {
      source: { kind: "github", changed: true, from: "abc", to: "def" },
      changed_files: [
        { path: "tools/a.py", status: "modified", previous_path: null },
      ],
      files_unavailable: null,
      prompt_changed: true,
      variables: { added: ["NEW_KEY"], removed: [], changed: [], unknown: [] },
      settings_changed: ["config.phone_number"],
      agent_default_moved: true,
    },
    trigger_agent_version: { id: "a2", label: "v2" },
    replaced_by: null,
    card_message_id: "m1",
    queued_behind_input: false,
  };
  const SUITE = {
    id: "n2",
    target: "suite",
    state: "pending",
    facts: {
      environment_diff: {
        "tools.get_order": { added: true },
        "sub_goals.refund_policy": { changed: true },
      },
      environment_summary: "1 tool added",
      from_environment_version_id: "e1",
    },
    base_environment_version: { id: "e2", label: "v2" },
  };
  const intervalOf = () => {
    const query = client
      .getQueryCache()
      .find({ queryKey: nudgesKey("env-1"), exact: true });
    return query.options.refetchInterval(query);
  };

  it("maps facts deeply to camelCase, leaving the suite diff's keys as sent", () => {
    const nudge = nudgeFromApi(NUDGE);
    expect(nudge).toMatchObject({
      triggerAgentVersion: { id: "a2", label: "v2" },
      cardMessageId: "m1",
      queuedBehindInput: false,
      facts: {
        changedFiles: [{ path: "tools/a.py", previousPath: null }],
        filesUnavailable: null,
        promptChanged: true,
        settingsChanged: ["config.phone_number"],
        agentDefaultMoved: true,
      },
    });
    const suite = nudgeFromApi(SUITE);
    expect(Object.keys(suite.facts.environmentDiff)).toEqual([
      "tools.get_order",
      "sub_goals.refund_policy",
    ]);
    expect(suite.facts.environmentSummary).toBe("1 tool added");
    expect(suite.facts.fromEnvironmentVersionId).toBe("e1");
  });

  it("lists an environment's nudges, by id and the pending one per target", async () => {
    axios.get.mockResolvedValue({ data: [NUDGE, SUITE] });
    const { result } = renderHook(() => useNudges("env-1"), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.get).toHaveBeenCalledWith(PATH, {
      signal: expect.any(AbortSignal),
    });
    expect(result.current.data.list.map((one) => one.id)).toEqual(["n1", "n2"]);
    expect(result.current.data.byId.n2.target).toBe("suite");
    expect(result.current.data.pendingEnvironment.id).toBe("n1");
    expect(result.current.data.pendingSuite.id).toBe("n2");
  });

  it("asks nothing while versioning is off", () => {
    renderHook(() => useNudges("env-1", { enabled: false }), { wrapper });
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("polls every 30 s, and every 5 s while a rebuild is queued or running", async () => {
    axios.get.mockResolvedValue({ data: [NUDGE] });
    const { result } = renderHook(() => useNudges("env-1"), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(intervalOf()).toBe(30000);
    client.setQueryData(nudgesKey("env-1"), [{ ...NUDGE, state: "running" }]);
    expect(intervalOf()).toBe(5000);
    client.setQueryData(nudgesKey("env-1"), [{ ...NUDGE, state: "queued" }]);
    expect(intervalOf()).toBe(5000);
  });

  it("polls an open card with the live socket connected, and leaves closed ones to updates", async () => {
    const socket = vi.spyOn(epoch, "useEpochSocket").mockReturnValue({
      connected: true,
      workspaceConnected: true,
    });
    try {
      // HarnessNudgeReuseSerializer (simulate/serializers/harness_environment.py):
      // the check of a newer version ends in the card's facts alone.
      const checking = {
        ...NUDGE,
        facts: {
          ...NUDGE.facts,
          first_build: true,
          reuse: {
            status: "checking",
            runs_again_from: null,
            steps_again: [],
            reason: "reading_version",
          },
        },
      };
      axios.get.mockResolvedValue({ data: [checking] });
      const { result, unmount } = renderHook(() => useNudges("env-1"), {
        wrapper,
      });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(intervalOf()).toBe(30000);
      // A question asked in the chat meanwhile turns queued_behind_input true.
      client.setQueryData(nudgesKey("env-1"), [{ ...NUDGE, state: "queued" }]);
      expect(intervalOf()).toBe(5000);
      client.setQueryData(nudgesKey("env-1"), [{ ...NUDGE, state: "applied" }]);
      expect(intervalOf()).toBe(false);
      unmount();
    } finally {
      socket.mockRestore();
    }
  });

  it("stops polling once the list is gone", async () => {
    client.setQueryData(nudgesKey("env-1"), [{ ...NUDGE, state: "running" }]);
    axios.get.mockRejectedValue({
      statusCode: 404,
      error: "versioning_disabled",
    });
    const { result } = renderHook(() => useNudges("env-1"), { wrapper });
    const { status } = await act(() => result.current.refetch());
    expect(status).toBe("error");
    expect(intervalOf()).toBe(false);
  });

  it("skips a nudge, updates its row and refreshes what follows it", async () => {
    client.setQueryData(nudgesKey("env-1"), [NUDGE, SUITE]);
    axios.post.mockResolvedValue({ data: { ...NUDGE, state: "answered_no" } });
    const spy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useAnswerNudge("env-1"), { wrapper });
    await act(() =>
      result.current.mutateAsync({ nudgeId: "n1", answer: "no" }),
    );
    expect(axios.post).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/nudges/n1/answer/",
      { answer: "no" },
    );
    expect(
      client.getQueryData(nudgesKey("env-1")).map((one) => one.state),
    ).toEqual(["answered_no", "pending"]);
    expect(spy.mock.calls.map(([filters]) => filters)).toEqual([
      { queryKey: nudgesKey("env-1") },
      { queryKey: [...environmentVersionsKey("env-1"), "run-plan"] },
      { queryKey: harnessJobQuery("env-1").queryKey },
    ]);
  });

  it("refreshes the list when the nudge was closed meanwhile", async () => {
    axios.post.mockRejectedValue({
      statusCode: 409,
      error: "nudge_closed",
      state: "replaced",
    });
    const spy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useAnswerNudge("env-1"), { wrapper });
    await act(() =>
      result.current
        .mutateAsync({ nudgeId: "n1", answer: "no" })
        .catch(() => {}),
    );
    expect(spy.mock.calls.map(([filters]) => filters)).toEqual([
      { queryKey: nudgesKey("env-1") },
    ]);
  });

  it("maps rule changes and the change kind flags to camelCase", () => {
    const nudge = nudgeFromApi({
      ...NUDGE,
      asks_change_kind: true,
      change_kind: null,
      facts: {
        ...NUDGE.facts,
        rule_changes: [
          {
            rule_id: "rule-abc",
            rule: "Ask for the OTP.",
            kind: "edited",
            sub_goals: ["asks_for_otp"],
          },
        ],
      },
    });
    expect(nudge.asksChangeKind).toBe(true);
    expect(nudge.changeKind).toBeNull();
    expect(nudge.facts.ruleChanges).toEqual([
      {
        ruleId: "rule-abc",
        rule: "Ask for the OTP.",
        kind: "edited",
        subGoals: ["asks_for_otp"],
      },
    ]);
  });

  it.each([
    [{ answer: "yes" }, { answer: "yes" }],
    [{ answer: "no" }, { answer: "no" }],
    [{ changeKind: "fix" }, { change_kind: "fix" }],
    [{ changeKind: "policy" }, { change_kind: "policy" }],
  ])("answers %o with exactly %o", async (variables, body) => {
    axios.post.mockResolvedValue({ data: { ...NUDGE, state: "queued" } });
    const { result } = renderHook(() => useAnswerNudge("env-1"), { wrapper });
    await act(() =>
      result.current.mutateAsync({ nudgeId: "n1", ...variables }),
    );
    expect(axios.post).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/nudges/n1/answer/",
      body,
    );
  });

  it("refreshes the list when the change kind is no longer asked", async () => {
    axios.post.mockRejectedValue({
      statusCode: 409,
      error: "change_kind_not_asked",
    });
    const spy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useAnswerNudge("env-1"), { wrapper });
    await act(() =>
      result.current
        .mutateAsync({ nudgeId: "n1", changeKind: "fix" })
        .catch(() => {}),
    );
    expect(spy.mock.calls.map(([filters]) => filters)).toEqual([
      { queryKey: nudgesKey("env-1") },
    ]);
  });

  it.each([
    ["policy", true],
    ["fix", false],
  ])("marks a %s change, rebuilding: %s", async (changeKind, rebuilding) => {
    axios.post.mockResolvedValue({ data: { ...NUDGE, state: "queued" } });
    const { result } = renderHook(() => useNudgeActions("env-1"), { wrapper });
    act(() => result.current.markChange("n1", changeKind));
    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        "/simulate/api/harness-environments/env-1/nudges/n1/answer/",
        { change_kind: changeKind },
      ),
    );
    expect(result.current.flagsFor("n1").rebuilding).toBe(rebuilding);
  });

  it("keeps a landed rebuild's diffs as sent, and names the active rebuild", () => {
    const landed = {
      ...NUDGE,
      state: "applied",
      summary: {
        set_aside: { started_from_label: "v1" },
        update: {
          sub_goals: { added: ["verify_identity"] },
          changed: { angry_caller_v2: ["persona"] },
        },
        draft_edits: { contract: { use_cases: {} }, edited_by: "Asha" },
      },
    };
    const nudge = nudgeFromApi(landed);
    expect(nudge.summary.setAside.startedFromLabel).toBe("v1");
    expect(Object.keys(nudge.summary.update)).toEqual(["sub_goals", "changed"]);
    expect(Object.keys(nudge.summary.update.changed)).toEqual([
      "angry_caller_v2",
    ]);
    expect(nudge.summary.draftEdits).toEqual({
      contract: { use_cases: {} },
      edited_by: "Asha",
    });
    expect(toNudges([landed]).active).toBeNull();
    const running = { ...SUITE, state: "running" };
    expect(toNudges([landed, running]).active.id).toBe("n2");
  });

  it("stops a rebuild, updates its row and refreshes what follows it", async () => {
    client.setQueryData(nudgesKey("env-1"), [
      { ...NUDGE, state: "running" },
      SUITE,
    ]);
    axios.post.mockResolvedValue({
      data: { ...NUDGE, state: "failed", error: { code: "stopped_by_user" } },
    });
    const spy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useStopNudge("env-1"), { wrapper });
    await act(() => result.current.mutateAsync({ nudgeId: "n1" }));
    expect(axios.post).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/nudges/n1/stop/",
      {},
    );
    expect(
      client.getQueryData(nudgesKey("env-1")).map((one) => one.state),
    ).toEqual(["failed", "pending"]);
    expect(spy.mock.calls.map(([filters]) => filters)).toEqual([
      { queryKey: nudgesKey("env-1") },
      { queryKey: [...environmentVersionsKey("env-1"), "run-plan"] },
      { queryKey: harnessJobQuery("env-1").queryKey },
    ]);
  });

  it("refreshes the list when the rebuild being stopped closed meanwhile", async () => {
    axios.post.mockRejectedValue({
      statusCode: 409,
      error: "nudge_closed",
      state: "applied",
    });
    const spy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useStopNudge("env-1"), { wrapper });
    await act(() =>
      result.current.mutateAsync({ nudgeId: "n1" }).catch(() => {}),
    );
    expect(spy.mock.calls.map(([filters]) => filters)).toEqual([
      { queryKey: nudgesKey("env-1") },
    ]);
  });

  it.each(["nudges_disabled", "rebuild_running", "environment_building"])(
    "refreshes nothing when a rebuild is refused (%s)",
    async (code) => {
      axios.post.mockRejectedValue({ statusCode: 409, error: code });
      const spy = vi.spyOn(client, "invalidateQueries");
      const { result } = renderHook(() => useAnswerNudge("env-1"), {
        wrapper,
      });
      await act(() =>
        result.current
          .mutateAsync({ nudgeId: "n1", answer: "yes" })
          .catch(() => {}),
      );
      await waitFor(() => expect(result.current.isError).toBe(true));
      expect(spy).not.toHaveBeenCalled();
    },
  );
});

describe("drafts", () => {
  const DRAFTS = {
    environment: {
      id: "ed",
      label: null,
      status: "draft",
      origin: "chat",
      parent_id: "e2",
      stale: false,
      revision: 3,
      last_edited_by: { id: "u1", name: "Asha" },
      updated_at: "2026-10-16T10:00:00Z",
      parent_label: "v2",
      default_label: "v2",
      changes: { tools: 1, rules: 2, sub_goals: 0, world_files: 0 },
    },
    suite: null,
    set_aside: [],
  };
  const PIECES = [
    { piece: "environment", parentId: "e2", revision: 3 },
    { piece: "suite", parentId: "s3", revision: 1 },
  ];
  const BODY = [
    { piece: "environment", expected_parent_id: "e2", expected_revision: 3 },
    { piece: "suite", expected_parent_id: "s3", expected_revision: 1 },
  ];
  const SAVE_PATH = "/simulate/api/harness-environments/env-1/drafts/save/";
  const invalidated = (spy) => spy.mock.calls.map(([filters]) => filters);

  it("nests the drafts under the versions, so a versions refresh reaches them", () => {
    expect(draftsKey("env-1")).toEqual([
      ...environmentVersionsKey("env-1"),
      "drafts",
    ]);
  });

  it("maps each open piece and tells whether any is open or stale", () => {
    const drafts = toDrafts({
      ...DRAFTS,
      suite: { ...DRAFTS.environment, id: "sd", stale: true, changes: {} },
    });
    expect(drafts.environment).toMatchObject({
      id: "ed",
      status: "draft",
      parentId: "e2",
      stale: false,
      revision: 3,
      lastEditedBy: "Asha",
      updatedAt: "2026-10-16T10:00:00Z",
      parentLabel: "v2",
      defaultLabel: "v2",
      changes: { tools: 1, rules: 2, sub_goals: 0, world_files: 0 },
    });
    expect(drafts.pieces).toEqual(["environment", "suite"]);
    expect(drafts.any).toBe(true);
    expect(drafts.stale).toBe(true);
  });

  it("reads no drafts as nothing open", () => {
    expect(
      toDrafts({ environment: null, suite: null, set_aside: [] }),
    ).toMatchObject({
      environment: null,
      suite: null,
      setAside: [],
      pieces: [],
      any: false,
      stale: false,
    });
  });

  it("says when a save must go through Validate", () => {
    expect(toDrafts({ validation_required: true }).validationRequired).toBe(
      true,
    );
    // A server from before the flag: a plain Save is tried, and its refusal asks for Validate.
    expect(toDrafts({}).validationRequired).toBe(false);
  });

  it("sends the reviewed digest and the name with a plain save", async () => {
    axios.post.mockResolvedValue({ data: { saved: {}, versions: RESPONSE } });
    const { result } = renderHook(() => useSaveDrafts("env-1"), { wrapper });
    await act(() =>
      result.current.mutateAsync({
        drafts: PIECES,
        reviewDigest: "d-1",
        name: "Refund window",
      }),
    );
    expect(axios.post).toHaveBeenCalledWith(SAVE_PATH, {
      drafts: BODY,
      idempotency_key: "key-1",
      expected_review_digest: "d-1",
      name: "Refund window",
    });
  });

  it("reads the drafts under their key, and not while versioning is off", async () => {
    axios.get.mockResolvedValue({ data: DRAFTS });
    const { result } = renderHook(() => useDrafts("env-1"), { wrapper });
    await waitFor(() => expect(result.current.data?.any).toBe(true));
    // A hung read must time out, or every later poll waits behind it.
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/drafts/",
      {
        signal: expect.any(AbortSignal),
        timeout: INTERACTIVE_REQUEST_TIMEOUT_MS,
      },
    );
    expect(client.getQueryData(draftsKey("env-1"))).toEqual(DRAFTS);

    axios.get.mockClear();
    renderHook(() => useDrafts("env-2", { enabled: false }), { wrapper });
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("saves every piece with its parent, revision and a key, then refreshes what follows", async () => {
    axios.post.mockResolvedValue({
      data: { saved: {}, versions: RESPONSE },
    });
    const spy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useSaveDrafts("env-1"), { wrapper });

    await act(() => result.current.mutateAsync({ drafts: PIECES }));

    expect(axios.post).toHaveBeenCalledWith(SAVE_PATH, {
      drafts: BODY,
      idempotency_key: "key-1",
    });
    expect(client.getQueryData(environmentVersionsKey("env-1"))).toEqual(
      RESPONSE,
    );
    // Scenarios refresh first so saved rows land before versions/drafts flip,
    // and the versions prefix covers drafts, run plan, and nudges.
    expect(invalidated(spy)).toEqual([
      { queryKey: harnessScenariosListKey("env-1") },
      { queryKey: environmentVersionsKey("env-1") },
      { queryKey: harnessEnvironmentKey("env-1") },
      { queryKey: harnessJobQuery("env-1").queryKey },
      { queryKey: sourceSummaryKey("env-1") },
      { queryKey: evidenceImportsKey("env-1") },
      { queryKey: myEnvironmentsListKey() },
      { queryKey: agentKeys.allEnvironments },
      { queryKey: agentKeys.details },
    ]);
  });

  it("awaits active scenarios refetch before settling save so unsaved badges clear atomically", async () => {
    const unsavedResponse = {
      data: {
        count: 2,
        total_pages: 1,
        results: [
          {
            id: "s-1",
            scenario_key: "k-1",
            name: "Imported 1",
            draft_change: "added",
            lifecycle: { state: "draft", reason: "in_draft" },
          },
          {
            id: "s-2",
            scenario_key: "k-2",
            name: "Imported 2",
            draft_change: "added",
            lifecycle: { state: "draft", reason: "in_draft" },
          },
        ],
      },
    };
    const savedResponse = {
      data: {
        count: 2,
        total_pages: 1,
        results: [
          {
            id: "s-1",
            scenario_key: "k-1",
            name: "Imported 1",
            lifecycle: { state: "active" },
          },
          {
            id: "s-2",
            scenario_key: "k-2",
            name: "Imported 2",
            lifecycle: { state: "active" },
          },
        ],
      },
    };

    let resolveRefetch;
    const deferredRefetch = new Promise((resolve) => {
      resolveRefetch = resolve;
    });
    axios.get
      .mockResolvedValueOnce(unsavedResponse)
      .mockReturnValueOnce(deferredRefetch);
    axios.post.mockResolvedValue({
      data: { saved: {}, versions: RESPONSE },
    });

    const { result } = renderHook(
      () => ({
        scenarios: useHarnessScenarios({
          jobId: "env-1",
          page: 0,
          pageSize: 25,
        }),
        save: useSaveDrafts("env-1"),
      }),
      { wrapper },
    );

    await waitFor(() =>
      expect(result.current.scenarios.data?.rows).toHaveLength(2),
    );
    expect(result.current.scenarios.data.rows[0].draftChange).toBe("added");

    const callerOnSuccess = vi.fn();
    act(() => {
      result.current.save.mutate(
        { drafts: PIECES },
        { onSuccess: callerOnSuccess },
      );
    });

    // POST /drafts/save/ has succeeded and triggered the scenarios refetch,
    // but caller onSuccess (toast + drawer close) and the version pill wait
    // until fresh saved scenarios are in cache.
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(2));
    expect(callerOnSuccess).not.toHaveBeenCalled();
    expect(
      client.getQueryData(environmentVersionsKey("env-1")),
    ).toBeUndefined();

    await act(async () => {
      resolveRefetch(savedResponse);
      await deferredRefetch;
    });

    await waitFor(() => expect(callerOnSuccess).toHaveBeenCalledTimes(1));
    expect(client.getQueryData(environmentVersionsKey("env-1"))).toEqual(
      RESPONSE,
    );
    expect(result.current.scenarios.data.rows).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          id: "s-1",
          draftChange: null,
          lifecycle: { state: "active" },
        }),
        expect.objectContaining({
          id: "s-2",
          draftChange: null,
          lifecycle: { state: "active" },
        }),
      ]),
    );
  });

  it("leaves out a revision it doesn't know", async () => {
    axios.post.mockResolvedValue({ data: {} });
    const { result } = renderHook(() => useSaveDrafts("env-1"), { wrapper });
    await act(() =>
      result.current.mutateAsync({
        drafts: [{ piece: "suite", parentId: null }],
      }),
    );
    expect(axios.post.mock.calls[0][1].drafts).toEqual([
      { piece: "suite", expected_parent_id: null },
    ]);
  });

  it("keeps the key for a retry of the same drafts after a failure the server may not have seen", async () => {
    axios.post.mockRejectedValueOnce({ message: "Network Error" });
    axios.post.mockResolvedValueOnce({ data: {} });
    const { result } = renderHook(() => useSaveDrafts("env-1"), { wrapper });

    await act(() =>
      result.current.mutateAsync({ drafts: PIECES }).catch(() => {}),
    );
    await act(() => result.current.mutateAsync({ drafts: PIECES }));

    const keys = axios.post.mock.calls.map(([, body]) => body.idempotency_key);
    expect(keys).toEqual(["key-1", "key-1"]);
  });

  it("uses a new key after a refusal, and for other drafts", async () => {
    axios.post.mockRejectedValueOnce({
      statusCode: 409,
      error: "chat_working",
    });
    axios.post.mockRejectedValueOnce({ message: "Network Error" });
    axios.post.mockResolvedValue({ data: {} });
    const { result } = renderHook(() => useSaveDrafts("env-1"), { wrapper });

    await act(() =>
      result.current.mutateAsync({ drafts: PIECES }).catch(() => {}),
    );
    await act(() =>
      result.current.mutateAsync({ drafts: PIECES }).catch(() => {}),
    );
    await act(() => result.current.mutateAsync({ drafts: PIECES.slice(0, 1) }));

    const keys = axios.post.mock.calls.map(([, body]) => body.idempotency_key);
    expect(keys).toEqual(["key-1", "key-2", "key-3"]);
  });

  it.each(["draft_stale", "draft_changed", "draft_not_found"])(
    "asks for the drafts again when the save is refused with %s",
    async (code) => {
      axios.post.mockRejectedValue({ statusCode: 409, error: code });
      const spy = vi.spyOn(client, "invalidateQueries");
      const { result } = renderHook(() => useSaveDrafts("env-1"), {
        wrapper,
      });
      await act(() =>
        result.current.mutateAsync({ drafts: PIECES }).catch(() => {}),
      );
      expect(invalidated(spy)).toEqual([{ queryKey: draftsKey("env-1") }]);
    },
  );

  it("asks for the versions again after a version conflict, and for nothing on other refusals", async () => {
    axios.post.mockRejectedValueOnce({
      statusCode: 409,
      error: "version_conflict",
    });
    axios.post.mockRejectedValueOnce({
      statusCode: 409,
      error: "rebuild_running",
    });
    const spy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useSaveDrafts("env-1"), { wrapper });
    await act(() =>
      result.current.mutateAsync({ drafts: PIECES }).catch(() => {}),
    );
    expect(invalidated(spy)).toEqual([
      { queryKey: environmentVersionsKey("env-1") },
    ]);
    spy.mockClear();
    await act(() =>
      result.current.mutateAsync({ drafts: PIECES }).catch(() => {}),
    );
    expect(spy).not.toHaveBeenCalled();
  });

  it("discards each piece with its own request, then refreshes what it overlaid", async () => {
    axios.delete.mockResolvedValue({ data: "" });
    const spy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useDiscardDraft("env-1"), {
      wrapper,
    });

    await act(() => result.current.mutateAsync(["environment", "suite"]));

    expect(axios.delete.mock.calls.map(([path]) => path)).toEqual([
      "/simulate/api/harness-environments/env-1/drafts/environment/",
      "/simulate/api/harness-environments/env-1/drafts/suite/",
    ]);
    // The versions prefix covers the drafts and the discarded draft's views.
    expect(invalidated(spy)).toEqual([
      { queryKey: environmentVersionsKey("env-1") },
      { queryKey: harnessEnvironmentKey("env-1") },
      { queryKey: harnessJobQuery("env-1").queryKey },
      { queryKey: harnessScenariosListKey("env-1") },
      { queryKey: sourceSummaryKey("env-1") },
      { queryKey: myEnvironmentsListKey() },
      { queryKey: agentKeys.allEnvironments },
      { queryKey: agentKeys.details },
      { queryKey: agentKeys.allVersionLists },
      { queryKey: agentKeys.allVersionReads },
    ]);
  });

  it("refreshes after a refused discard too, since earlier pieces may be gone", async () => {
    axios.delete.mockResolvedValueOnce({ data: "" });
    axios.delete.mockRejectedValueOnce({
      statusCode: 409,
      error: "chat_working",
    });
    const spy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useDiscardDraft("env-1"), {
      wrapper,
    });
    await act(() =>
      result.current.mutateAsync(["environment", "suite"]).catch(() => {}),
    );
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(axios.delete).toHaveBeenCalledTimes(2);
    expect(invalidated(spy)).toContainEqual({
      queryKey: environmentVersionsKey("env-1"),
    });
  });
});

describe("useEditActor", () => {
  const ACTORS = "/simulate/api/harness-environments/env-1/actors/";
  const edit = async (change) => {
    const { result } = renderHook(() => useEditActor("env-1"), { wrapper });
    await act(() => result.current.mutateAsync(change).catch(() => {}));
    return result;
  };

  it("sends each change as typed changes with the revision it was read at, a create's own id when typed, and seeds the cast with the answer", async () => {
    const answer = { actors: [], revision: 4 };
    const changes = { name: "Priya" };
    axios.post.mockResolvedValue({ data: answer });
    axios.put.mockResolvedValue({ data: answer });
    axios.delete.mockResolvedValue({ data: answer });

    await edit({ op: "create", changes, id: "manager", revision: 3 });
    await edit({ op: "create", changes, revision: 3 });
    await edit({ op: "replace", changes, actorId: "manager", revision: 3 });
    await edit({ op: "delete", actorId: "manager", revision: 3 });

    expect(axios.post).toHaveBeenNthCalledWith(1, ACTORS, {
      changes,
      id: "manager",
      expected_revision: 3,
    });
    expect(axios.post).toHaveBeenNthCalledWith(2, ACTORS, {
      changes,
      expected_revision: 3,
    });
    expect(axios.put).toHaveBeenCalledWith(`${ACTORS}manager/`, {
      changes,
      expected_revision: 3,
    });
    expect(axios.delete).toHaveBeenCalledWith(`${ACTORS}manager/`, {
      params: { expected_revision: 3 },
    });
    expect(client.getQueryData(actorsKey("env-1"))).toEqual(answer);
  });

  it("refreshes the cast and the Save bar on a draft_changed refusal, and keeps its code for the form", async () => {
    const refusal = { error: "draft_changed", message: "m", statusCode: 409 };
    axios.put.mockRejectedValue(refusal);
    const spy = vi.spyOn(client, "invalidateQueries");

    const result = await edit({
      op: "replace",
      changes: {},
      actorId: "manager",
      revision: 3,
    });

    await waitFor(() => expect(result.current.error).toEqual(refusal));
    expect(spy).toHaveBeenCalledWith({ queryKey: draftsKey("env-1") });
    expect(actorsKey("env-1").slice(0, draftsKey("env-1").length)).toEqual(
      draftsKey("env-1"),
    );
  });

  it("leaves the drafts alone when the actor itself was refused", async () => {
    axios.put.mockRejectedValue({ error: "actor_invalid", statusCode: 400 });
    const spy = vi.spyOn(client, "invalidateQueries");
    await edit({ op: "replace", changes: {}, actorId: "manager", revision: 3 });
    expect(spy).not.toHaveBeenCalled();
  });
});

describe("validate before save requests", () => {
  beforeEach(() => {
    keyCount = 0;
    axios.post.mockReset();
    axios.post.mockResolvedValue({ data: {} });
  });

  it("validates the reviewed revisions with the digest seen", async () => {
    const { result } = renderHook(() => useValidateDrafts("env-1"), {
      wrapper,
    });

    await act(() =>
      result.current.mutateAsync({
        expectedRevisions: { environment: 3, suite: 1 },
        expectedReviewDigest: "sha256:review",
      }),
    );

    expect(axios.post).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/drafts/validate/",
      {
        expected_revisions: { environment: 3, suite: 1 },
        expected_review_digest: "sha256:review",
      },
    );
  });

  it("saves the validated candidates under one key per click", async () => {
    const { result } = renderHook(() => useSaveCandidates("env-1"), {
      wrapper,
    });

    await act(() =>
      result.current.mutateAsync({
        candidates: { environmentVersionId: "e9", suiteVersionId: "s9" },
        expectedReviewDigest: "sha256:review",
      }),
    );

    expect(axios.post).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/drafts/save/",
      {
        candidates: { environment_version_id: "e9", suite_version_id: "s9" },
        expected_review_digest: "sha256:review",
        idempotency_key: "key-1",
      },
    );
  });

  it("keeps the key for a retry of the same candidates, and not after a refusal", async () => {
    const CANDIDATES = { environmentVersionId: "e9", suiteVersionId: "s9" };
    axios.post.mockRejectedValueOnce({ message: "Network Error" });
    axios.post.mockRejectedValueOnce({
      statusCode: 409,
      error: "review_stale",
    });
    axios.post.mockResolvedValue({ data: {} });
    const { result } = renderHook(() => useSaveCandidates("env-1"), {
      wrapper,
    });
    const click = () =>
      act(() =>
        result.current.mutateAsync({ candidates: CANDIDATES }).catch(() => {}),
      );

    await click();
    await click();
    await click();

    const keys = axios.post.mock.calls.map(([, body]) => body.idempotency_key);
    expect(keys[0]).toBe(keys[1]);
    expect(keys[2]).not.toBe(keys[1]);
  });

  it("maps the validation and candidates on the drafts", () => {
    const drafts = toDrafts({
      environment: null,
      suite: null,
      set_aside: [],
      validation: { state: "failed", affected_scenarios: ["refund-1"] },
      candidates: { environment_version_id: "e9", suite_version_id: "s9" },
    });

    expect(drafts.validation).toEqual({
      state: "failed",
      affectedScenarios: ["refund-1"],
      droppedScenarios: [],
      keptAsWrittenScenarios: [],
    });
    expect(drafts.candidates).toEqual({
      environmentVersionId: "e9",
      suiteVersionId: "s9",
    });
  });

  it("maps dropped and kept-as-written scenario warnings on ready validation", () => {
    const drafts = toDrafts({
      environment: null,
      suite: null,
      set_aside: [],
      validation: {
        state: "ready",
        dropped_scenarios: ["drop-1"],
        kept_as_written_scenarios: [
          {
            key: "policy-1",
            warning: "policy_conflict",
            warning_text: "Kept as written despite policy conflict.",
          },
        ],
      },
      candidates: { environment_version_id: "e9", suite_version_id: "s9" },
    });

    expect(drafts.validation).toEqual({
      state: "ready",
      affectedScenarios: [],
      droppedScenarios: ["drop-1"],
      keptAsWrittenScenarios: [
        {
          key: "policy-1",
          warning: "policy_conflict",
          warningText: "Kept as written despite policy conflict.",
        },
      ],
    });
  });
});

describe("useActorCheck", () => {
  it("asks on open, then once typing pauses about the latest request only, and counts only a verdict on that request", async () => {
    const verdict = {
      problems: [],
      conflicts: [],
      suggested_id: "sam",
      over_by: 0,
    };
    axios.post.mockResolvedValue({ data: verdict });
    const { result, rerender } = renderHook(
      ({ request }) => useActorCheck("env-1", request),
      {
        wrapper,
        initialProps: { request: { op: "create", changes: { name: "S" } } },
      },
    );
    rerender({ request: { op: "create", changes: { name: "Sa" } } });
    rerender({ request: { op: "create", changes: { name: "Sam" } } });
    expect(result.current.verdict).toBeNull();
    expect(result.current.pending).toBe(true);
    await waitFor(() => expect(result.current.verdict).toEqual(verdict));
    // The form's first request is asked at once; the keystrokes after it, once they pause.
    expect(
      axios.post.mock.calls.map(([url, body]) => [url, body.changes.name]),
    ).toEqual([
      ["/simulate/api/harness-environments/env-1/actor-validation/", "S"],
      ["/simulate/api/harness-environments/env-1/actor-validation/", "Sam"],
    ]);
    rerender({ request: { op: "create", changes: { name: "Samir" } } });
    expect(result.current.verdict).toBeNull();
  });

  it("asks nothing for a request the form cannot build", () => {
    const { result } = renderHook(() => useActorCheck("env-1", null), {
      wrapper,
    });
    expect(result.current).toMatchObject({ verdict: null, pending: false });
    expect(axios.post).not.toHaveBeenCalled();
  });
});

describe("checkActor", () => {
  it("names the actor for a replace or delete, sends no changes for a delete, and no revision", async () => {
    axios.post.mockResolvedValue({ data: {} });
    await checkActor("env-1", {
      op: "replace",
      actorId: "manager",
      changes: { role: "lead" },
      shareActions: ["crm.approve"],
    });
    await checkActor("env-1", { op: "delete", actorId: "manager" });
    expect(axios.post.mock.calls.map(([, body]) => body)).toEqual([
      {
        op: "replace",
        actor_id: "manager",
        changes: { role: "lead" },
        share_actions: ["crm.approve"],
      },
      { op: "delete", actor_id: "manager" },
    ]);
  });
});

describe("useSetFileRole", () => {
  it("sends the path, role and expected revision, and seeds the cast with the answer", async () => {
    const cast = { actors: [], revision: 8 };
    axios.post.mockResolvedValue({ data: cast });
    const queryClient = new QueryClient();
    const { result } = renderHook(() => useSetFileRole("env-1"), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={queryClient}>
          {children}
        </QueryClientProvider>
      ),
    });
    await act(() =>
      result.current.mutateAsync({
        path: "knowledge/refunds.md",
        role: "evaluator_only",
        revision: 7,
      }),
    );
    expect(axios.post).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/files/role/",
      {
        path: "knowledge/refunds.md",
        role: "evaluator_only",
        expected_revision: 7,
      },
    );
    expect(queryClient.getQueryData(actorsKey("env-1"))).toEqual(cast);
  });
});

describe("draft review cache", () => {
  it("reads the review again whenever the drafts are refreshed", () => {
    const queryClient = new QueryClient();
    queryClient.setQueryData(draftReviewKey("env-1"), { changes: [] });
    refreshDrafts(queryClient, "env-1");
    expect(
      queryClient.getQueryState(draftReviewKey("env-1")).isInvalidated,
    ).toBe(true);
  });
});

describe("useDecideChanges", () => {
  const makeWrapper = (queryClient) => {
    function Provider({ children }) {
      return (
        <QueryClientProvider client={queryClient}>
          {children}
        </QueryClientProvider>
      );
    }
    Provider.propTypes = { children: PropTypes.node };
    return Provider;
  };

  // T-F8
  it("writes the returned review into draftReviewKey and invalidates draftsKey on success", async () => {
    const queryClient = new QueryClient();
    queryClient.setQueryData(draftsKey("env-1"), { environment: { revision: 1 } });
    const updatedReview = {
      drafts: { environment: { id: "d1", revision: 1 } },
      changes: [{ id: "tool:refund", decision: "accepted" }],
      counts: { total: 1, accepted: 1, rejected: 0, undecided: 0 },
      review_digest: "sha256:new",
      can_save: true,
    };
    axios.post.mockResolvedValueOnce({ data: updatedReview });

    const { result } = renderHook(() => useDecideChanges("env-1"), {
      wrapper: makeWrapper(queryClient),
    });

    await act(() =>
      result.current.mutateAsync({
        expectedRevisions: { environment: 1 },
        decisions: [{ remaining: true, decision: "accepted" }],
      }),
    );

    expect(queryClient.getQueryData(draftReviewKey("env-1"))).toEqual(
      updatedReview,
    );
    expect(queryClient.getQueryState(draftsKey("env-1")).isInvalidated).toBe(
      true,
    );
  });

  // T-F9
  it("invalidates draftReviewKey and keeps cached counts intact on a network failure", async () => {
    const queryClient = new QueryClient();
    const cached = {
      drafts: { environment: { id: "d1", revision: 1 } },
      changes: [{ id: "tool:refund", decision: null }],
      counts: { total: 1, accepted: 0, rejected: 0, undecided: 1 },
    };
    queryClient.setQueryData(draftReviewKey("env-1"), cached);
    queryClient.setQueryData(draftsKey("env-1"), { environment: { revision: 1 } });
    axios.post.mockRejectedValueOnce({
      transportCode: "ERR_NETWORK",
      message: "Network Error",
    });

    const { result } = renderHook(() => useDecideChanges("env-1"), {
      wrapper: makeWrapper(queryClient),
    });

    await act(() =>
      result.current
        .mutateAsync({
          expectedRevisions: { environment: 1 },
          decisions: [{ remaining: true, decision: "accepted" }],
        })
        .catch(() => {}),
    );

    expect(
      queryClient.getQueryState(draftReviewKey("env-1")).isInvalidated,
    ).toBe(true);
    expect(queryClient.getQueryState(draftsKey("env-1")).isInvalidated).toBe(
      false,
    );
    expect(queryClient.getQueryData(draftReviewKey("env-1")).counts).toEqual(
      cached.counts,
    );
  });

  // T-F10
  it("also invalidates draftsKey on draft_changed and draft_busy failures", async () => {
    for (const code of ["draft_changed", "draft_busy"]) {
      const queryClient = new QueryClient();
      queryClient.setQueryData(draftReviewKey("env-1"), { changes: [] });
      queryClient.setQueryData(draftsKey("env-1"), {
        environment: { revision: 1 },
      });
      axios.post.mockRejectedValueOnce({ statusCode: 409, error: code });

      const { result } = renderHook(() => useDecideChanges("env-1"), {
        wrapper: makeWrapper(queryClient),
      });

      await act(() =>
        result.current
          .mutateAsync({
            expectedRevisions: { environment: 1 },
            decisions: [{ remaining: true, decision: "accepted" }],
          })
          .catch(() => {}),
      );

      expect(
        queryClient.getQueryState(draftReviewKey("env-1")).isInvalidated,
      ).toBe(true);
      expect(queryClient.getQueryState(draftsKey("env-1")).isInvalidated).toBe(
        true,
      );
    }
  });
});

describe("hand edits", () => {
  const HAND_EDIT = {
    id: "0123456789abcdef0123456789abcdef",
    kind: "rule",
    op: "edit",
    summary: "Reworded rule R2",
    at: "2026-12-22T09:00:00Z",
    by: { id: "u1", name: "Asha" },
  };
  const DRAFTS = {
    environment: {
      id: "d1",
      label: "v3",
      status: "draft",
      revision: 5,
      hand_edits: [HAND_EDIT],
    },
    suite: null,
  };
  const reject = (error, statusCode, message = "Refused.") =>
    Object.assign(new Error(message), { error, statusCode, message });

  it("keeps a draft's hand edits, with who made each by name", () => {
    expect(draftFromApi(DRAFTS.environment).handEdits).toEqual([
      {
        id: HAND_EDIT.id,
        kind: "rule",
        op: "edit",
        summary: "Reworded rule R2",
        at: "2026-12-22T09:00:00Z",
        by: "Asha",
      },
    ]);
    expect(draftFromApi({ id: "d2" }).handEdits).toEqual([]);
  });

  it("posts a rule reword with exactly its key, text and revision, and seeds the drafts with the answer", async () => {
    axios.post.mockResolvedValue({ data: DRAFTS });
    client.setQueryData(["harness-environment", "env-1"], { id: "env-1" });
    const { result } = renderHook(() => useHandEdit("env-1"), { wrapper });
    await act(() =>
      result.current.mutateAsync({
        revision: 4,
        kind: "rule",
        op: "edit",
        key: "Only refund verified callers. ",
        text: "Only refund callers who passed verification.",
      }),
    );
    expect(axios.post).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/drafts/hand-edits/",
      {
        expected_revision: 4,
        kind: "rule",
        op: "edit",
        key: "Only refund verified callers. ",
        text: "Only refund callers who passed verification.",
      },
    );
    const cached = client.getQueryData(draftsKey("env-1"));
    expect(cached).toEqual(DRAFTS);
    expect(toDrafts(cached).environment.handEdits[0]).toEqual({
      id: HAND_EDIT.id,
      kind: "rule",
      op: "edit",
      summary: "Reworded rule R2",
      at: "2026-12-22T09:00:00Z",
      by: "Asha",
    });
    expect(
      client.getQueryState(["harness-environment", "env-1"]).isInvalidated,
    ).toBe(true);
  });

  it("posts a one-field tool edit as tool_fields, with no text", async () => {
    axios.post.mockResolvedValue({ data: DRAFTS });
    const { result } = renderHook(() => useHandEdit("env-1"), { wrapper });
    await act(() =>
      result.current.mutateAsync({
        revision: 0,
        kind: "tool",
        op: "edit",
        key: "issue_refund",
        toolFields: { effects: "adds a refund row" },
      }),
    );
    expect(axios.post.mock.lastCall[1]).toEqual({
      expected_revision: 0,
      kind: "tool",
      op: "edit",
      key: "issue_refund",
      tool_fields: { effects: "adds a refund row" },
    });
  });

  it("sends no key for the objective or an addition, and no text for a removal", async () => {
    axios.post.mockResolvedValue({ data: DRAFTS });
    const { result } = renderHook(() => useHandEdit("env-1"), { wrapper });
    await act(() =>
      result.current.mutateAsync({
        revision: 1,
        kind: "objective",
        op: "edit",
        text: "Refund late orders.",
      }),
    );
    expect(axios.post.mock.lastCall[1]).toEqual({
      expected_revision: 1,
      kind: "objective",
      op: "edit",
      text: "Refund late orders.",
    });
    await act(() =>
      result.current.mutateAsync({
        revision: 1,
        kind: "use_case",
        op: "add",
        text: "Cancel a booking",
      }),
    );
    expect(axios.post.mock.lastCall[1]).toEqual({
      expected_revision: 1,
      kind: "use_case",
      op: "add",
      text: "Cancel a booking",
    });
    await act(() =>
      result.current.mutateAsync({
        revision: 1,
        kind: "tool",
        op: "remove",
        key: "issue_refund",
      }),
    );
    expect(axios.post.mock.lastCall[1]).toEqual({
      expected_revision: 1,
      kind: "tool",
      op: "remove",
      key: "issue_refund",
    });
  });

  it("reads the drafts again after a draft_changed refusal", async () => {
    axios.post.mockRejectedValue(reject("draft_changed", 409));
    client.setQueryData(draftsKey("env-1"), DRAFTS);
    const { result } = renderHook(() => useHandEdit("env-1"), { wrapper });
    await act(async () => {
      await result.current
        .mutateAsync({ revision: 4, kind: "objective", op: "edit", text: "x" })
        .catch(() => {});
    });
    expect(client.getQueryState(draftsKey("env-1")).isInvalidated).toBe(true);
  });

  it("reads the environment again when the edit's target is gone", async () => {
    axios.post.mockRejectedValue(
      reject("hand_edit_target_not_found", 404, "Gone."),
    );
    client.setQueryData(["harness-environment", "env-1"], { id: "env-1" });
    const { result } = renderHook(() => useHandEdit("env-1"), { wrapper });
    await act(async () => {
      await result.current
        .mutateAsync({
          revision: 4,
          kind: "rule",
          op: "remove",
          key: "Gone rule",
        })
        .catch(() => {});
    });
    expect(
      client.getQueryState(["harness-environment", "env-1"]).isInvalidated,
    ).toBe(true);
  });

  it("undoes one edit with the draft's revision", async () => {
    axios.post.mockResolvedValue({ data: { environment: null, suite: null } });
    const { result } = renderHook(() => useUndoHandEdit("env-1"), { wrapper });
    await act(() =>
      result.current.mutateAsync({ editId: HAND_EDIT.id, revision: 5 }),
    );
    expect(axios.post).toHaveBeenCalledWith(
      `/simulate/api/harness-environments/env-1/drafts/hand-edits/${HAND_EDIT.id}/undo/`,
      { expected_revision: 5 },
    );
    expect(client.getQueryData(draftsKey("env-1"))).toEqual({
      environment: null,
      suite: null,
    });
  });

  it("reads the drafts again when the edit to undo is gone", async () => {
    axios.post.mockRejectedValue(reject("hand_edit_not_found", 404));
    client.setQueryData(draftsKey("env-1"), DRAFTS);
    const { result } = renderHook(() => useUndoHandEdit("env-1"), { wrapper });
    await act(async () => {
      await result.current
        .mutateAsync({ editId: HAND_EDIT.id, revision: 5 })
        .catch(() => {});
    });
    expect(client.getQueryState(draftsKey("env-1")).isInvalidated).toBe(true);
  });
});
