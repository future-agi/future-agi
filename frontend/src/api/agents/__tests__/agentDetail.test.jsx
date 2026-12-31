import { describe, it, expect, vi, beforeEach } from "vitest";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import axios from "src/utils/axios";
import { handleError } from "src/utils/queryErrorHandler";
import {
  CHECK_POLL_MS,
  mapAgentDetail,
  mapVersionDetail,
  pollWhileChecking,
  refreshAfterAgentEnvironmentBuild,
  toRun,
  toVersion,
  toVersionValues,
  useAgentDetail,
  useAgentEnvironments,
  useAgentRuns,
  useAgentVersion,
  useAgentVersionDetail,
  useChangeVersion,
  useDeleteAgent,
  useDiscardVersion,
  useEditAgentConnection,
  useEditVoiceCredentials,
  useRestoreVersion,
  useRetryVersion,
  useSetEnvironmentPolicy,
  useSetObservability,
  useSetProduction,
  useStoredAgent,
} from "../agentDetail";
import { agentKeys } from "../agentKeys";
import { harnessEnvironmentKey } from "src/api/simulate-environments/environment";
import { myEnvironmentsListKey } from "src/api/simulate-environments/environments";
import { environmentVersionsKey } from "src/api/simulate-environments/versions";
import {
  AGENT_ENVIRONMENTS,
  CODE_AGENT_DETAIL,
  CODE_VERSION_DETAIL,
  ENVIRONMENT_RUN,
  HOSTED_AGENT_DETAIL,
  HOSTED_VERSION_DETAIL,
  SIMULATE_RUN,
  STORED_AGENT,
} from "../_fixtures/agentDetail";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn() },
  endpoints: {
    agentDefinitions: {
      detail: (id) => `/simulate/agent-definitions/${id}/`,
      deleteOne: (id) => `/simulate/agent-definitions/${id}/delete/`,
      versionDetail: (id, v) =>
        `/simulate/agent-definitions/${id}/versions/${v}/`,
      edit: (id) => `/simulate/agent-definitions/${id}/edit/`,
      runs: (id) => `/simulate/agent-definitions/${id}/runs/`,
      storedAgent: (id, v) =>
        `/simulate/agent-definitions/${id}/versions/${v}/agent/`,
      retryVersion: (id, v) =>
        `/simulate/agent-definitions/${id}/versions/${v}/retry/`,
      changeVersion: (id) =>
        `/simulate/agent-definitions/${id}/versions/change/`,
      restoreVersion: (id, v) =>
        `/simulate/agent-definitions/${id}/versions/${v}/restore/`,
      productionVersion: (id, v) =>
        `/simulate/agent-definitions/${id}/versions/${v}/production/`,
      discardVersion: (id, v) =>
        `/simulate/agent-definitions/${id}/versions/${v}/discard/`,
      environmentAgentPolicy: (envId) =>
        `/simulate/api/harness-environments/${envId}/agent-policy/`,
    },
  },
}));

vi.mock("src/api/simulate-environments/harnessEnvironments", () => ({
  listHarnessEnvironments: vi.fn(),
}));

const { listHarnessEnvironments } = await import(
  "src/api/simulate-environments/harnessEnvironments"
);

const makeWrapper = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const Wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  Wrapper.propTypes = { children: PropTypes.node };
  return { client, Wrapper };
};

const run = async (hook) => {
  const { Wrapper } = makeWrapper();
  const { result } = renderHook(hook, { wrapper: Wrapper });
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  return result.current.data;
};

const enqueueSnackbar = vi.fn();
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => enqueueSnackbar(...args),
}));

beforeEach(() => {
  axios.get.mockReset();
  axios.put.mockReset();
  listHarnessEnvironments.mockReset();
  enqueueSnackbar.mockReset();
});

