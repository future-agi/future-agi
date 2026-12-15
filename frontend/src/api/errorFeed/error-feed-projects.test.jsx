import React from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useObserveProjectCatalog, useObserveProjectList } from "./error-feed";
import { fetchAllObserveProjects } from "src/api/project/observe-project-list";

vi.mock("src/api/project/observe-project-list", () => ({
  fetchAllObserveProjects: vi.fn(),
}));

const createWrapper = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const Wrapper = ({ children }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
};

describe("Error Feed observe project picker", () => {
  beforeEach(() => vi.clearAllMocks());

  it("maps the complete bounded project catalog into dropdown options", async () => {
    fetchAllObserveProjects.mockResolvedValue([
      {
        id: "project-1",
        name: "Tertiary fixture",
        last_30_days_vol: 42,
        last_active: "2026-12-08T10:00:00Z",
        source: "simulator",
        kind: "voice",
      },
      { id: "project-2", name: "Primary fixture" },
    ]);

    const { result } = renderHook(() => useObserveProjectList(), {
      wrapper: createWrapper(),
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    // The source and kind ride along, so the hub's picker can tag each
    // project; null where the list does not say.
    expect(result.current.data).toEqual([
      {
        value: "project-1",
        label: "Tertiary fixture",
        last30DaysVol: 42,
        lastActive: "2026-12-08T10:00:00Z",
        source: "simulator",
        kind: "voice",
      },
      {
        value: "project-2",
        label: "Primary fixture",
        last30DaysVol: null,
        lastActive: null,
        source: null,
        kind: null,
      },
    ]);
    expect(fetchAllObserveProjects).toHaveBeenCalledOnce();
    expect(fetchAllObserveProjects).toHaveBeenCalledWith({
      signal: expect.any(AbortSignal),
    });
  });

  it("keeps the chat, agent and voice kinds and drops any other", async () => {
    fetchAllObserveProjects.mockResolvedValue([
      { id: "p-chat", name: "support-agent", kind: "chat" },
      { id: "p-agent", name: "coding-agent", kind: "agent" },
      { id: "p-voice", name: "voice-concierge", kind: "voice" },
      { id: "p-odd", name: "odd", kind: "robot" },
    ]);

    const { result } = renderHook(() => useObserveProjectList(), {
      wrapper: createWrapper(),
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data.map((option) => option.kind)).toEqual([
      "chat",
      "agent",
      "voice",
      null,
    ]);
  });
});

describe("Observe project catalog", () => {
  beforeEach(() => vi.clearAllMocks());

  it("keeps each project's activity, with null where it could not be read", async () => {
    fetchAllObserveProjects.mockResolvedValue([
      {
        id: "project-1",
        name: "Active fixture",
        last_30_days_vol: 42,
        daily_volume: [0, 2, 40],
        last_active: "2026-12-06T10:00:00+00:00",
        activity_query_complete: true,
        run_count: 3,
        source: "simulator",
        kind: "voice",
      },
      {
        id: "project-2",
        name: "Unread fixture",
        last_30_days_vol: null,
        daily_volume: null,
        last_active: null,
        activity_query_complete: false,
        kind: "agent",
      },
      {
        id: "project-3",
        name: "Unknown kind fixture",
        last_30_days_vol: 0,
        daily_volume: [0],
        last_active: null,
        kind: "spreadsheet",
      },
    ]);

    const { result } = renderHook(() => useObserveProjectCatalog(), {
      wrapper: createWrapper(),
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    expect(result.current.data).toEqual([
      {
        id: "project-1",
        name: "Active fixture",
        last_30_days_vol: 42,
        daily_volume: [0, 2, 40],
        last_active: "2026-12-06T10:00:00+00:00",
        source: "simulator",
        kind: "voice",
      },
      {
        id: "project-2",
        name: "Unread fixture",
        last_30_days_vol: null,
        daily_volume: null,
        last_active: null,
        source: null,
        kind: "agent",
      },
      // A kind the hub does not know is no kind.
      {
        id: "project-3",
        name: "Unknown kind fixture",
        last_30_days_vol: 0,
        daily_volume: [0],
        last_active: null,
        source: null,
        kind: null,
      },
    ]);
  });

  it("shares one request with the project picker's list", async () => {
    fetchAllObserveProjects.mockResolvedValue([
      { id: "project-1", name: "Only fixture", last_30_days_vol: 0 },
    ]);

    const { result } = renderHook(
      () => ({
        list: useObserveProjectList(),
        catalog: useObserveProjectCatalog(),
      }),
      { wrapper: createWrapper() },
    );

    await waitFor(() => expect(result.current.catalog.isSuccess).toBe(true));
    await waitFor(() => expect(result.current.list.isSuccess).toBe(true));

    // The picker's select adds each project's activity, null where unread.
    expect(result.current.list.data).toEqual([
      {
        value: "project-1",
        label: "Only fixture",
        last30DaysVol: 0,
        lastActive: null,
        source: null,
        kind: null,
      },
    ]);
    expect(result.current.catalog.data[0].last_30_days_vol).toBe(0);
    expect(fetchAllObserveProjects).toHaveBeenCalledOnce();
  });
});
