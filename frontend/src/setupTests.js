import "@testing-library/jest-dom";
import { cleanup } from "@testing-library/react";
import { afterEach, vi } from "vitest";
import { AG_GRID_MODE_OVERRIDE } from "src/utils/ag-grid-license";

// Register for every spec, including single-fork batches.
afterEach(cleanup);

// Grid tests were written against AG Grid Enterprise (server-side row model,
// status bar, menus). Keep them there; the Community path has its own tests,
// which set this to "community".
globalThis[AG_GRID_MODE_OVERRIDE] = "enterprise";

// ApexCharts measures real DOM layout jsdom does not provide, so it throws on
// render. Stub react-apexcharts globally — chart tests assert the data/props
// fed to it, never its pixels.
vi.mock("react-apexcharts", () => ({
  default: () => null,
}));

vi.mock("src/sections/simulate/environments/hooks/useSimulationAccess", () => ({
  default: vi.fn(() => ({ canCreate: true, canEdit: true, canRun: true })),
}));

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
