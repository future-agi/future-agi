import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  HOSTS_IDLE_TIMEOUT_MS,
  HOSTS_WAIT_MS,
  defersHosts,
  useHostsReady,
} from "../deferredHosts";

// The shell's on-demand hosts load beside the page, except on a link
// straight to a change explanation, where they wait for the page: a short
// wait, then the browser's next idle time, or the first key or pointer
// press.

describe("defersHosts", () => {
  it("holds the hosts back only on a change explanation's own page", () => {
    expect(defersHosts("/dashboard/insights/p1/reports/why/e1")).toBe(true);
    expect(defersHosts("/dashboard/insights/p1/reports/why/e1/")).toBe(true);
    expect(defersHosts("/dashboard/insights/p1/reports/why")).toBe(false);
    expect(defersHosts("/dashboard/insights/p1/topics")).toBe(false);
    expect(defersHosts("/dashboard/observe")).toBe(false);
    expect(defersHosts(undefined)).toBe(false);
  });
});

describe("useHostsReady", () => {
  let idle;
  beforeEach(() => {
    vi.useFakeTimers();
    idle = [];
    window.requestIdleCallback = vi.fn((fn, options) => {
      idle.push({ fn, options });
      return idle.length;
    });
    window.cancelIdleCallback = vi.fn();
  });
  afterEach(() => {
    vi.useRealTimers();
    delete window.requestIdleCallback;
    delete window.cancelIdleCallback;
  });

  it("loads them at once on any other page", () => {
    const { result } = renderHook(() => useHostsReady(false));
    expect(result.current).toBe(true);
    expect(window.requestIdleCallback).not.toHaveBeenCalled();
  });

  it("keeps them loaded when the page then moves to an explanation", () => {
    const { result, rerender } = renderHook(
      ({ defer }) => useHostsReady(defer),
      { initialProps: { defer: false } },
    );
    rerender({ defer: true });
    expect(result.current).toBe(true);
  });

  it("waits, then asks for idle time and loads the hosts in it", () => {
    const { result } = renderHook(() => useHostsReady(true));
    expect(result.current).toBe(false);
    act(() => vi.advanceTimersByTime(HOSTS_WAIT_MS - 1));
    expect(window.requestIdleCallback).not.toHaveBeenCalled();
    expect(result.current).toBe(false);
    act(() => vi.advanceTimersByTime(1));
    expect(idle).toHaveLength(1);
    expect(idle[0].options).toEqual({ timeout: HOSTS_IDLE_TIMEOUT_MS });
    expect(result.current).toBe(false);
    act(() => idle[0].fn());
    expect(result.current).toBe(true);
  });

  it("loads them at once on the first key press", () => {
    const { result } = renderHook(() => useHostsReady(true));
    act(() => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "k" }));
    });
    expect(result.current).toBe(true);
    // The wait is dropped with the listener.
    act(() => vi.advanceTimersByTime(HOSTS_WAIT_MS));
    expect(window.requestIdleCallback).not.toHaveBeenCalled();
  });

  it("loads them at once on the first pointer press", () => {
    const { result } = renderHook(() => useHostsReady(true));
    act(() => {
      window.dispatchEvent(new Event("pointerdown"));
    });
    expect(result.current).toBe(true);
  });

  it("loads them after the wait where the browser has no idle callback", () => {
    delete window.requestIdleCallback;
    const { result } = renderHook(() => useHostsReady(true));
    act(() => vi.advanceTimersByTime(HOSTS_WAIT_MS));
    expect(result.current).toBe(true);
  });

  it("drops the wait and the idle request when the shell unmounts", () => {
    const { unmount } = renderHook(() => useHostsReady(true));
    act(() => vi.advanceTimersByTime(HOSTS_WAIT_MS));
    unmount();
    expect(window.cancelIdleCallback).toHaveBeenCalledWith(1);
  });
});
