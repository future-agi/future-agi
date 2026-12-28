import type { ReactNode } from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const get = vi.hoisted(() => vi.fn());
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal<typeof import("src/utils/axios")>()),
  default: { get },
}));

import { useRunPassRules } from "src/api/rl-training/runDetail";
import { useTrainingRun } from "src/api/rl-training/trainingRuns";
import { useHarnessJob } from "../environment";
import {
  myEnvironmentsListKey,
  myEnvironmentsQueryKey,
  useMyEnvironments,
} from "../environments";
import { useRlTrainingRuns } from "../rlTraining";
import { useRunCalls } from "../runCalls";
import {
  useCallExecutionV3Detail,
  useCallWorkers,
  useRunDetail,
} from "../runDetail";
import { useEnvironmentRuns, useRunFilterIndex } from "../runs";
import { useHarnessScenarios, useScenarioCoverage } from "../scenariosHooks";
import { useEnvironmentVersions } from "../versions";

const ENV = { id: "env-1", platform: { runTestId: "rt-1" } };
const NO_LOCAL_RUNS = { runs: [] };
const SCENARIO_LIST = { jobId: "env-1", groupBy: "", ordering: "" };
const inFlight = () => new Promise(() => {});

let client: QueryClient;
const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={client}>
    <MemoryRouter>{children}</MemoryRouter>
  </QueryClientProvider>
);

const signalsSent = (): AbortSignal[] =>
  get.mock.calls.map(([, config]) => config?.signal);

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  get.mockReset().mockImplementation(inFlight);
});

describe("reads cancelled when their last screen leaves", () => {
  it.each([
    ["the environments list", () => useMyEnvironments()],
    ["an environment's runs", () => useEnvironmentRuns(ENV, NO_LOCAL_RUNS)],
    ["the runs filter index", () => useRunFilterIndex(ENV, NO_LOCAL_RUNS)],
    ["a run's calls", () => useRunCalls("run-1")],
    ["a run's header", () => useRunDetail("rt-1", "run-1")],
    ["a call's detail", () => useCallExecutionV3Detail("call-1")],
    ["a call's workers", () => useCallWorkers("call-1")],
    ["a builder job", () => useHarnessJob("env-1")],
    ["the scenarios list", () => useHarnessScenarios(SCENARIO_LIST)],
    ["the scenario coverage", () => useScenarioCoverage("env-1")],
    ["the versions", () => useEnvironmentVersions("env-1")],
    ["the training tab's runs", () => useRlTrainingRuns("env-1")],
    ["a training run", () => useTrainingRun("env-1", "tr_1")],
    ["a training run's rules", () => useRunPassRules("env-1", "tr_1")],
  ])("%s", async (_name, useRead: () => unknown) => {
    const { unmount } = renderHook(() => useRead(), { wrapper });
    await waitFor(() => expect(get).toHaveBeenCalled());
    signalsSent().forEach((signal) => {
      expect(signal).toBeInstanceOf(AbortSignal);
      expect(signal.aborted).toBe(false);
    });

    unmount();
    expect(signalsSent().every((signal) => signal.aborted)).toBe(true);
  });

  it("is not cancelled while another screen still shows it", async () => {
    const first = renderHook(() => useMyEnvironments(), { wrapper });
    const second = renderHook(() => useMyEnvironments(), { wrapper });
    await waitFor(() => expect(get).toHaveBeenCalledOnce());

    first.unmount();
    expect(signalsSent()[0].aborted).toBe(false);
    second.unmount();
    expect(signalsSent()[0].aborted).toBe(true);
  });

  it("keeps the page it had, and reads it again on coming back", async () => {
    const pageOf = (count: number) => ({ data: { count, results: [] } });
    get.mockResolvedValueOnce(pageOf(1));
    const first = renderHook(() => useMyEnvironments(), { wrapper });
    await waitFor(() => expect(first.result.current.isSuccess).toBe(true));

    act(() => {
      client.invalidateQueries({ queryKey: myEnvironmentsListKey() });
    });
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2));
    first.unmount();
    expect(client.getQueryState(myEnvironmentsQueryKey())).toMatchObject({
      status: "success",
      fetchStatus: "idle",
      isInvalidated: true,
      data: { count: 1 },
    });

    get.mockResolvedValueOnce(pageOf(2));
    renderHook(() => useMyEnvironments(), { wrapper });
    await waitFor(() =>
      expect(client.getQueryData(myEnvironmentsQueryKey())).toMatchObject({
        count: 2,
      }),
    );
    expect(get).toHaveBeenCalledTimes(3);
  });
});

describe("a builder job read a page at a time", () => {
  it("sends the signal with every page, and stops when it is aborted", async () => {
    const event = (sequence: number) => ({
      event_id: `e${sequence}`,
      sequence,
    });
    const job = (events: object[], events_has_newer = false) => ({
      data: {
        status: { stage: "completed" },
        conversation: {
          conversation_id: "c1",
          messages: [],
          events,
          events_has_newer,
        },
      },
    });
    get.mockResolvedValueOnce(job([event(1)]));
    const { result, unmount } = renderHook(() => useHarnessJob("env-1"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    get.mockResolvedValueOnce(job([event(2)], true));
    act(() => {
      result.current.refetch();
    });
    await waitFor(() => expect(get).toHaveBeenCalledTimes(3));
    const [, second, third] = signalsSent();
    expect(third).toBe(second);
    unmount();
    expect(third.aborted).toBe(true);
    expect(result.current.data.conversation.events).toHaveLength(1);
  });
});
