import { afterEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";

import {
  PENDING_SAVE_TIMEOUT_MESSAGE,
  isPendingSaveTimeout,
  usePendingSave,
} from "./usePendingSave";

const deferred = () => {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
};

afterEach(() => {
  vi.useRealTimers();
});

describe("usePendingSave", () => {
  it("shows pending with the submitted snapshot and applies the current reply", async () => {
    const { result } = renderHook(() => usePendingSave());
    const reply = deferred();
    const onSuccess = vi.fn();
    act(() => {
      result.current.run({ name: "a" }, () => reply.promise, { onSuccess });
    });
    expect(result.current.pending).toBe(true);
    expect(result.current.submitted).toEqual({ name: "a" });
    expect(result.current.changedSince({ name: "a" })).toBe(false);
    expect(result.current.changedSince({ name: "ab" })).toBe(true);
    await act(async () => {
      reply.resolve({ id: 1 });
    });
    expect(onSuccess).toHaveBeenCalledWith({ id: 1 }, expect.any(Object));
    expect(result.current.status).toBe("idle");
  });

  it("ignores a second submit while one is pending", () => {
    const { result } = renderHook(() => usePendingSave());
    const request = vi.fn(() => new Promise(() => {}));
    let second;
    act(() => {
      result.current.run({}, request);
      second = result.current.run({}, request);
    });
    expect(second).toBeNull();
    expect(request).toHaveBeenCalledTimes(1);
  });

  it("sends a late reply for a reset form to onStale, never onSuccess", async () => {
    const { result } = renderHook(() => usePendingSave());
    const reply = deferred();
    const onSuccess = vi.fn();
    const onStale = vi.fn();
    act(() => {
      result.current.run({ v: 1 }, () => reply.promise, { onSuccess, onStale });
    });
    act(() => {
      result.current.reset();
    });
    expect(result.current.pending).toBe(false);
    await act(async () => {
      reply.resolve("late");
    });
    expect(onSuccess).not.toHaveBeenCalled();
    expect(onStale).toHaveBeenCalledWith(
      { ok: true, result: "late" },
      expect.any(Object),
    );
    expect(result.current.status).toBe("idle");
  });

  it("times out a request with no reply, with a plain message, and allows a retry", async () => {
    vi.useFakeTimers();
    const { result } = renderHook(() => usePendingSave({ timeoutMs: 1000 }));
    const first = deferred();
    const onError = vi.fn();
    const onStale = vi.fn();
    const onSuccess = vi.fn();
    act(() => {
      result.current.run({ n: 1 }, () => first.promise, {
        onError,
        onStale,
        onSuccess,
      });
    });
    await act(async () => {
      vi.advanceTimersByTime(1000);
    });
    expect(result.current.pending).toBe(false);
    expect(result.current.timedOut).toBe(true);
    expect(isPendingSaveTimeout(result.current.error)).toBe(true);
    expect(result.current.error.message).toBe(PENDING_SAVE_TIMEOUT_MESSAGE);
    expect(onError).toHaveBeenCalledTimes(1);

    // Retry; the first reply now arrives late and is stale.
    const second = deferred();
    act(() => {
      result.current.run({ n: 2 }, () => second.promise, { onSuccess });
    });
    expect(result.current.pending).toBe(true);
    await act(async () => {
      first.resolve("old");
    });
    expect(onStale).toHaveBeenCalledTimes(1);
    expect(onSuccess).not.toHaveBeenCalled();
    expect(result.current.pending).toBe(true);
    await act(async () => {
      second.resolve("new");
    });
    expect(onSuccess).toHaveBeenCalledWith("new", expect.any(Object));
  });

  it("applies a reply that lands after the timeout when the form has not moved on", async () => {
    vi.useFakeTimers();
    const { result } = renderHook(() => usePendingSave({ timeoutMs: 500 }));
    const reply = deferred();
    const onSuccess = vi.fn();
    act(() => {
      result.current.run({}, () => reply.promise, { onSuccess });
    });
    await act(async () => {
      vi.advanceTimersByTime(500);
    });
    expect(result.current.timedOut).toBe(true);
    await act(async () => {
      reply.resolve("eventually");
    });
    expect(onSuccess).toHaveBeenCalledWith("eventually", expect.any(Object));
    expect(result.current.status).toBe("idle");
  });

  it("keeps a current failure as the error state with the submitted snapshot", async () => {
    const { result } = renderHook(() => usePendingSave());
    const onError = vi.fn();
    await act(async () => {
      result.current.run({ x: 1 }, () => Promise.reject(new Error("no")), {
        onError,
      });
    });
    expect(result.current.status).toBe("error");
    expect(result.current.error.message).toBe("no");
    expect(result.current.submitted).toEqual({ x: 1 });
    act(() => result.current.clearError());
    expect(result.current.status).toBe("idle");
  });
});
