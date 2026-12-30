import { describe, it, expect, vi, beforeEach } from "vitest";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const socketState = vi.hoisted(() => ({
  connected: false,
  subscriptions: [],
}));

vi.mock("src/hooks/useEpochSocket", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    usePageVisible: () => true,
    useEpochSocket: (opts) => {
      socketState.subscriptions.push(opts);
      return {
        connected: socketState.connected,
        workspaceConnected: socketState.connected,
      };
    },
  };
});

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), put: vi.fn(), post: vi.fn(), delete: vi.fn() },
  endpoints: {
    agentDefinitions: {
      detail: (id) => `/simulate/agent-definitions/${id}/`,
      runs: (id) => `/simulate/agent-definitions/${id}/runs/`,
    },
  },
}));

vi.mock("src/api/simulate-environments/harnessEnvironments", () => ({
  listHarnessEnvironments: vi.fn(),
}));

const axios = (await import("src/utils/axios")).default;
const { listHarnessEnvironments } = await import(
  "src/api/simulate-environments/harnessEnvironments"
);
const { ENVIRONMENT_UPDATE_RESOURCE, MIN_FALLBACK_POLL_MS } = await import(
  "src/hooks/useEnvironmentStatusSocket"
);
const { PARKED_REFETCH_MS } = await import(
  "src/api/simulate-environments/environmentStatus"
);
const { useAgentDetail, useAgentEnvironments, useAgentRuns } = await import(
  "../agentDetail"
);
const { agentKeys } = await import("../agentKeys");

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

const latestEnabledSub = () =>
  [...socketState.subscriptions].reverse().find((s) => s.enabled);

beforeEach(() => {
  socketState.connected = false;
  socketState.subscriptions = [];
  axios.get.mockReset();
  listHarnessEnvironments.mockReset();
});

