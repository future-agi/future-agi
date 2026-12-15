import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  LIST_AUTO_REFRESH_BACKOFF_MAX_MS,
  createListAutoRefreshBackoff,
  isServiceUnavailableError,
  listAutoRefreshBackoffMs,
} from "../listAutoRefreshBackoff";

const unavailable = () => ({ statusCode: 503 });

describe("list auto-refresh backoff", () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-01-01T00:00:00Z"));
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("recognises a 503 in both rejection shapes, and nothing else", () => {
    expect(isServiceUnavailableError({ statusCode: 503 })).toBe(true);
    expect(isServiceUnavailableError({ response: { status: 503 } })).toBe(true);
    expect(isServiceUnavailableError({ statusCode: 500 })).toBe(false);
    expect(isServiceUnavailableError({ statusCode: 429 })).toBe(false);
    expect(isServiceUnavailableError(new Error("network"))).toBe(false);
    expect(isServiceUnavailableError(undefined)).toBe(false);
  });

  it("waits 20 s, 40 s, 80 s, 160 s, then 5 min from the second 503", () => {
    expect([1, 2, 3, 4, 5, 6, 7, 50].map(listAutoRefreshBackoffMs)).toEqual([
      0,
      20_000,
      40_000,
      80_000,
      160_000,
      LIST_AUTO_REFRESH_BACKOFF_MAX_MS,
      LIST_AUTO_REFRESH_BACKOFF_MAX_MS,
      LIST_AUTO_REFRESH_BACKOFF_MAX_MS,
    ]);
    expect(LIST_AUTO_REFRESH_BACKOFF_MAX_MS).toBe(300_000);
  });

  it("does not hold a tick after a single 503", () => {
    const backoff = createListAutoRefreshBackoff();
    backoff.recordFailure(unavailable());
    expect(backoff.shouldSkipAutoRefresh()).toBe(false);
  });

  it("holds ticks for the wait after two consecutive 503s", () => {
    const backoff = createListAutoRefreshBackoff();
    backoff.recordFailure(unavailable());
    backoff.recordFailure(unavailable());

    expect(backoff.shouldSkipAutoRefresh()).toBe(true);
    vi.advanceTimersByTime(10_000);
    expect(backoff.shouldSkipAutoRefresh()).toBe(true);
    vi.advanceTimersByTime(10_000);
    expect(backoff.shouldSkipAutoRefresh()).toBe(false);
  });

  it("lets a tick through within the timer slack of the wait", () => {
    const backoff = createListAutoRefreshBackoff();
    backoff.recordFailure(unavailable());
    backoff.recordFailure(unavailable());

    vi.advanceTimersByTime(18_999);
    expect(backoff.shouldSkipAutoRefresh()).toBe(true);
    vi.advanceTimersByTime(1);
    expect(backoff.shouldSkipAutoRefresh()).toBe(false);
  });

  it("counts one shared failure once", () => {
    const backoff = createListAutoRefreshBackoff();
    const shared = unavailable();
    backoff.recordFailure(shared);
    backoff.recordFailure(shared);

    expect(backoff.consecutiveFailures()).toBe(1);
    expect(backoff.shouldSkipAutoRefresh()).toBe(false);
  });

  it("clears on success and on reset", () => {
    const backoff = createListAutoRefreshBackoff();
    backoff.recordFailure(unavailable());
    backoff.recordFailure(unavailable());
    backoff.recordSuccess();
    expect(backoff.consecutiveFailures()).toBe(0);
    expect(backoff.shouldSkipAutoRefresh()).toBe(false);

    backoff.recordFailure(unavailable());
    backoff.recordFailure(unavailable());
    backoff.reset();
    expect(backoff.consecutiveFailures()).toBe(0);
    expect(backoff.shouldSkipAutoRefresh()).toBe(false);
  });

  it("never holds a tick for other failures", () => {
    const backoff = createListAutoRefreshBackoff();
    for (const error of [
      { statusCode: 500 },
      { statusCode: 502 },
      { statusCode: 504 },
      { statusCode: 400 },
      new Error("network"),
    ]) {
      backoff.recordFailure(error);
      backoff.recordFailure(error);
      expect(backoff.consecutiveFailures()).toBe(0);
      expect(backoff.shouldSkipAutoRefresh()).toBe(false);
    }
  });

  it("lets other failures neither extend nor end a run of 503s", () => {
    const backoff = createListAutoRefreshBackoff();
    backoff.recordFailure(unavailable());
    backoff.recordFailure({ statusCode: 504 });
    backoff.recordFailure(unavailable());
    expect(backoff.consecutiveFailures()).toBe(2);
    expect(backoff.shouldSkipAutoRefresh()).toBe(true);

    // A wait that is already running is kept, too.
    vi.advanceTimersByTime(10_000);
    backoff.recordFailure({ statusCode: 502 });
    backoff.recordFailure(new Error("network"));
    expect(backoff.consecutiveFailures()).toBe(2);
    expect(backoff.shouldSkipAutoRefresh()).toBe(true);
    vi.advanceTimersByTime(10_000);
    expect(backoff.shouldSkipAutoRefresh()).toBe(false);
  });
});
