// The real posthog-js library, with the app's own PostHog set-up, given a
// project config that turns on the library's console log capture. That
// extension would wrap console.* and send every call, with the raw page
// address, to /i/v1/logs outside before_send. The app turns it off as soon
// as the instance is ready; nothing may reach /i/v1/logs.
import { describe, expect, it, vi } from "vitest";
import logger from "src/utils/logger";
import {
  ORIGIN,
  WIRE_ROUTES,
  decodeRequests,
  eventsIn,
  expectNoMarkers,
  loadRemoteConfig,
  wait,
  type SentRequest,
} from "./posthogWire";

const transport = vi.hoisted(() => {
  vi.stubEnv("VITE_POSTHOG_KEY", "phc_synthetic_project_key");
  vi.stubEnv("VITE_POSTHOG_HOST", "https://posthog.example.test");
  vi.stubEnv("VITE_ENVIRONMENT", "production");

  const requests: SentRequest[] = [];
  // Stands in for the browser's fetch (the library and its logs extension
  // keep a reference to it): records each request and answers it with
  // success.
  globalThis.fetch = (async (input: unknown, init?: { body?: unknown }) => {
    requests.push({ url: String(input), body: init?.body });
    return {
      status: 200,
      ok: true,
      headers: new Headers(),
      text: async () => "{}",
      json: async () => ({}),
      arrayBuffer: async () => new ArrayBuffer(0),
    };
  }) as unknown as typeof fetch;
  // Requests sent another way are recorded too (the logs extension sends
  // with fetch, as it sets headers; jsdom has no sendBeacon).
  class RecordingXMLHttpRequest {
    url = "";
    readyState = 0;
    status = 0;
    responseText = "";
    withCredentials = false;
    onreadystatechange: (() => void) | null = null;
    open(_method: string, url: string) {
      this.url = url;
    }
    setRequestHeader() {}
    send(body: unknown) {
      requests.push({ url: this.url, body });
      this.readyState = 4;
      this.status = 200;
      this.responseText = "{}";
      setTimeout(() => this.onreadystatechange?.(), 0);
    }
    abort() {}
  }
  window.XMLHttpRequest =
    RecordingXMLHttpRequest as unknown as typeof XMLHttpRequest;
  return { requests };
});

import { initPostHog, posthog, turnOffConsoleLogCapture } from "../posthog";

// The posthog-js release the guard was checked against, and the methods its
// logs extension has (posthog-logs.ts): the guard replaces onRemoteConfig and
// loadIfEnabled. A new release, or a different shape, needs the guard checked
// again before these are updated.
const CHECKED_VERSION = "1.360.2";
const LOGS_METHODS = [
  "constructor",
  "initialize",
  "loadIfEnabled",
  "onRemoteConfig",
  "reset",
];
// The logs extension as the PostHog CDN serves it (/static/logs.js).
const LOGS_BUNDLE: string = "posthog-js/dist/logs.js";

const PAGE =
  "/dashboard/users/cust.USERMAILQ7%40example.test?primaryTraceFilter=CUSTNAME7Q#frag-HASHMARK5";
const CONSOLE_MARKER = "CONSOLEWARNQ18";

type LogsExtension = Record<string, unknown>;
const logsOf = (): LogsExtension | undefined =>
  (posthog as unknown as { logs?: LogsExtension }).logs;

// The logs extension batches console calls before it sends them. Its
// OpenTelemetry logger provider is registered where @opentelemetry/api-logs
// keeps the global one (a getter that takes the API's compatibility version,
// 1); flushing it sends the batch now. Before the extension loads there is
// none, and nothing is flushed.
const flushLogs = async () => {
  const registry = (globalThis as unknown as Record<symbol, unknown>)[
    Symbol.for("io.opentelemetry.js.api.logs")
  ];
  if (typeof registry !== "function") return;
  const provider = registry(1) as { forceFlush?: () => Promise<void> };
  await provider?.forceFlush?.();
};

const logsScript = () =>
  Array.from(document.querySelectorAll("script")).find((script) =>
    script.src.includes("/static/logs.js"),
  );

describe("PostHog console log capture", () => {
  it(`is the logs extension of posthog-js ${CHECKED_VERSION} that the guard was checked against`, () => {
    expect(
      posthog.version,
      "posthog-js changed: check turnOffConsoleLogCapture against its posthog-logs.ts",
    ).toBe(CHECKED_VERSION);
    const logs = logsOf();
    expect(logs, "posthog.logs is missing").toBeDefined();
    expect(
      Object.getOwnPropertyNames(Object.getPrototypeOf(logs)).sort(),
      "the logs extension's methods changed",
    ).toEqual(LOGS_METHODS);
  });

  it("logs an error and changes nothing when the logs extension has another shape", () => {
    const error = vi.spyOn(logger, "error").mockImplementation(() => {});
    const changed = { onRemoteConfig: () => {} };
    const before = changed.onRemoteConfig;
    turnOffConsoleLogCapture({ logs: changed });
    expect(error).toHaveBeenCalledTimes(1);
    expect(changed.onRemoteConfig).toBe(before);
    expect(() => turnOffConsoleLogCapture({})).not.toThrow();
    expect(error).toHaveBeenCalledTimes(1);
    error.mockRestore();
  });

  it("sends no console call to /i/v1/logs when the project's config turns it on", async () => {
    window.history.replaceState(null, "", PAGE);

    initPostHog({ routes: WIRE_ROUTES });

    loadRemoteConfig({ logs: { captureConsoleLogs: true } });
    await wait(50);
    // The project's config was applied (it also sets the compression).
    expect((posthog as unknown as { compression?: string }).compression).toBe(
      "gzip-js",
    );

    // If the library asked for the logs extension, it runs here as the CDN
    // script would, so that what it sends is recorded.
    const script = logsScript();
    if (script) {
      await import(/* @vite-ignore */ LOGS_BUNDLE);
      script.dispatchEvent(new Event("load"));
      await wait(50);
    }

    // eslint-disable-next-line no-console
    console.warn(CONSOLE_MARKER, { page: window.location.href });
    await wait(200);
    await flushLogs();
    window.dispatchEvent(
      new Event("onpagehide" in self ? "pagehide" : "unload"),
    );
    document.dispatchEvent(new Event("visibilitychange"));
    await wait(100);

    const decoded = decodeRequests(transport.requests);
    expect(
      decoded
        .filter(({ url }) => url.includes("/i/v1/logs"))
        .map(({ url, text }) => `${url} ${text.slice(0, 300)}`),
      "requests to /i/v1/logs",
    ).toEqual([]);
    expect(script?.src, "the logs extension was loaded").toBeUndefined();
    // The page view itself was sent, by origin and route template.
    expect(
      eventsIn(decoded)
        .filter(({ event }) => event === "$pageview")
        .map(({ properties }) => properties.$current_url),
    ).toEqual([`${ORIGIN}/dashboard/users/:id`]);
    expectNoMarkers(decoded);
    // The extension's own entry points were replaced on the instance.
    const logs = logsOf() ?? {};
    expect(Object.hasOwn(logs, "onRemoteConfig")).toBe(true);
    expect(Object.hasOwn(logs, "loadIfEnabled")).toBe(true);
  });
});