describe("toRun", () => {
  it("maps an environment run", () => {
    expect(toRun(ENVIRONMENT_RUN)).toEqual({
      kind: "environment",
      testExecutionId: "68dedb99-42b6-46e7-8e94-b511041fa2cb",
      runTestId: "b741b14e-91c0-403d-81e5-5dd7e40d09c7",
      runTestName: "Uber Voice Agent",
      runNumber: 2,
      status: "completed",
      environment: {
        id: "e5391b8a-156e-46dd-b5a4-4761971f2ccd",
        name: "ride-voice-agent",
      },
      agentVersion: { id: "93956ae6", number: 3 },
      environmentVersion: { id: "7e1c2a90", number: 7 },
      partial: false,
      passed: 3,
      failed: 7,
      errored: 0,
      noScore: 0,
      skipped: 0,
      // The run page's pass rate, as the environment's runs list now shows it: never the
      // trial reliability (33.33) nor the receipt-based `pass_rate`.
      passRate: 30,
      passPassed: 3,
      passMeasured: 10,
      trialsPassed: 3,
      trialsEvaluated: 9,
      trialsInconclusive: 1,
      trialsExcluded: 1,
      scored: 10,
      startedAt: "2026-10-14T11:58:53.368130+00:00",
      completedAt: "2026-10-14T12:27:36.569945+00:00",
    });
  });

  it("maps an old Simulate run with no outcomes", () => {
    const r = toRun(SIMULATE_RUN);
    expect(r.environment).toBeNull();
    expect(r.agentVersion).toBeNull();
    expect(r.environmentVersion).toBeNull();
    expect(r.partial).toBeNull();
    expect(r.passRate).toBeNull();
    expect(r.completedAt).toBeNull();
  });

  // The worked example (2 passes, 1 world error on the linked hosted run, 1
  // unlinked error). The linked world error sits outside both bases; the
  // unlinked error is what tells the two rates apart: counted as failed on the
  // run page (2 of 3), left out of the trial reliability (2 of 2).
  it("reads the run page's pass rate for the worked example, not the trial reliability", () => {
    const r = toRun({
      ...ENVIRONMENT_RUN,
      outcome_passed: null,
      outcome_failed: null,
      pass_rate: null,
      graded_passed: 2,
      graded_measured: 3,
      graded_pass_rate: 66.67,
      trials_passed: 2,
      trials_evaluated: 2,
      trials_inconclusive: 2,
      trials_excluded_not_comparable: 0,
      trial_pass_rate: 100,
    });
    expect([r.passRate, r.passPassed, r.passMeasured]).toEqual([66.67, 2, 3]);
    expect([r.trialsPassed, r.trialsEvaluated, r.trialsExcluded]).toEqual([
      2, 2, 0,
    ]);
  });
});

describe("toVersion", () => {
  it("maps a versions-list row to what a timeline row shows", () => {
    const raw = HOSTED_AGENT_DETAIL.versions.find((v) => v.id === "v2-id");
    expect(toVersion(raw)).toEqual({
      id: "v2-id",
      number: 2,
      label: "v2",
      isActive: true,
      isLatest: true,
      isDraft: false,
      commitMessage: "Shorter greeting",
      createdAt: "2026-10-15T09:00:00Z",
      origin: null,
      check: null,
      checkStep: null,
      checkStartedAt: null,
      checkFailure: null,
      environmentsCount: 0,
      noCodeChangesFrom: null,
      canSettleConnector: false,
      readingEnvironment: null,
      source: null,
      librarySkills: [],
    });
  });

  it("carries the environment still reading a version", () => {
    const raw = {
      ...HOSTED_AGENT_DETAIL.versions[0],
      preflight_status: "passed",
      can_settle_connector: true,
      reading_environment: { id: "env-1", name: "Checkout read" },
    };
    const mapped = toVersion(raw);
    expect(mapped.canSettleConnector).toBe(true);
    expect(mapped.readingEnvironment).toEqual({
      id: "env-1",
      name: "Checkout read",
    });
  });

  it("carries a version's origin, check, environments and source when the list has them", () => {
    const raw = {
      ...HOSTED_AGENT_DETAIL.versions[0],
      origin: "sync",
      preflight_status: "pending",
      environments_count: 2,
      source: {
        kind: "github",
        repository: "acme/agent",
        commit_sha: "a".repeat(40),
      },
    };
    expect(toVersion(raw)).toMatchObject({
      origin: "sync",
      check: "pending",
      environmentsCount: 2,
      source: { kind: "github", repository: "acme/agent" },
    });
  });
});

