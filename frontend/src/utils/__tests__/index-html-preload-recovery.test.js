import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { cwd } from "node:process";
import { runInNewContext } from "node:vm";
import { JSDOM } from "jsdom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { requestChunkReload } from "../lazyWithRetry.js";

// The page's vite:preloadError handler, run on its own against a stubbed
// window so the reload can be observed.

const indexHtmlSource = readFileSync(resolve(cwd(), "index.html"), "utf8");
const origin = "https://app.example.test";
const page = "/dashboard/develop?tab=data";
const RELOAD_KEY = "chunk_reload_attempted";
const ENTRY_SELECTOR = 'script[type="module"][src]';

function runRecovery({ path = page, stored, storage, hoverPreloads } = {}) {
  const dom = new JSDOM(indexHtmlSource, { url: new URL(path, origin).href });
  const sessionStorage = storage || dom.window.sessionStorage;
  if (stored !== undefined) sessionStorage.setItem(RELOAD_KEY, stored);
  const window = {
    location: {
      pathname: dom.window.location.pathname,
      search: dom.window.location.search,
      reload: vi.fn(),
    },
    sessionStorage,
    addEventListener: dom.window.addEventListener.bind(dom.window),
    __fagiHoverPreloads: hoverPreloads,
  };
  const script = dom.window.document.getElementById("vite-preload-recovery");
  runInNewContext(script.textContent, {
    window,
    document: dom.window.document,
  });
  const preloadError = () => {
    const event = new dom.window.Event("vite:preloadError", {
      cancelable: true,
    });
    dom.window.dispatchEvent(event);
    return event;
  };
  const entrySrc = dom.window.document.querySelector(ENTRY_SELECTOR).src;
  return { window, sessionStorage, preloadError, entrySrc };
}

const scopeFor = (entrySrc, path) => `${entrySrc}|${path}`;

describe("index.html chunk preload recovery", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("reloads at most once per page for a failed chunk preload", () => {
    const { window, sessionStorage, preloadError, entrySrc } = runRecovery();

    const first = preloadError();
    expect(first.defaultPrevented).toBe(true);
    expect(window.location.reload).toHaveBeenCalledOnce();
    expect(window.__RELOADING_FOR_VITE_PRELOAD_ERROR).toBe(true);
    expect(JSON.parse(sessionStorage.getItem(RELOAD_KEY))).toEqual({
      scope: scopeFor(entrySrc, page),
      attemptedAt: expect.any(Number),
    });

    // A later failure while that reload is under way does not reload again.
    const second = preloadError();
    expect(second.defaultPrevented).toBe(true);
    expect(window.location.reload).toHaveBeenCalledOnce();
  });

  it("clears the reload flag when the document survives the reload", () => {
    const { window, preloadError } = runRecovery();
    const timers = [];
    window.setTimeout = vi.fn((callback, delay) =>
      timers.push({ callback, delay }),
    );

    preloadError();
    expect(window.__RELOADING_FOR_VITE_PRELOAD_ERROR).toBe(true);
    expect(timers).toHaveLength(1);
    expect(timers[0].delay).toBe(5000);

    // A leave-page prompt kept the document: the flag must not stay set.
    timers[0].callback();
    expect(window.__RELOADING_FOR_VITE_PRELOAD_ERROR).toBe(false);
  });

  it("does not reload again after the reloaded page fails the same way", () => {
    const before = runRecovery();
    before.preloadError();
    const marker = before.sessionStorage.getItem(RELOAD_KEY);

    const after = runRecovery({ stored: marker });
    const event = after.preloadError();
    expect(event.defaultPrevented).toBe(false);
    expect(after.window.location.reload).not.toHaveBeenCalled();
    expect(after.sessionStorage.getItem(RELOAD_KEY)).toBe(marker);
  });

  it("honours the guard value written by older builds", () => {
    const { window, preloadError } = runRecovery({ stored: "1" });
    expect(preloadError().defaultPrevented).toBe(false);
    expect(window.location.reload).not.toHaveBeenCalled();
  });

  it("allows one reload on a page the guard does not cover", () => {
    const stale = JSON.stringify({ scope: "other|/elsewhere", attemptedAt: 1 });
    const { window, sessionStorage, preloadError, entrySrc } = runRecovery({
      stored: stale,
    });
    expect(preloadError().defaultPrevented).toBe(true);
    expect(window.location.reload).toHaveBeenCalledOnce();
    expect(JSON.parse(sessionStorage.getItem(RELOAD_KEY)).scope).toBe(
      scopeFor(entrySrc, page),
    );
  });

  it("does not reload for a failed hover preload", () => {
    const { window, sessionStorage, preloadError } = runRecovery({
      hoverPreloads: 1,
    });
    expect(preloadError().defaultPrevented).toBe(false);
    expect(window.location.reload).not.toHaveBeenCalled();
    expect(sessionStorage.getItem(RELOAD_KEY)).toBeNull();
  });

  it("does not reload when the guard cannot be stored", () => {
    const storage = {
      getItem: () => null,
      setItem: () => {
        throw new Error("Storage unavailable");
      },
    };
    const { window, preloadError } = runRecovery({ storage });
    expect(preloadError().defaultPrevented).toBe(false);
    expect(window.location.reload).not.toHaveBeenCalled();
  });

  it("writes the same guard the lazy route loader reads", () => {
    const { sessionStorage, preloadError, entrySrc } = runRecovery();
    preloadError();
    const marker = sessionStorage.getItem(RELOAD_KEY);

    const store = { [RELOAD_KEY]: marker };
    vi.stubGlobal("sessionStorage", {
      getItem: (k) => (k in store ? store[k] : null),
      setItem: (k, v) => {
        store[k] = String(v);
      },
      removeItem: (k) => {
        delete store[k];
      },
    });
    const [pathname, search] = page.split("?");
    const reload = vi.fn();
    Object.defineProperty(window, "location", {
      value: { pathname, search: `?${search}`, reload },
      writable: true,
      configurable: true,
    });
    vi.spyOn(document, "querySelector").mockImplementation((selector) =>
      selector === ENTRY_SELECTOR ? { src: entrySrc } : null,
    );

    expect(requestChunkReload()).toBe(false);
    expect(reload).not.toHaveBeenCalled();
    expect(store[RELOAD_KEY]).toBe(marker);
  });
});
