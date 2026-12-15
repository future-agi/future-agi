import "@testing-library/jest-dom";
import { cleanup } from "@testing-library/react";
import { afterEach, vi } from "vitest";

// Register for every spec, including single-fork batches.
afterEach(cleanup);

// ApexCharts measures real DOM layout jsdom does not provide, so it throws on
// render. Stub react-apexcharts globally — chart tests assert the data/props
// fed to it, never its pixels.
vi.mock("react-apexcharts", () => ({
  default: () => null,
}));

vi.mock("src/sections/simulate/environments/hooks/useSimulationAccess", () => ({
  default: vi.fn(() => ({ canEdit: true, canRun: true })),
}));


class MemoryStorage {
  constructor() {
    this.map = new Map();
  }
  get length() {
    return this.map.size;
  }
  key(i) {
    return [...this.map.keys()][i] ?? null;
  }
  getItem(k) {
    return this.map.has(String(k)) ? this.map.get(String(k)) : null;
  }
  setItem(k, v) {
    this.map.set(String(k), String(v));
  }
  removeItem(k) {
    this.map.delete(String(k));
  }
  clear() {
    this.map.clear();
  }
}
["localStorage", "sessionStorage"].forEach((name) => {
  const storage = new MemoryStorage();
  Object.defineProperty(globalThis, name, {
    configurable: true,
    writable: true,
    value: storage,
  });
  if (typeof window !== "undefined" && window !== globalThis)
    Object.defineProperty(window, name, {
      configurable: true,
      writable: true,
      value: storage,
    });
});

// Add any additional global test setup here
// For example, you might want to mock certain modules globally:

/**
 * Mock IntersectionObserver for components that use it
 * (like lazy loading components, infinite scroll, etc.)
 */
globalThis.IntersectionObserver = class IntersectionObserver {
  constructor() {}

  disconnect() {}

  observe() {}

  unobserve() {}
};

if (typeof globalThis.IntersectionObserverEntry === "undefined") {
  globalThis.IntersectionObserverEntry = class IntersectionObserverEntry {};
  Object.defineProperty(
    globalThis.IntersectionObserverEntry.prototype,
    "isIntersecting",
    { get: () => false, configurable: true },
  );
}

/**
 * Mock ResizeObserver for components that use it
 */
globalThis.ResizeObserver = class ResizeObserver {
  constructor() {}

  disconnect() {}

  observe() {}

  unobserve() {}
};

/**
 * Mock matchMedia for responsive components
 */
Object.defineProperty(window, "matchMedia", {
  writable: true,
  value: vi.fn().mockImplementation((query) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: vi.fn(), // deprecated
    removeListener: vi.fn(), // deprecated
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  })),
});

// Node 22's undici Request rejects jsdom's AbortSignal when react-router /
// @remix-run/router constructs a client-side Request with new AbortController().signal.
if (
  typeof globalThis.Request === "function" &&
  typeof globalThis.AbortController === "function"
) {
  let needsSignalShim = false;
  try {
    // eslint-disable-next-line no-new
    new globalThis.Request("http://localhost/", {
      signal: new globalThis.AbortController().signal,
    });
  } catch (err) {
    needsSignalShim =
      err instanceof TypeError && String(err.message).includes("AbortSignal");
  }
  if (needsSignalShim) {
    const NativeRequest = globalThis.Request;
    globalThis.Request = new Proxy(NativeRequest, {
      construct(Target, args, newTarget) {
        const [input, init, ...rest] = args;
        if (init && typeof init === "object" && init.signal != null) {
          const { signal: _signal, ...cleanInit } = init;
          return Reflect.construct(Target, [input, cleanInit, ...rest], newTarget);
        }
        return Reflect.construct(Target, args, newTarget);
      },
    });
  }
}