describe("mapAgentDetail", () => {
  it("knows the active version", () => {
    expect(mapAgentDetail(HOSTED_AGENT_DETAIL).activeVersionId).toBe("v2-id");
  });

  it("maps the header fields", () => {
    expect(mapAgentDetail(CODE_AGENT_DETAIL)).toMatchObject({
      id: CODE_AGENT_DETAIL.id,
      name: "Uber Voice Agent",
      agentKind: "source",
      source: "github",
      assistantId: null,
      environmentCount: 1,
      observabilityEnabled: false,
      createdAt: "2026-10-14T11:50:22.093543Z",
    });
  });

  it("says whether anything still tests the agent, listed or not", () => {
    expect(
      mapAgentDetail({
        ...HOSTED_AGENT_DETAIL,
        environment_count: 0,
        tested_by_environment: true,
      }).testedByEnvironment,
    ).toBe(true);
    expect(mapAgentDetail(HOSTED_AGENT_DETAIL).testedByEnvironment).toBe(false);
  });

  it("copes with an agent that has no versions", () => {
    const a = mapAgentDetail({
      ...HOSTED_AGENT_DETAIL,
      versions: [],
      active_version: null,
      version_count: 0,
    });
    expect(a.activeVersionId).toBeNull();
    expect(a.versionCount).toBe(0);
  });

  it("maps tracingSetup hints and defaults safely when omitted", () => {
    expect(mapAgentDetail(CODE_AGENT_DETAIL).tracingSetup).toBeNull();
    expect(
      mapAgentDetail({
        ...CODE_AGENT_DETAIL,
        tracing_setup: {
          entry: "src/agent.py",
          instrumentor_packages: ["traceAI-langchain", "traceAI-anthropic"],
          github_write_access: false,
          github_app_configured: true,
        },
      }).tracingSetup,
    ).toEqual({
      entry: "src/agent.py",
      instrumentorPackages: ["traceAI-langchain", "traceAI-anthropic"],
      githubWriteAccess: false,
      githubAppConfigured: true,
    });
  });

  it("reports initialCheckStep only while no ready version exists and newest is pending", () => {
    const reading = mapAgentDetail({
      ...CODE_AGENT_DETAIL,
      active_version: null,
      versions: [
        {
          id: "v1",
          version_number: 1,
          preflight_status: "pending",
          check_step: "reading",
        },
      ],
    });
    expect(reading.initialCheckStep).toBe("reading");

    const withReady = mapAgentDetail({
      ...CODE_AGENT_DETAIL,
      versions: [
        {
          id: "v2",
          version_number: 2,
          preflight_status: "pending",
          check_step: "reading",
        },
        {
          id: "v1",
          version_number: 1,
          preflight_status: "passed",
          check_step: null,
        },
      ],
    });
    expect(withReady.initialCheckStep).toBeNull();
  });
});

describe("mapVersionDetail", () => {
  it("maps a code agent's version without the stored Agent", () => {
    const v = mapVersionDetail(CODE_VERSION_DETAIL);
    expect(v.label).toBe("v1");
    expect(v.agentKind).toBe("source");
    expect(v).not.toHaveProperty("agentDetails");
  });

  it("carries what a timeline row shows", () => {
    expect(mapVersionDetail(HOSTED_VERSION_DETAIL)).toMatchObject({
      number: 2,
      isActive: true,
      isLatest: true,
      commitMessage: null,
      createdAt: "2026-10-15T09:00:00Z",
    });
  });

  it("reads a linked version's check the way the list does", () => {
    const failed = {
      ...CODE_VERSION_DETAIL,
      status: "draft",
      preflight_status: "failed",
      check_step: null,
      check_failure: {
        code: "agent_reading_call_limit",
        message: "Stopped after too many steps.",
        retryable: false,
        calls: 61,
        limit: 60,
      },
      environments_count: 2,
    };

    const v = mapVersionDetail(failed);

    expect(v).toMatchObject({
      check: "failed",
      isDraft: true,
      environmentsCount: 2,
      checkFailure: {
        code: "agent_reading_call_limit",
        message: "Stopped after too many steps.",
        retryable: false,
        calls: 61,
        limit: 60,
      },
    });
    expect(v).toMatchObject({ ...toVersion(failed), agentKind: "source" });
  });

  it("keeps a hosted version's snapshot and masked key", () => {
    const v = mapVersionDetail(HOSTED_VERSION_DETAIL);
    expect(v.apiKey).toBe("sk-a...9f2c");
    expect(v.config.provider).toBe("vapi");
  });
});

