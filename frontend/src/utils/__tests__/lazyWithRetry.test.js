import process from "node:process";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import lazyWithRetry, { retryImport, isChunkError } from "../lazyWithRetry.js";
import { CHUNK_IMPORT_TIMEOUT_MS } from "src/config/runtime_limits";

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

// Link hovers and the early auth-page import (routes/sections/auth.jsx) use
// preload: it must never call the reload path or touch the reload guard. Only
// a counted preload raises the counter that index.html's vite:preloadError
// handler checks (see oss-first-run/__tests__/index-html.test.js).
describe("Component.preload", () => {
  let reloadMock;
  let store;

  const flush = () => new Promise((r) => setTimeout(r, 0));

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
    window.__fagiHoverPreloads = 2;
  });

  afterEach(() => {
    delete window.__fagiHoverPreloads;
    vi.unstubAllGlobals();
  });

  it("counts the preload while the import is pending, then after it resolves", async () => {
    let finish;
    const importFn = vi.fn(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    lazyWithRetry(importFn).preload();
    expect(window.__fagiHoverPreloads).toBe(3);
    await flush();
    expect(importFn).toHaveBeenCalledOnce();
    expect(window.__fagiHoverPreloads).toBe(3);
    finish({ default: () => null });
    await flush();
    expect(window.__fagiHoverPreloads).toBe(2);
  });

  it("ignores a failed import without reloading the page", async () => {
    const onUnhandled = vi.fn();
    process.on("unhandledRejection", onUnhandled);
    try {
      let fail;
      const importFn = vi.fn(
        () =>
          new Promise((_resolve, reject) => {
            fail = reject;
          }),
      );
      lazyWithRetry(importFn).preload();
      await flush();
      expect(window.__fagiHoverPreloads).toBe(3);
      fail(new Error("Failed to fetch dynamically imported module"));
      await flush();
      await flush();
      expect(window.__fagiHoverPreloads).toBe(2);
      expect(onUnhandled).not.toHaveBeenCalled();
      expect(reloadMock).not.toHaveBeenCalled();
      expect(store).not.toHaveProperty(RELOAD_KEY);
    } finally {
      process.off("unhandledRejection", onUnhandled);
    }
  });

  it("leaves the counter alone for an uncounted preload", async () => {
    let finish;
    const importFn = vi.fn(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    lazyWithRetry(importFn).preload({ countAsHover: false });
    expect(window.__fagiHoverPreloads).toBe(2);
    await flush();
    expect(importFn).toHaveBeenCalledOnce();
    expect(window.__fagiHoverPreloads).toBe(2);
    finish({ default: () => null });
    await flush();
    expect(window.__fagiHoverPreloads).toBe(2);
  });

  it("does nothing while the browser is offline", async () => {
    vi.stubGlobal("navigator", { onLine: false });
    const importFn = vi.fn(() => Promise.resolve({ default: () => null }));
    lazyWithRetry(importFn).preload();
    await flush();
    expect(importFn).not.toHaveBeenCalled();
    expect(window.__fagiHoverPreloads).toBe(2);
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
