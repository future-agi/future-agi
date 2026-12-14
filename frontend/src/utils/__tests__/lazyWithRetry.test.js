import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import * as Sentry from "@sentry/react";
import {
  retryImport,
  isChunkError,
  CHUNK_IMPORT_SLOW_REPORT_MS,
} from "../lazyWithRetry.js";
import { CHUNK_IMPORT_TIMEOUT_MS } from "src/config/runtime_limits";

vi.mock("@sentry/react", () => ({ captureMessage: vi.fn() }));

const RELOAD_KEY = "chunk_reload_attempted";

describe("retryImport — resolved-to-undefined / missing-default recovery", () => {
  let reloadMock;
  let store;

  beforeEach(() => {
    store = {};
    vi.stubGlobal("sessionStorage", {
      getItem: (k) => (k in store ? store[k] : null),
      setItem: (k, v) => {
        store[k] = String(v);
      },
      removeItem: (k) => {
        delete store[k];
      },
    });
    reloadMock = vi.fn();
    Object.defineProperty(window, "location", {
      value: { reload: reloadMock },
      writable: true,
      configurable: true,
    });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("returns the module without clearing a guard owned by a nested import", async () => {
    store[RELOAD_KEY] = "1";
    const mod = { default: () => null };
    await expect(retryImport(() => Promise.resolve(mod), 3)).resolves.toBe(mod);
    expect(reloadMock).not.toHaveBeenCalled();
    expect(store[RELOAD_KEY]).toBe("1");
  });

  it("does a one-time reload when the import resolves without a default export", async () => {
    const importFn = vi.fn().mockResolvedValue({ notDefault: 1 });
    // Recovery returns a never-resolving promise (keeps Suspense up while
    // reloading), so don't await it — just flush microtasks and assert.
    retryImport(importFn, 3);
    await new Promise((r) => setTimeout(r, 0));
    expect(importFn).toHaveBeenCalledTimes(1);
    expect(reloadMock).toHaveBeenCalledTimes(1);
    expect(JSON.parse(store[RELOAD_KEY])).toEqual(
      expect.objectContaining({ attemptedAt: expect.any(Number) }),
    );
  });

  it("does a one-time reload when the import resolves to undefined", async () => {
    retryImport(() => Promise.resolve(undefined), 3);
    await new Promise((r) => setTimeout(r, 0));
    expect(reloadMock).toHaveBeenCalledTimes(1);
  });

  it("bounds an import that remains pending and performs one recovery reload", async () => {
    vi.useFakeTimers();
    retryImport(() => new Promise(() => {}), 3);

    await vi.advanceTimersByTimeAsync(CHUNK_IMPORT_TIMEOUT_MS);

    expect(reloadMock).toHaveBeenCalledTimes(1);
    expect(JSON.parse(store[RELOAD_KEY])).toEqual(
      expect.objectContaining({ attemptedAt: expect.any(Number) }),
    );
  });

  it("waits for a slow chunk past the slow-report mark instead of giving up", async () => {
    vi.useFakeTimers();
    Sentry.captureMessage.mockClear();
    const mod = { default: () => null };
    const importFn = vi.fn(
      () =>
        new Promise((resolve) =>
          setTimeout(() => resolve(mod), CHUNK_IMPORT_SLOW_REPORT_MS + 5_000),
        ),
    );
    const p = retryImport(importFn, 3);

    await vi.advanceTimersByTimeAsync(CHUNK_IMPORT_SLOW_REPORT_MS + 5_000);

    await expect(p).resolves.toBe(mod);
    expect(importFn).toHaveBeenCalledTimes(1);
    expect(reloadMock).not.toHaveBeenCalled();
    expect(Sentry.captureMessage).toHaveBeenCalledTimes(1);
    expect(Sentry.captureMessage).toHaveBeenCalledWith(
      `Lazy import still pending after ${CHUNK_IMPORT_SLOW_REPORT_MS}ms`,
      expect.objectContaining({ level: "warning" }),
    );
  });

  it("does not report a chunk that loads quickly", async () => {
    vi.useFakeTimers();
    Sentry.captureMessage.mockClear();
    const mod = { default: () => null };
    const p = retryImport(() => Promise.resolve(mod), 3);
    await vi.advanceTimersByTimeAsync(CHUNK_IMPORT_TIMEOUT_MS);
    await expect(p).resolves.toBe(mod);
    expect(Sentry.captureMessage).not.toHaveBeenCalled();
  });

  it("reports a hung chunk when it finally gives up", async () => {
    vi.useFakeTimers();
    Sentry.captureMessage.mockClear();
    retryImport(() => new Promise(() => {}), 3);
    await vi.advanceTimersByTimeAsync(CHUNK_IMPORT_TIMEOUT_MS);
    expect(Sentry.captureMessage).toHaveBeenLastCalledWith(
      `Lazy import gave up after ${CHUNK_IMPORT_TIMEOUT_MS}ms`,
      expect.objectContaining({ level: "warning" }),
    );
    expect(reloadMock).toHaveBeenCalledTimes(1);
  });

  it("surfaces a second pending import instead of reloading again", async () => {
    store[RELOAD_KEY] = "1";
    vi.useFakeTimers();
    const rejection = expect(
      retryImport(() => new Promise(() => {}), 3),
    ).rejects.toThrow(`timed out after ${CHUNK_IMPORT_TIMEOUT_MS}ms`);

    await vi.advanceTimersByTimeAsync(CHUNK_IMPORT_TIMEOUT_MS);
    await rejection;

    expect(reloadMock).not.toHaveBeenCalled();
  });

  it("throws a recognized chunk error (no second reload) if reload already attempted", async () => {
    store[RELOAD_KEY] = "1";
    await expect(
      retryImport(() => Promise.resolve({ noDefault: true }), 3),
    ).rejects.toThrow(/Failed to fetch dynamically imported module/);
    expect(reloadMock).not.toHaveBeenCalled();
  });

  it("keeps the import pending while the page preload handler reloads", async () => {
    window.__RELOADING_FOR_VITE_PRELOAD_ERROR = true;
    try {
      let settled = false;
      retryImport(() => Promise.resolve(undefined), 3).then(
        () => {
          settled = true;
        },
        () => {
          settled = true;
        },
      );
      await new Promise((r) => setTimeout(r, 0));
      expect(settled).toBe(false);
      expect(reloadMock).not.toHaveBeenCalled();
      expect(store[RELOAD_KEY]).toBeUndefined();
    } finally {
      delete window.__RELOADING_FOR_VITE_PRELOAD_ERROR;
    }
  });

  it("retries a thrown chunk error, then succeeds", async () => {
    const mod = { default: () => null };
    let calls = 0;
    const importFn = vi.fn(() => {
      calls += 1;
      if (calls === 1)
        return Promise.reject(
          new Error("Failed to fetch dynamically imported module"),
        );
      return Promise.resolve(mod);
    });
    // retriesLeft high enough; backoff uses setTimeout — use fake timers.
    vi.useFakeTimers();
    const p = retryImport(importFn, 3);
    await vi.runAllTimersAsync();
    await expect(p).resolves.toBe(mod);
    expect(importFn).toHaveBeenCalledTimes(2);
  });
});

describe("isChunkError", () => {
  it("matches known chunk / dynamic-import failures", () => {
    expect(
      isChunkError(new Error("Failed to fetch dynamically imported module")),
    ).toBe(true);
    expect(isChunkError(new Error("Loading chunk 5 failed"))).toBe(true);
    expect(isChunkError({ name: "ChunkLoadError" })).toBe(true);
  });
  it("does not match unrelated errors or nullish input", () => {
    expect(isChunkError(new Error("Cannot read properties of null"))).toBe(
      false,
    );
    expect(isChunkError(null)).toBe(false);
    expect(isChunkError(undefined)).toBe(false);
  });
});
