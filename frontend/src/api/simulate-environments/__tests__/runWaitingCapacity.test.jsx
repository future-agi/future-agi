import { describe, it, expect, beforeEach, vi } from "vitest";
import PropTypes from "prop-types";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: vi.fn() } };
});

const axios = (await import("src/utils/axios")).default;
const { useRunDetail } = await import("../runDetail");
const {
  isWaitingForCapacity,
  refetchWaitingRunOnMount,
  runSummaryKey,
  runUpdateMatches,
} = await import("../runCalls");
const { ENVIRONMENT_UPDATE_RESOURCE } = await import(
  "src/hooks/useEnvironmentStatusSocket"
);

const waiting = (position) => ({
  execution: {
    id: "ex-2",
    status: "pending",
    capacity_queue: {
      state: "waiting_for_capacity",
      position,
      reason: null,
      max_wait_seconds: 900,
      wait_exceeded: false,
    },
    summary: { total: 0, outcomes: {} },
  },
});

const finished = () => ({
  execution: {
    id: "ex-2",
    status: "completed",
    capacity_queue: null,
    summary: { total: 1, outcomes: { passed: 1 } },
  },
});

const sharedWrapper = (queryClient) => {
  const Wrapper = ({ children }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
};

const jobEvent = (testExecutionId) => ({
  resource: ENVIRONMENT_UPDATE_RESOURCE.HARNESS_JOB,
  organization_id: "org",
  job_id: "job-1",
  test_execution_id: testExecutionId,
});

describe("a run waiting for capacity", () => {
  it("is recognised from its capacity queue state", () => {
    expect(isWaitingForCapacity(waiting(2))).toBe(true);
    expect(isWaitingForCapacity(finished())).toBe(false);
    expect(isWaitingForCapacity(undefined)).toBe(false);
  });

  it("is read again by another run's hosted job update only while it waits", () => {
    const queryClient = new QueryClient();
    // Run 1 is stopped: the push names Run 1, not Run 2.
    expect(runUpdateMatches(jobEvent("ex-1"), queryClient, "ex-2")).toBe(false);
    queryClient.setQueryData(runSummaryKey("ex-2"), waiting(2));
    expect(runUpdateMatches(jobEvent("ex-1"), queryClient, "ex-2")).toBe(true);
    // A simulation-run update for another run never moves this one.
    expect(
      runUpdateMatches(
        {
          ...jobEvent("ex-1"),
          resource: ENVIRONMENT_UPDATE_RESOURCE.SIMULATION_RUN,
        },
        queryClient,
        "ex-2",
      ),
    ).toBe(false);
    queryClient.setQueryData(runSummaryKey("ex-2"), finished());
    expect(runUpdateMatches(jobEvent("ex-1"), queryClient, "ex-2")).toBe(false);
    // Its own updates always match.
    expect(runUpdateMatches(jobEvent("ex-2"), queryClient, "ex-2")).toBe(true);
  });

  it("is refetched on every mount, a settled run is not", () => {
    expect(refetchWaitingRunOnMount({ state: { data: waiting(1) } })).toBe(
      "always",
    );
    expect(refetchWaitingRunOnMount({ state: { data: finished() } })).toBe(
      true,
    );
  });
});

describe("useRunDetail reopened on a run waiting for capacity", () => {
  beforeEach(() => {
    axios.get.mockReset();
  });

  it("shows the queue position read on reopening, not the cached one", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    axios.get.mockResolvedValueOnce({ data: waiting(2) });
    const first = renderHook(() => useRunDetail("rt1", "ex-2"), {
      wrapper: sharedWrapper(queryClient),
    });
    await waitFor(() =>
      expect(first.result.current.identity?.capacityQueue?.position).toBe(2),
    );
    first.unmount();

    // The run ahead left the queue while this detail was closed.
    axios.get.mockResolvedValue({ data: waiting(1) });
    const second = renderHook(() => useRunDetail("rt1", "ex-2"), {
      wrapper: sharedWrapper(queryClient),
    });
    await waitFor(() =>
      expect(second.result.current.identity?.capacityQueue?.position).toBe(1),
    );
    expect(axios.get).toHaveBeenCalledTimes(2);
    second.unmount();
  });

  it("keeps a settled run's cached read within its stale time", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    axios.get.mockResolvedValue({ data: finished() });
    const first = renderHook(() => useRunDetail("rt1", "ex-2"), {
      wrapper: sharedWrapper(queryClient),
    });
    await waitFor(() => expect(first.result.current.identity).not.toBeNull());
    first.unmount();
    const second = renderHook(() => useRunDetail("rt1", "ex-2"), {
      wrapper: sharedWrapper(queryClient),
    });
    await waitFor(() => expect(second.result.current.identity).not.toBeNull());
    expect(axios.get).toHaveBeenCalledTimes(1);
    second.unmount();
  });
});
