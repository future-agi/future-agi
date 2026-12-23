import { describe, expect, it, vi } from "vitest";

import { DIAGNOSIS, STILL_LOADING } from "src/sections/omega/embed";

import {
  CONSOLE_LOAD_LIMIT_MS,
  CONSOLE_UNSEEN_LIMIT_MS,
  consoleBuildUrl,
  explainConsoleNoHello,
} from "../console-answer";

const HERE = "https://app.example.com";
const SAME = "/omega/console/?embed=1";
const OTHER = "https://console.example.com/?embed=1";

const answering = (body, init) =>
  vi.fn(async () => new Response(body, { status: 200, ...init }));
const CONSOLE = JSON.stringify({ build: "0123456789ab" });

const explain = (wait, fetchImpl) =>
  explainConsoleNoHello(
    { src: SAME, loaded: true, waitedMs: 6000, ...wait },
    { origin: HERE, fetchImpl },
  );

describe("explainConsoleNoHello", () => {
  it("keeps waiting for a frame that has no page yet, and asks nothing", async () => {
    const fetchImpl = answering(CONSOLE);
    expect(await explain({ loaded: false }, fetchImpl)).toBe(STILL_LOADING);
    expect(
      await explain(
        { loaded: false, waitedMs: CONSOLE_LOAD_LIMIT_MS - 1 },
        fetchImpl,
      ),
    ).toBe(STILL_LOADING);
    expect(fetchImpl).not.toHaveBeenCalled();
  });

  it("keeps waiting while a Console is served at the address, and names the slow line in the end", async () => {
    const fetchImpl = answering(CONSOLE);
    expect(await explain({}, fetchImpl)).toBe(STILL_LOADING);
    expect(await explain({ waitedMs: CONSOLE_LOAD_LIMIT_MS }, fetchImpl)).toBe(
      DIAGNOSIS.tooSlow,
    );
    const [url, init] = fetchImpl.mock.calls[0];
    expect(url).toBe(`${HERE}/omega/console/build.json`);
    expect(init).toMatchObject({ credentials: "omit", cache: "no-store" });
  });

  it.each([
    ["a 404", answering("Not found", { status: 404 })],
    ["a 502", answering("Bad gateway", { status: 502 })],
    ["this site's own page", answering("<!doctype html><title>App</title>")],
    ["JSON that is not a Console build", answering("null")],
    [
      "a refused connection",
      vi.fn(async () => {
        throw new TypeError("Failed to fetch");
      }),
    ],
  ])("leaves %s to the installation message at once", async (_name, answer) => {
    expect(await explain({}, answer)).toBeUndefined();
  });

  it("counts no answer in time as a slow line until the limit", async () => {
    vi.useFakeTimers();
    try {
      const silent = vi.fn(
        (_url, { signal }) =>
          new Promise((_resolve, reject) => {
            signal.addEventListener("abort", () => reject(signal.reason));
          }),
      );
      const early = explain({}, silent);
      await vi.advanceTimersByTimeAsync(5000);
      expect(await early).toBe(STILL_LOADING);
      const late = explain({ waitedMs: CONSOLE_LOAD_LIMIT_MS }, silent);
      await vi.advanceTimersByTimeAsync(5000);
      expect(await late).toBeUndefined();
    } finally {
      vi.useRealTimers();
    }
  });

  it("waits less for a Console on its own origin, whose answer it cannot read", async () => {
    // What a browser gives for a no-cors request.
    const opaque = vi.fn(async () => ({
      type: "opaque",
      ok: false,
      status: 0,
    }));
    expect(await explain({ src: OTHER }, opaque)).toBe(STILL_LOADING);
    expect(opaque).toHaveBeenCalledWith(
      "https://console.example.com/build.json",
      expect.objectContaining({ mode: "no-cors" }),
    );
    expect(
      await explain({ src: OTHER, waitedMs: CONSOLE_UNSEEN_LIMIT_MS }, opaque),
    ).toBeUndefined();
  });

  it("leaves a Console on this computer to the shared diagnosis", async () => {
    const fetchImpl = answering(CONSOLE);
    expect(
      await explain(
        { src: "http://127.0.0.1:5180/?embed=1", loaded: false },
        fetchImpl,
      ),
    ).toBeUndefined();
    expect(fetchImpl).not.toHaveBeenCalled();
  });
});

describe("consoleBuildUrl", () => {
  it.each([
    ["/omega/console/?embed=1", `${HERE}/omega/console/build.json`],
    ["/omega/console?embed=1", `${HERE}/omega/console/build.json`],
    ["/omega/console/console.html?embed=1", `${HERE}/omega/console/build.json`],
    [
      "https://console.example.com?embed=1",
      "https://console.example.com/build.json",
    ],
  ])("finds the build beside %s", (src, expected) => {
    expect(consoleBuildUrl(src, HERE)).toBe(expected);
  });
});