describe("hooks", () => {
  it("useAgentDetail reads the agent detail", async () => {
    axios.get.mockResolvedValue({ data: HOSTED_AGENT_DETAIL });
    const a = await run(() => useAgentDetail("bf8f"));
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/agent-definitions/bf8f/",
      { signal: expect.any(AbortSignal) },
    );
    expect(a.name).toBe("Northwind Pharmacy");
  });

  it("useAgentDetail unwraps a { result } envelope", async () => {
    axios.get.mockResolvedValue({ data: { result: HOSTED_AGENT_DETAIL } });
    const a = await run(() => useAgentDetail("bf8f"));
    expect(a.name).toBe("Northwind Pharmacy");
  });

  it.each([
    [true, null],
    [false, "reading"],
  ])(
    "useAgentDetail looks again while its first version is checked, when asked (%s)",
    async (pollCheck, after) => {
      const read = (check) => ({
        data: {
          ...CODE_AGENT_DETAIL,
          versions: [
            { id: "v1", version_number: 1, check_step: "reading", ...check },
          ],
        },
      });
      axios.get.mockReset();
      axios.get
        .mockResolvedValueOnce(read({ preflight_status: "pending" }))
        .mockResolvedValue(read({ preflight_status: "passed" }));
      vi.useFakeTimers();
      try {
        const { result, unmount } = renderHook(
          () => useAgentDetail("a1", { pollCheck }),
          { wrapper: makeWrapper().Wrapper },
        );
        await act(() => vi.advanceTimersByTimeAsync(10));
        expect(result.current.data.initialCheckStep).toBe("reading");
        // Once it is ready there is nothing more to wait for.
        await act(() => vi.advanceTimersByTimeAsync(4 * CHECK_POLL_MS));
        expect(result.current.data.initialCheckStep).toBe(after);
        expect(axios.get).toHaveBeenCalledTimes(pollCheck ? 2 : 1);
        unmount();
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it("useAgentRuns reads the agent's recent runs with the limit", async () => {
    axios.get.mockResolvedValue({
      data: { results: [ENVIRONMENT_RUN, SIMULATE_RUN] },
    });
    const runs = await run(() => useAgentRuns("a1", { limit: 15 }));
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/agent-definitions/a1/runs/",
      { params: { limit: 15 }, signal: expect.any(AbortSignal) },
    );
    expect(runs).toEqual([toRun(ENVIRONMENT_RUN), toRun(SIMULATE_RUN)]);
  });

  it("useAgentVersion reads one version", async () => {
    axios.get.mockResolvedValue({ data: HOSTED_VERSION_DETAIL });
    const v = await run(() => useAgentVersion("a1", "v2-id"));
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/agent-definitions/a1/versions/v2-id/",
      { signal: expect.any(AbortSignal) },
    );
    expect(v.apiKey).toBe("sk-a...9f2c");
  });

  it("useAgentVersionDetail shares its read with useAgentVersion", async () => {
    axios.get.mockResolvedValue({ data: HOSTED_VERSION_DETAIL });
    const both = await run(() => {
      const raw = useAgentVersionDetail("a1", "v2-id");
      const mapped = useAgentVersion("a1", "v2-id");
      return { ...mapped, data: mapped.data && [raw.data, mapped.data] };
    });
    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(both).toEqual([
      HOSTED_VERSION_DETAIL,
      mapVersionDetail(HOSTED_VERSION_DETAIL),
    ]);
  });

  it("cancels a version read nobody waits for any more", async () => {
    axios.get.mockReturnValue(new Promise(() => {}));
    const { unmount } = renderHook(() => useAgentVersion("a1", "v2-id"), {
      wrapper: makeWrapper().Wrapper,
    });
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(1));
    const [, { signal }] = axios.get.mock.calls[0];
    expect(signal.aborted).toBe(false);
    unmount();
    expect(signal.aborted).toBe(true);
  });

  it("useAgentEnvironments lists only this agent's environments", async () => {
    listHarnessEnvironments.mockResolvedValue(AGENT_ENVIRONMENTS);
    const envs = await run(() => useAgentEnvironments("a1"));
    expect(listHarnessEnvironments).toHaveBeenCalledWith(
      { agentDefinitionId: "a1", page: 1, limit: 100 },
      { signal: expect.any(AbortSignal) },
    );
    expect(envs).toEqual([
      {
        id: "e5391b8a",
        name: "ride-voice-agent",
        status: "ready",
        agentVersion: { id: "93956ae6", number: 3 },
        policy: "follow",
        lastRun: toRun(ENVIRONMENT_RUN),
      },
      {
        id: "e9999999",
        name: "Refund edge cases",
        status: "failed",
        agentVersion: null,
        policy: "follow",
        lastRun: null,
      },
    ]);
  });

  it("useAgentEnvironments reads every page, so no environment falls off the tab", async () => {
    const [first, second] = AGENT_ENVIRONMENTS.results;
    const pages = {
      1: { ...AGENT_ENVIRONMENTS, total_pages: 2, results: [first] },
      // A build that started meanwhile pushed the first row onto this page too.
      2: { ...AGENT_ENVIRONMENTS, total_pages: 2, results: [first, second] },
    };
    listHarnessEnvironments.mockImplementation(({ page }) =>
      Promise.resolve(pages[page]),
    );
    const envs = await run(() => useAgentEnvironments("a1"));
    expect(listHarnessEnvironments.mock.calls.map(([args]) => args)).toEqual([
      { agentDefinitionId: "a1", page: 1, limit: 100 },
      { agentDefinitionId: "a1", page: 2, limit: 100 },
    ]);
    expect(envs.map((env) => env.id)).toEqual(["e5391b8a", "e9999999"]);
  });

  it("useStoredAgent reads the version's stored Agent", async () => {
    axios.get.mockResolvedValue({ data: STORED_AGENT });
    const s = await run(() => useStoredAgent("a1", "v1", { enabled: true }));
    expect(axios.get).toHaveBeenCalledWith(
      "/simulate/agent-definitions/a1/versions/v1/agent/",
      { signal: expect.any(AbortSignal) },
    );
    expect(s.setupStale).toBe(false);
    expect(s.agent.name).toBe("uber_voice_agent");
    expect(s.sdkVersion).toBe("0.2.3");
    expect(s.storedAt).toBe("2026-10-14T11:50:22.212003Z");
  });

  it("useStoredAgent reads a 404 as nothing stored for the version", async () => {
    axios.get.mockRejectedValue({
      statusCode: 404,
      code: "not_found",
      message: "Agent not stored for this version",
    });
    expect(await run(() => useStoredAgent("a1", "v1", { enabled: true }))).toBe(
      null,
    );
  });

  it("useStoredAgent reports any other failure", async () => {
    axios.get.mockRejectedValue({ statusCode: 500, message: "boom" });
    const { Wrapper } = makeWrapper();
    const { result } = renderHook(
      () => useStoredAgent("a1", "v1", { enabled: true }),
      { wrapper: Wrapper },
    );
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error.message).toBe("boom");
  });

  it("useStoredAgent doesn't call when disabled", async () => {
    const { Wrapper } = makeWrapper();
    renderHook(() => useStoredAgent("a1", "v1", { enabled: false }), {
      wrapper: Wrapper,
    });
    await new Promise((r) => setTimeout(r, 20));
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("useSetObservability sends only the switch and refetches the agent", async () => {
    axios.put.mockResolvedValue({ data: { message: "ok" } });
    const { client, Wrapper } = makeWrapper();
    const spy = vi.spyOn(client, "invalidateQueries");
    const { result } = renderHook(() => useSetObservability("a1"), {
      wrapper: Wrapper,
    });
    await act(() => result.current.mutateAsync({ enabled: true }));
    expect(axios.put).toHaveBeenCalledWith(
      "/simulate/agent-definitions/a1/edit/",
      {
        observability_enabled: true,
      },
    );
    expect(spy).toHaveBeenCalledWith({ queryKey: ["agents", "detail", "a1"] });
  });

  it("useEditAgentConnection marks errors as handled so global MutationCache does not toast duplicates", async () => {
    const failure = {
      statusCode: 400,
      result:
        "Enter the API key again to change where the endpoint URL connects.",
    };
    axios.put.mockRejectedValueOnce(failure);
    const client = new QueryClient({
      mutationCache: new MutationCache({ onError: handleError }),
      defaultOptions: { mutations: { retry: false } },
    });
    const Wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    Wrapper.propTypes = { children: PropTypes.node };

    const { result } = renderHook(() => useEditAgentConnection("a1"), {
      wrapper: Wrapper,
    });

    await expect(
      act(() =>
        result.current.mutateAsync({
          websocket_url: "https://api.example.com/v1/chat",
        }),
      ),
    ).rejects.toEqual(failure);
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });
});