describe("useAgentEnvironments live updates", () => {
  it("subscribes to workspace WS events and invalidates on harness_job, simulation_run, versioning, source_review, and benchmark_import", async () => {
    socketState.connected = true;
    listHarnessEnvironments.mockResolvedValue({
      count: 1,
      total_pages: 1,
      results: [
        {
          id: "env-1",
          name: "Checkout",
          status: "building",
          stage: "generating_scenarios",
          agent_version: null,
          agent_policy: "follow",
          last_run: null,
        },
      ],
    });
    const { client, Wrapper } = makeWrapper();
    const invalidate = vi.spyOn(client, "invalidateQueries");

    const { result } = renderHook(() => useAgentEnvironments("a1"), {
      wrapper: Wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    const sub = latestEnabledSub();
    expect(sub).toBeTruthy();

    act(() => {
      sub.onEvent({
        type: "environment_update",
        data: { resource: ENVIRONMENT_UPDATE_RESOURCE.RUN_ASK },
      });
    });
    await new Promise((r) => setTimeout(r, 300));
    expect(invalidate).not.toHaveBeenCalled();

    for (const resource of [
      ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB,
      ENVIRONMENT_UPDATE_RESOURCE.SIMULATION_RUN,
      ENVIRONMENT_UPDATE_RESOURCE.VERSIONING,
      ENVIRONMENT_UPDATE_RESOURCE.SOURCE_REVIEW,
      ENVIRONMENT_UPDATE_RESOURCE.BENCHMARK_IMPORT,
    ]) {
      invalidate.mockClear();
      act(() => {
        sub.onEvent({ type: "environment_update", data: { resource } });
      });
      await waitFor(() =>
        expect(invalidate).toHaveBeenCalledWith({
          queryKey: agentKeys.environments("a1"),
        }),
      );
      if (resource === ENVIRONMENT_UPDATE_RESOURCE.SIMULATION_RUN) {
        expect(invalidate).not.toHaveBeenCalledWith({
          queryKey: agentKeys.detail("a1"),
        });
      } else {
        expect(invalidate).toHaveBeenCalledWith({
          queryKey: agentKeys.detail("a1"),
        });
      }
    }

    const query = client
      .getQueryCache()
      .find({ queryKey: agentKeys.environments("a1") });
    expect(query.options.refetchInterval(query)).toBe(false);
  });

  const { HARNESS_JOB, SIMULATION_RUN } = ENVIRONMENT_UPDATE_RESOURCE;
  const COMPLETED_RUN = {
    kind: "environment",
    test_execution_id: "ex-1",
    run_test_id: "rt-1",
    run_number: 1,
    status: "completed",
  };

  const reloadsAfter = async (data, { lastRun }) => {
    socketState.connected = true;
    listHarnessEnvironments.mockResolvedValue({
      count: 1,
      total_pages: 1,
      results: [
        {
          id: "env-1",
          name: "Checkout",
          status: "completed",
          stage: "completed",
          agent_version: null,
          agent_policy: "follow",
          last_run: lastRun,
        },
      ],
    });
    const { client, Wrapper } = makeWrapper();
    const { result } = renderHook(() => useAgentEnvironments("a1"), {
      wrapper: Wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    const invalidate = vi.spyOn(client, "invalidateQueries");
    await act(async () => {
      latestEnabledSub().onEvent({ type: "environment_update", data });
      await new Promise((r) => setTimeout(r, 300));
    });
    const keyMatches = (expected) =>
      invalidate.mock.calls.filter(
        ([arg]) => JSON.stringify(arg?.queryKey) === JSON.stringify(expected),
      ).length;
    return {
      environments: keyMatches(agentKeys.environments("a1")),
      detail: keyMatches(agentKeys.detail("a1")),
    };
  };

  it.each([
    [
      "a finished call",
      {
        resource: SIMULATION_RUN,
        environment_id: "env-9",
        run_test_id: "rt-9",
        test_execution_id: "ex-9",
      },
    ],
    [
      "a graded call",
      {
        resource: SIMULATION_RUN,
        run_test_id: "rt-9",
        test_execution_id: "ex-9",
        call_execution_id: "call-9",
      },
    ],
    [
      "run progress",
      {
        resource: HARNESS_JOB,
        environment_id: "env-9",
        job_id: "run-9",
        run_test_id: "rt-9",
        test_execution_id: "ex-9",
      },
    ],
  ])(
    "keeps the list when another agent's environment sends %s",
    async (_, event) => {
      expect(await reloadsAfter(event, { lastRun: COMPLETED_RUN })).toEqual({
        environments: 0,
        detail: 0,
      });
    },
  );

  it("keeps the list for another environment's run while its own has never run", async () => {
    const event = {
      resource: SIMULATION_RUN,
      environment_id: "env-9",
      run_test_id: "rt-9",
      test_execution_id: "ex-9",
    };
    expect(await reloadsAfter(event, { lastRun: null })).toEqual({
      environments: 0,
      detail: 0,
    });
  });

  const LIFECYCLE_EVENTS = [
    ["build", { resource: HARNESS_JOB, job_id: "env-9" }],
    ["version change", { resource: ENVIRONMENT_UPDATE_RESOURCE.VERSIONING }],
    ["source review", { resource: ENVIRONMENT_UPDATE_RESOURCE.SOURCE_REVIEW }],
    [
      "benchmark import",
      { resource: ENVIRONMENT_UPDATE_RESOURCE.BENCHMARK_IMPORT },
    ],
  ];

  it.each(LIFECYCLE_EVENTS)(
    "reloads nothing for another agent's %s",
    async (_, event) => {
      const data = {
        ...event,
        environment_id: "env-9",
        agent_definition_id: "a2",
      };
      expect(await reloadsAfter(data, { lastRun: COMPLETED_RUN })).toEqual({
        environments: 0,
        detail: 0,
      });
    },
  );

  it.each(LIFECYCLE_EVENTS)(
    "reloads the list and the detail for its own %s",
    async (_, event) => {
      const data = {
        ...event,
        environment_id: "env-9",
        agent_definition_id: "a1",
      };
      expect(await reloadsAfter(data, { lastRun: COMPLETED_RUN })).toEqual({
        environments: 1,
        detail: 1,
      });
    },
  );

  it("reloads both when a listed environment now names another agent", async () => {
    const event = {
      resource: HARNESS_JOB,
      environment_id: "env-1",
      job_id: "env-1",
      agent_definition_id: "a2",
    };
    expect(await reloadsAfter(event, { lastRun: COMPLETED_RUN })).toEqual({
      environments: 1,
      detail: 1,
    });
  });

  it.each([
    [
      "a new run of an environment that ran before",
      {
        resource: SIMULATION_RUN,
        run_test_id: "rt-1",
        test_execution_id: "ex-2",
      },
      COMPLETED_RUN,
      0,
    ],
    [
      "the first run of an environment",
      {
        resource: HARNESS_JOB,
        environment_id: "env-1",
        job_id: "run-1",
        run_test_id: "rt-1",
        test_execution_id: "ex-1",
      },
      null,
      0,
    ],
    [
      "a first run that names only its run test",
      {
        resource: SIMULATION_RUN,
        run_test_id: "rt-1",
        test_execution_id: "ex-1",
      },
      null,
      0,
    ],
    [
      "a new build",
      { resource: HARNESS_JOB, environment_id: "env-2", job_id: "env-2" },
      COMPLETED_RUN,
      1,
    ],
    [
      "an environment deletion or status update",
      {
        resource: HARNESS_JOB,
        environment_id: "env-1",
        job_id: "env-1",
        state: "completed",
      },
      COMPLETED_RUN,
      1,
    ],
  ])(
    "reloads the list for %s and only refreshes agent detail for environment lifecycle events",
    async (_, event, lastRun, expectedDetailReloads) => {
      expect(await reloadsAfter(event, { lastRun })).toEqual({
        environments: 1,
        detail: expectedDetailReloads,
      });
    },
  );

  it("still refreshes agent detail when an environment change is coalesced with a trailing run event", async () => {
    socketState.connected = true;
    listHarnessEnvironments.mockResolvedValue({
      count: 1,
      total_pages: 1,
      results: [
        {
          id: "env-1",
          name: "Checkout",
          status: "completed",
          stage: "completed",
          agent_version: null,
          agent_policy: "follow",
          last_run: COMPLETED_RUN,
        },
      ],
    });
    const { client, Wrapper } = makeWrapper();
    const { result } = renderHook(() => useAgentEnvironments("a1"), {
      wrapper: Wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    const invalidate = vi.spyOn(client, "invalidateQueries");
    const sub = latestEnabledSub();

    await act(async () => {
      sub.onEvent({
        type: "environment_update",
        data: {
          resource: HARNESS_JOB,
          environment_id: "env-1",
          job_id: "env-1",
        },
      });
      sub.onEvent({
        type: "environment_update",
        data: {
          resource: SIMULATION_RUN,
          environment_id: "env-1",
          run_test_id: "rt-1",
          test_execution_id: "ex-2",
        },
      });
      await new Promise((r) => setTimeout(r, 300));
    });

    expect(invalidate).toHaveBeenCalledWith({
      queryKey: agentKeys.environments("a1"),
    });
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: agentKeys.detail("a1"),
    });

    invalidate.mockClear();
    await act(async () => {
      sub.onEvent({
        type: "environment_update",
        data: {
          resource: SIMULATION_RUN,
          environment_id: "env-1",
          run_test_id: "rt-1",
          test_execution_id: "ex-3",
        },
      });
      await new Promise((r) => setTimeout(r, 300));
    });

    expect(invalidate).toHaveBeenCalledWith({
      queryKey: agentKeys.environments("a1"),
    });
    expect(invalidate).not.toHaveBeenCalledWith({
      queryKey: agentKeys.detail("a1"),
    });
  });

  it("refreshes both environments and agent detail on socket reconnect so cross-tab count stays in sync", async () => {
    socketState.connected = true;
    listHarnessEnvironments
      .mockResolvedValueOnce({
        count: 1,
        total_pages: 1,
        results: [
          {
            id: "env-1",
            name: "Checkout",
            status: "completed",
            stage: "completed",
            agent_version: null,
            agent_policy: "follow",
            last_run: null,
          },
        ],
      })
      .mockResolvedValue({ count: 0, total_pages: 1, results: [] });

    axios.get
      .mockResolvedValueOnce({
        data: {
          id: "a1",
          agent_name: "Support Bot",
          version_count: 1,
          environment_count: 1,
          tested_by_environment: true,
        },
      })
      .mockResolvedValue({
        data: {
          id: "a1",
          agent_name: "Support Bot",
          version_count: 1,
          environment_count: 0,
          tested_by_environment: false,
        },
      });

    const { Wrapper } = makeWrapper();
    const { result } = renderHook(
      () => ({
        detail: useAgentDetail("a1"),
        envs: useAgentEnvironments("a1"),
      }),
      { wrapper: Wrapper },
    );

    await waitFor(() => {
      expect(result.current.detail.data?.environmentCount).toBe(1);
      expect(result.current.envs.data).toHaveLength(1);
    });

    act(() => {
      latestEnabledSub().onEvent({ type: "reconnected" });
    });

    await waitFor(() => {
      expect(result.current.envs.data).toEqual([]);
      expect(result.current.detail.data?.environmentCount).toBe(0);
    });
  });

  it("updates agent detail environmentCount live when a linked environment is deleted over WS", async () => {
    socketState.connected = true;
    listHarnessEnvironments
      .mockResolvedValueOnce({
        count: 1,
        total_pages: 1,
        results: [
          {
            id: "env-1",
            name: "Checkout",
            status: "completed",
            stage: "completed",
            agent_version: null,
            agent_policy: "follow",
            last_run: null,
          },
        ],
      })
      .mockResolvedValue({ count: 0, total_pages: 1, results: [] });

    axios.get
      .mockResolvedValueOnce({
        data: {
          id: "a1",
          agent_name: "Support Bot",
          version_count: 1,
          environment_count: 1,
          tested_by_environment: true,
        },
      })
      .mockResolvedValue({
        data: {
          id: "a1",
          agent_name: "Support Bot",
          version_count: 1,
          environment_count: 0,
          tested_by_environment: false,
        },
      });

    const { Wrapper } = makeWrapper();
    const { result } = renderHook(
      () => ({
        detail: useAgentDetail("a1"),
        envs: useAgentEnvironments("a1"),
      }),
      { wrapper: Wrapper },
    );

    await waitFor(() => {
      expect(result.current.detail.data?.environmentCount).toBe(1);
      expect(result.current.envs.data).toHaveLength(1);
    });

    await act(async () => {
      latestEnabledSub().onEvent({
        type: "environment_update",
        data: {
          resource: HARNESS_JOB,
          environment_id: "env-1",
          job_id: "env-1",
          state: "completed",
        },
      });
      await new Promise((r) => setTimeout(r, 300));
    });

    await waitFor(() => {
      expect(result.current.envs.data).toEqual([]);
      expect(result.current.detail.data?.environmentCount).toBe(0);
      expect(result.current.detail.data?.testedByEnvironment).toBe(false);
    });
  });

  it("polls while disconnected for active builds, parked builds, and active last_run, and stops once all finish", async () => {
    socketState.connected = false;
    listHarnessEnvironments.mockResolvedValue({
      count: 1,
      total_pages: 1,
      results: [
        {
          id: "env-1",
          name: "Checkout",
          status: "building",
          stage: "generating_scenarios",
          agent_version: null,
          agent_policy: "follow",
          last_run: null,
        },
      ],
    });
    const { client, Wrapper } = makeWrapper();
    const { result } = renderHook(() => useAgentEnvironments("a1"), {
      wrapper: Wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    const query = client
      .getQueryCache()
      .find({ queryKey: agentKeys.environments("a1") });
    expect(query.options.refetchInterval(query)).toBe(10_000);

    act(() => {
      client.setQueryData(agentKeys.environments("a1"), {
        results: [
          {
            id: "env-1",
            status: "awaiting_approval",
            stage: "awaiting_approval",
            source_kind: "github",
            last_run: null,
          },
        ],
      });
    });
    expect(query.options.refetchInterval(query)).toBe(PARKED_REFETCH_MS);

    act(() => {
      client.setQueryData(agentKeys.environments("a1"), {
        results: [
          {
            id: "env-1",
            status: "completed",
            stage: "completed",
            last_run: { test_execution_id: "ex-1", status: "Evaluating" },
          },
        ],
      });
    });
    expect(query.options.refetchInterval(query)).toBe(MIN_FALLBACK_POLL_MS);

    act(() => {
      client.setQueryData(agentKeys.environments("a1"), {
        results: [
          {
            id: "env-1",
            status: "completed",
            stage: "completed",
            last_run: { test_execution_id: "ex-1", status: "Completed" },
          },
        ],
      });
    });
    expect(query.options.refetchInterval(query)).toBe(false);
  });

  it("does not enable the socket when disabled", () => {
    const { Wrapper } = makeWrapper();
    renderHook(() => useAgentEnvironments("a1", { enabled: false }), {
      wrapper: Wrapper,
    });
    expect(latestEnabledSub()).toBeUndefined();
  });
});

describe("useAgentRuns live updates", () => {
  it("invalidates on simulation_run and harness_job WS events and stops polling when connected", async () => {
    socketState.connected = true;
    axios.get.mockResolvedValue({
      data: {
        results: [
          {
            kind: "environment",
            test_execution_id: "ex-1",
            run_test_id: "rt-1",
            run_number: 1,
            status: "Running",
          },
        ],
      },
    });
    const { client, Wrapper } = makeWrapper();
    const invalidate = vi.spyOn(client, "invalidateQueries");

    const { result } = renderHook(() => useAgentRuns("a1", { limit: 5 }), {
      wrapper: Wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    const sub = latestEnabledSub();
    expect(sub).toBeTruthy();

    act(() => {
      sub.onEvent({
        type: "environment_update",
        data: { resource: ENVIRONMENT_UPDATE_RESOURCE.VERSIONING },
      });
    });
    await new Promise((r) => setTimeout(r, 300));
    expect(invalidate).not.toHaveBeenCalled();

    for (const resource of [
      ENVIRONMENT_UPDATE_RESOURCE.SIMULATION_RUN,
      ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB,
    ]) {
      invalidate.mockClear();
      act(() => {
        sub.onEvent({ type: "environment_update", data: { resource } });
      });
      await waitFor(() =>
        expect(invalidate).toHaveBeenCalledWith({
          queryKey: agentKeys.runs("a1"),
        }),
      );
    }

    const query = client
      .getQueryCache()
      .find({ queryKey: [...agentKeys.runs("a1"), 5] });
    expect(query.options.refetchInterval(query)).toBe(false);
  });

  it("polls while disconnected for active runs and stops once every run finishes", async () => {
    socketState.connected = false;
    axios.get.mockResolvedValue({
      data: {
        results: [
          {
            kind: "environment",
            test_execution_id: "ex-1",
            run_test_id: "rt-1",
            run_number: 1,
            status: "Evaluating",
          },
        ],
      },
    });
    const { client, Wrapper } = makeWrapper();
    const { result } = renderHook(() => useAgentRuns("a1", { limit: 5 }), {
      wrapper: Wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    const query = client
      .getQueryCache()
      .find({ queryKey: [...agentKeys.runs("a1"), 5] });
    expect(query.options.refetchInterval(query)).toBe(MIN_FALLBACK_POLL_MS);

    act(() => {
      client.setQueryData([...agentKeys.runs("a1"), 5], {
        results: [
          {
            kind: "environment",
            test_execution_id: "ex-1",
            run_test_id: "rt-1",
            run_number: 1,
            status: "Completed",
          },
        ],
      });
    });
    expect(query.options.refetchInterval(query)).toBe(false);
  });
});
