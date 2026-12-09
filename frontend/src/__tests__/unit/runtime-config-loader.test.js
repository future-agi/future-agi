// /config.js can answer 502 for a few seconds while the service starts. The
// page retries it with backoff before the app reads its settings, and only
// shows the Retry screen after the last attempt fails.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import indexHtml from "../../../index.html?raw";
import { apiHostFor } from "src/config-global";

const staging = {
  hostname: "app.staging.example.test",
  origin: "https://app.staging.example.test",
  dev: false,
};

function loaderSource() {
  const match = indexHtml.match(
    /<script id="runtime-config-loader">([\s\S]*?)<\/script>/,
  );
  expect(match, "index.html has the runtime config loader").toBeTruthy();
  return match[1];
}

function runLoader() {
  const appended = [];
  const win = {};
  const doc = {
    createElement: (tag) => ({ tag, remove: vi.fn() }),
    head: { appendChild: (el) => appended.push(el) },
  };
  // The loader is an IIFE over (window, document); give it fakes.
  // eslint-disable-next-line no-new-func -- runs index.html's inline loader
  new Function("window", "document", loaderSource())(win, doc);
  return { win, appended };
}

const settled = async (promise) => {
  let value = "pending";
  promise.then((v) => {
    value = v;
  });
  await Promise.resolve();
  await Promise.resolve();
  return value;
};

beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());

describe("the /config.js loader", () => {
  it("is the only way index.html loads /config.js", () => {
    expect(indexHtml).not.toMatch(/<script src="\/config\.js"><\/script>/);
    loaderSource();
  });

  it("does not retry when the first load succeeds", async () => {
    const { win, appended } = runLoader();
    expect(appended).toHaveLength(1);
    expect(appended[0].src).toBe("/config.js");
    win.__FUTURE_AGI_CONFIG__ = { VITE_HOST_API: "https://api.example.test" };
    appended[0].onload();
    expect(await settled(win.__FUTURE_AGI_CONFIG_READY__)).toBe(true);
    vi.advanceTimersByTime(10000);
    expect(appended).toHaveLength(1);
  });

  it("retries after failures, then applies the config instead of the Retry screen", async () => {
    const { win, appended } = runLoader();
    appended[0].onerror();
    expect(await settled(win.__FUTURE_AGI_CONFIG_READY__)).toBe("pending");
    vi.advanceTimersByTime(499);
    expect(appended).toHaveLength(1);
    vi.advanceTimersByTime(1);
    expect(appended).toHaveLength(2);
    appended[1].onerror();
    vi.advanceTimersByTime(1000);
    expect(appended).toHaveLength(3);
    // each retry asks past any cached failure
    expect(appended[1].src).toMatch(/^\/config\.js\?retry=1/);
    expect(appended[2].src).toMatch(/^\/config\.js\?retry=2/);
    expect(appended[0].remove).toHaveBeenCalled();

    win.__FUTURE_AGI_CONFIG__ = { VITE_HOST_API: "https://api.example.test" };
    appended[2].onload();
    expect(await settled(win.__FUTURE_AGI_CONFIG_READY__)).toBe(true);
    expect(
      apiHostFor({ ...staging, runtime: win.__FUTURE_AGI_CONFIG__ }),
    ).toEqual({ host: "https://api.example.test", missing: false });
  });

  it("gives up after five failed loads, and the app shows the Retry screen", async () => {
    const { win, appended } = runLoader();
    const delays = [500, 1000, 2000, 4000];
    for (const delay of delays) {
      appended[appended.length - 1].onerror();
      expect(await settled(win.__FUTURE_AGI_CONFIG_READY__)).toBe("pending");
      vi.advanceTimersByTime(delay);
    }
    expect(appended).toHaveLength(5);
    appended[4].onerror();
    expect(await settled(win.__FUTURE_AGI_CONFIG_READY__)).toBe(false);
    vi.advanceTimersByTime(60000);
    expect(appended).toHaveLength(5);
    expect(
      apiHostFor({ ...staging, runtime: win.__FUTURE_AGI_CONFIG__ }),
    ).toEqual({ host: "https://app.staging.example.test", missing: true });
  });
});

describe("the app entry", () => {
  afterEach(() => {
    delete window.__FUTURE_AGI_CONFIG_READY__;
    vi.resetModules();
    vi.doUnmock("../../main.jsx");
  });

  it("waits for the loader before it evaluates the app and its settings", async () => {
    const loaded = vi.fn();
    vi.doMock("../../main.jsx", () => {
      loaded();
      return {};
    });
    let finish;
    window.__FUTURE_AGI_CONFIG_READY__ = new Promise((resolve) => {
      finish = resolve;
    });
    vi.useRealTimers();
    await import("../../entry.js");
    await new Promise((r) => setTimeout(r, 20));
    expect(loaded).not.toHaveBeenCalled();
    finish(false);
    await vi.waitFor(() => expect(loaded).toHaveBeenCalledTimes(1));
  });
});