describe("useDeleteAgent", () => {
  it("drops every cache read for the deleted agent and keeps the others", async () => {
    axios.delete.mockResolvedValue({ data: {} });
    const { client, Wrapper } = makeWrapper();
    const gone = [
      ["agents", "detail", "a1"],
      ["agents", "version", "a1", "v1"],
      ["agents", "environments", "a1"],
      ["agents", "runs", "a1", 15],
      ["agents", "stored-agent", "a1", "v1"],
      ["agents", "build-preflight", "a1", null],
      ["agent-definition-versions", "a1"],
      ["agents", "code", "tree", "a1", "v1"],
      ["agents", "code", "file", "a1", "v1", "main.py"],
    ];
    const kept = [
      ["agents", "runs", "a2", 15],
      ["agents", "code", "tree", "a2", "v1"],
    ];
    [...gone, ...kept].forEach((queryKey) =>
      client.setQueryData(queryKey, { cached: true }),
    );
    const { result } = renderHook(() => useDeleteAgent("a1"), {
      wrapper: Wrapper,
    });
    await act(() => result.current.mutateAsync());
    gone.forEach((queryKey) =>
      expect(client.getQueryData(queryKey)).toBeUndefined(),
    );
    kept.forEach((queryKey) =>
      expect(client.getQueryData(queryKey)).toEqual({ cached: true }),
    );
  });
});

