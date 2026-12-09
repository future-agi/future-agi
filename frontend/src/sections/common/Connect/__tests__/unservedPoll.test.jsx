/* eslint-disable react/prop-types */
// An unclaimed connection surface sends no requests or polls, while
// unreleased parts are hidden. Its directly mounted real pill stays hidden.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  render,
  renderHook,
  screen,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { useRunActivity } from "src/api/develop/r4";
import {
  isSurfaceShown,
  setLaunchOverrideForTest,
} from "src/launch/launchSwitch";
import ConnectionPill from "../ConnectionPill";
import { useMachines } from "../useConnect";

// A launch build with unreleased parts hidden and nothing claimed.
const LAUNCH_SWITCH_OFF = {
  launch: true,
  experimentsBasic: true,
  madeReal: [],
  showUnreleased: false,
};

let client;
let get;
const wrapper = ({ children }) => (
  <QueryClientProvider client={client}>
    <MemoryRouter>{children}</MemoryRouter>
  </QueryClientProvider>
);
const callsTo = (part) =>
  get.mock.calls.filter(([url]) => String(url).includes(part)).length;
const advance = (ms) =>
  act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });

beforeEach(() => {
  vi.useFakeTimers();
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  get = vi
    .spyOn(axios, "get")
    .mockResolvedValue({ data: { result: { results: [] } } });
  setLaunchOverrideForTest(LAUNCH_SWITCH_OFF);
});

afterEach(() => {
  cleanup();
  client.clear();
  get.mockRestore();
  setLaunchOverrideForTest(null);
  vi.useRealTimers();
});

describe("an unclaimed connection surface is never polled", () => {
  it("keeps the pill hidden without requests after mount and polling intervals", async () => {
    expect(isSurfaceShown("runners.connect")).toBe(false);
    render(<ConnectionPill machineId="m-1" agentId="a-1" />, { wrapper });
    await advance(0);
    expect(callsTo("/r4/connect/machines/")).toBe(0);
    await advance(15_000);
    expect(callsTo("/r4/connect/machines/")).toBe(0);
    expect(document.querySelector("[data-connection-pill]")).toBeNull();
    expect(screen.queryByText("Not available in this release")).toBeNull();
    expect(screen.queryByText("Not connected")).toBeNull();
  });

  it("the machines hook reports the path as held and fetches nothing", async () => {
    const { result } = renderHook(() => useMachines(), { wrapper });
    await advance(15_000);
    expect(result.current.held).toBe(true);
    expect(result.current.machines).toEqual([]);
    expect(callsTo("/r4/connect/machines/")).toBe(0);
  });

  it("a run's live activity: no request and no poll after 15 s", async () => {
    const { result } = renderHook(
      () => useRunActivity("run-1", { poll: 1000 }),
      { wrapper },
    );
    await advance(15_000);
    expect(callsTo("/r4/runs/run-1/activity/")).toBe(0);
    expect(result.current.held).toBe(true);
  });

  it("with unreleased parts shown the machines hook is live and fetches", async () => {
    setLaunchOverrideForTest({ ...LAUNCH_SWITCH_OFF, showUnreleased: true });
    const { result } = renderHook(() => useMachines(), { wrapper });
    await advance(0);
    expect(result.current.held).toBe(false);
    expect(callsTo("/r4/connect/machines/")).toBeGreaterThan(0);
  });
});