describe("useRetryVersion", () => {
  it("marks the agent's version logs stale and leaves another agent's alone", async () => {
    axios.post.mockResolvedValue({ data: {} });
    const { client, Wrapper } = makeWrapper();
    const own = ["sandbox-logs", "agent-version", "a1", "v1", {}];
    const ownOther = ["sandbox-logs", "agent-version", "a1", "v2", {}];
    const other = ["sandbox-logs", "agent-version", "a2", "v1", {}];
    [own, ownOther, other].forEach((queryKey) =>
      client.setQueryData(queryKey, { live: false }),
    );
    const { result } = renderHook(() => useRetryVersion("a1"), {
      wrapper: Wrapper,
    });

    await act(() => result.current.mutateAsync({ versionId: "v1" }));

    expect(axios.post).toHaveBeenCalledWith(
      "/simulate/agent-definitions/a1/versions/v1/retry/",
      {},
    );
    expect(client.getQueryState(own).isInvalidated).toBe(true);
    expect(client.getQueryState(ownOther).isInvalidated).toBe(true);
    expect(client.getQueryState(other).isInvalidated).toBe(false);
  });
});

describe("pollWhileChecking", () => {
  const query = (...pages) => ({
    state: { data: { pages: pages.map((results) => ({ results })) } },
  });

  it("polls while any loaded version is still being checked", () => {
    expect(
      pollWhileChecking(
        query(
          [{ preflight_status: "passed" }],
          [{ preflight_status: "pending" }],
        ),
      ),
    ).toBe(CHECK_POLL_MS);
  });

  it("stops once no version is being checked", () => {
    expect(
      pollWhileChecking(
        query([{ preflight_status: "passed" }, { preflight_status: null }]),
      ),
    ).toBe(false);
    expect(pollWhileChecking({ state: {} })).toBe(false);
  });
});

describe("toVersionValues", () => {
  it("reads the groups a version needs one of and the ones it lacks", () => {
    const values = toVersionValues({
      names: [{ name: "OPENAI_API_KEY", required: false }],
      missing_required_names: [],
      required_choices: [["AGENTCC_API_KEY", "OPENAI_API_KEY"]],
      missing_required_choices: [["A_KEY", "B_KEY"]],
      made_by_environment: [],
    });

    expect(values.requiredChoices).toEqual([
      ["AGENTCC_API_KEY", "OPENAI_API_KEY"],
    ]);
    expect(values.missingRequiredChoices).toEqual([["A_KEY", "B_KEY"]]);
  });

  it("reads no groups from an older backend", () => {
    const values = toVersionValues({ names: [], missing_required_names: [] });

    expect(values.requiredChoices).toEqual([]);
    expect(values.missingRequiredChoices).toEqual([]);
  });
});

describe("Agent Tab mutations -> Environment Tab cache invalidation", () => {
  const seedEnvCaches = (client) => {
    const env1 = harnessEnvironmentKey("env-1");
    const env2 = harnessEnvironmentKey("env-2");
    const ver1 = environmentVersionsKey("env-1");
    const ver2 = environmentVersionsKey("env-2");
    const list = [...myEnvironmentsListKey(), { page: 1, limit: 25 }];
    [env1, env2, ver1, ver2, list].forEach((key) =>
      client.setQueryData(key, { cached: true }),
    );
    return { env1, env2, ver1, ver2, list };
  };

  it("useSetEnvironmentPolicy invalidates target environment detail, versions, and environments list only", async () => {
    axios.post.mockResolvedValue({ data: { policy: "pinned" } });
    const { client, Wrapper } = makeWrapper();
    const { env1, env2, ver1, ver2, list } = seedEnvCaches(client);

    const { result } = renderHook(() => useSetEnvironmentPolicy("a1"), {
      wrapper: Wrapper,
    });
    await act(() =>
      result.current.mutateAsync({
        environmentId: "env-1",
        policy: "pinned",
        versionId: "v2",
      }),
    );

    expect(client.getQueryState(env1)?.isInvalidated).toBe(true);
    expect(client.getQueryState(ver1)?.isInvalidated).toBe(true);
    expect(client.getQueryState(list)?.isInvalidated).toBe(true);
    expect(client.getQueryState(env2)?.isInvalidated).toBe(false);
    expect(client.getQueryState(ver2)?.isInvalidated).toBe(false);
  });

  it.each([
    [
      "useSetProduction",
      (id) => useSetProduction(id),
      { versionId: "v2" },
      "post",
    ],
    [
      "useChangeVersion",
      (id) => useChangeVersion(id),
      { kind: "manual", prompt: "Updated" },
      "post",
    ],
    [
      "useRestoreVersion",
      (id) => useRestoreVersion(id),
      { versionId: "v1" },
      "post",
    ],
    [
      "useDiscardVersion",
      (id) => useDiscardVersion(id),
      { versionId: "v2" },
      "post",
    ],
    [
      "useRetryVersion",
      (id) => useRetryVersion(id),
      { versionId: "v2" },
      "post",
    ],
    [
      "useEditAgentConnection",
      (id) => useEditAgentConnection(id),
      { websocket_url: "https://example.com/chat" },
      "put",
    ],
    [
      "useEditVoiceCredentials",
      (id) => useEditVoiceCredentials(id),
      { api_key: "test-key" },
      "put",
    ],
  ])(
    "%s invalidates Environment Tab detail, versions, and environments list caches",
    async (_name, hookFn, vars, method) => {
      axios[method].mockResolvedValue({ data: { ok: true } });
      const { client, Wrapper } = makeWrapper();
      const { env1, env2, ver1, ver2, list } = seedEnvCaches(client);

      const { result } = renderHook(() => hookFn("a1"), { wrapper: Wrapper });
      await act(() => result.current.mutateAsync(vars));

      [env1, env2, ver1, ver2, list].forEach((key) =>
        expect(client.getQueryState(key)?.isInvalidated).toBe(true),
      );
    },
  );

  it("useSetProduction invalidates the Connected Agents list", async () => {
    axios.post.mockResolvedValue({ data: { ok: true } });
    const { client, Wrapper } = makeWrapper();
    client.setQueryData(agentKeys.connected, { cached: true });

    const { result } = renderHook(() => useSetProduction("a1"), {
      wrapper: Wrapper,
    });
    await act(() => result.current.mutateAsync({ versionId: "v2" }));

    expect(client.getQueryState(agentKeys.connected)?.isInvalidated).toBe(true);
  });

  it("refreshAfterAgentEnvironmentBuild invalidates agent detail, environments, connected, versions, and my environments list", async () => {
    const { client } = makeWrapper();
    const keys = [
      agentKeys.detail("a1"),
      agentKeys.environments("a1"),
      agentKeys.connected,
      agentKeys.versionList("a1"),
      [...myEnvironmentsListKey(), { page: 1, limit: 25 }],
    ];
    keys.forEach((key) => client.setQueryData(key, { cached: true }));

    await refreshAfterAgentEnvironmentBuild(client, "a1");

    keys.forEach((key) =>
      expect(client.getQueryState(key)?.isInvalidated).toBe(true),
    );
  });
});
