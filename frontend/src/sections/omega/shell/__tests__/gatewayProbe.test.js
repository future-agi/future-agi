import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { checkSignInExpired, resetSignInProbe } from "../../shared/signInProbe";
import {
  OMEGA_SWITCH,
  isOmegaConsoleEnabled,
  readOmegaConsoleSwitch,
  settleOmegaConsoleSwitch,
} from "../flags";
import {
  GATEWAY_PROBE_AGAIN_MS,
  GATEWAY_PROBE_LATER_TIMEOUT_MS,
  GATEWAY_PROBE_TIMEOUT_MS,
  GATEWAY_PROBE_WATCH_MS,
  GATEWAY_STATE,
  askGateway,
  askGatewayNow,
  gatewayProbeState,
  gatewayProbeUrl,
  resetGatewayProbe,
  settleGatewayProbe,
  subscribeGatewayProbe,
  watchGateway,
} from "../gatewayProbe";

// A fetch Response as far as the probe reads one.
function answer(status, body, type = "application/json; charset=utf-8") {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: {
      get: (name) => (name.toLowerCase() === "content-type" ? type : null),
    },
    json: async () => (typeof body === "string" ? JSON.parse(body) : body),
  };
}

// services/omega-gateway/src/server.mjs: GET /healthz -> 200 {"live": true}.
const gatewayLive = () => answer(200, { live: true });
// frontend/nginx.conf `location = /omega/api/healthz`: no gateway, not a failure.
const uiNoGateway = () => answer(200, '{"live":false}');
// The JSON 404 of `location ^~ /omega/` (an install older than that location).
const uiNginx404 = () => answer(404, '{"error":"not_found"}');
// frontend/vercel.json rewrites every path to the SPA; so does Vite's dev server.
const spaFallback = () =>
  answer(200, '<!doctype html><div id="root"></div>', "text/html");

// A fetch whose answer the test gives later.
function deferredFetch() {
  let respond;
  const fetchMock = vi.fn(
    () =>
      new Promise((resolve) => {
        respond = resolve;
      }),
  );
  return { fetchMock, respond: (response) => respond(response) };
}

describe("gatewayProbeUrl", () => {
  it("asks <base>/healthz on the data client's base", () => {
    expect(gatewayProbeUrl(undefined)).toBe("/omega/api/healthz");
    expect(gatewayProbeUrl("")).toBe("/omega/api/healthz");
    expect(gatewayProbeUrl("/edge/omega")).toBe("/edge/omega/healthz");
    // Only a same-origin path, as omegaClient.js resolveOmegaApiBase.
    expect(gatewayProbeUrl("https://elsewhere.example/omega/api")).toBe(
      "/omega/api/healthz",
    );
    expect(gatewayProbeUrl("/omega/api/")).toBe("/omega/api/healthz");
  });
});

describe("askGateway", () => {
  afterEach(() => {
    resetSignInProbe();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("is yes only for the gateway's own 200 JSON {live: true}", async () => {
    const fetchImpl = vi.fn(async () => gatewayLive());
    await expect(askGateway({ fetchImpl })).resolves.toBe(GATEWAY_STATE.UP);
    expect(fetchImpl).toHaveBeenCalledTimes(1);
    const [url, init] = fetchImpl.mock.calls[0];
    expect(url).toBe(gatewayProbeUrl());
    expect(init).toMatchObject({
      method: "GET",
      credentials: "same-origin",
      cache: "no-store",
    });
    // The browser's default Accept (*/*): Vite's dev server answers its SPA
    // page to that, where an Accept of application/json gets a 404.
    expect(init.headers).toBeUndefined();
  });

  it.each([
    ["the UI's 200 {live: false} (no gateway)", uiNoGateway],
    ["the UI nginx's older JSON 404 for /omega/", uiNginx404],
    ["an SPA fallback's 200 index.html", spaFallback],
    ["a 200 JSON that is not the gateway's", () => answer(200, { ok: true })],
    ["a 200 JSON body that does not parse", () => answer(200, "{not json")],
  ])("is no for %s", async (_name, make) => {
    await expect(askGateway({ fetchImpl: async () => make() })).resolves.toBe(
      GATEWAY_STATE.DOWN,
    );
  });

  // These say nothing about whether a gateway runs here.
  it.each([
    [
      "a 503 of a gateway that restarts",
      async () => answer(503, { error: "omega_gateway_draining" }),
    ],
    [
      "a 502 page of the edge",
      async () => answer(502, "<h1>502 Bad Gateway</h1>", "text/html"),
    ],
    ["a 429", async () => answer(429, { error: "rate_limited" })],
    [
      "a lost connection",
      async () => {
        throw new TypeError("Failed to fetch");
      },
    ],
    [
      "a connection lost in the middle of the answer",
      async () => ({
        ...gatewayLive(),
        json: async () => {
          throw new TypeError("network error");
        },
      }),
    ],
  ])("is no answer for %s", async (_name, fetchImpl) => {
    await expect(askGateway({ fetchImpl })).resolves.toBe(GATEWAY_STATE.SILENT);
  });

  it("is no on a synchronous throw, or with no fetch at all", async () => {
    await expect(
      askGateway({
        fetchImpl: () => {
          throw new TypeError("fetch is not a function");
        },
      }),
    ).resolves.toBe(GATEWAY_STATE.DOWN);
    vi.stubGlobal("fetch", undefined);
    await expect(askGateway()).resolves.toBe(GATEWAY_STATE.DOWN);
  });

  it("is no answer at the timeout, and aborts the request, even if fetch ignores the abort", async () => {
    vi.useFakeTimers();
    let signal;
    const fetchImpl = vi.fn((_url, init) => {
      signal = init.signal;
      return new Promise(() => {});
    });
    let settled = false;
    const asked = askGateway({ fetchImpl, timeoutMs: 2000 });
    asked.then(() => {
      settled = true;
    });
    await vi.advanceTimersByTimeAsync(1999);
    expect(settled).toBe(false);
    expect(signal.aborted).toBe(false);
    await vi.advanceTimersByTimeAsync(1);
    await expect(asked).resolves.toBe(GATEWAY_STATE.SILENT);
    expect(signal.aborted).toBe(true);
  });
});

describe("readOmegaConsoleSwitch", () => {
  it("reads unset as auto, and the operator's on and off values as set", () => {
    expect(readOmegaConsoleSwitch({}, {})).toBe(OMEGA_SWITCH.AUTO);
    expect(readOmegaConsoleSwitch({}, { VITE_OMEGA_CONSOLE: "" })).toBe(
      OMEGA_SWITCH.AUTO,
    );
    expect(readOmegaConsoleSwitch({}, { VITE_OMEGA_CONSOLE: "0" })).toBe(
      OMEGA_SWITCH.OFF,
    );
    expect(readOmegaConsoleSwitch({}, { VITE_OMEGA_CONSOLE: " False " })).toBe(
      OMEGA_SWITCH.OFF,
    );
    expect(readOmegaConsoleSwitch({}, { VITE_OMEGA_CONSOLE: "1" })).toBe(
      OMEGA_SWITCH.ON,
    );
    expect(readOmegaConsoleSwitch({}, { VITE_OMEGA_CONSOLE: "true" })).toBe(
      OMEGA_SWITCH.ON,
    );
    // The CDN's runtime "false" (scripts/write-runtime-config.mjs) beats a
    // build-time "1".
    expect(
      readOmegaConsoleSwitch(
        { VITE_OMEGA_CONSOLE: "false" },
        { VITE_OMEGA_CONSOLE: "1" },
      ),
    ).toBe(OMEGA_SWITCH.OFF);
  });
});

// The questions alone, without the look for an expired sign-in that can follow
// one (shared/signInProbe.js).
const questions = (fetchMock) =>
  fetchMock.mock.calls.filter(([, init]) => init?.redirect !== "manual").length;

describe("the switch with VITE_OMEGA_CONSOLE unset", () => {
  beforeEach(() => {
    resetGatewayProbe();
    vi.stubEnv("VITE_OMEGA_CONSOLE", "");
    vi.stubEnv("VITE_OMEGA_API_BASE", "");
  });
  afterEach(() => {
    resetSignInProbe();
    vi.useRealTimers();
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
    delete window.__FUTURE_AGI_CONFIG__;
    resetGatewayProbe();
  });

  it("is checking from the moment it is asked, and tells subscribers when it answers", async () => {
    const { fetchMock, respond } = deferredFetch();
    vi.stubGlobal("fetch", fetchMock);
    const seen = [];
    const unsubscribe = subscribeGatewayProbe(() =>
      seen.push(gatewayProbeState()),
    );
    expect(gatewayProbeState()).toBe(GATEWAY_STATE.IDLE);
    const settled = settleOmegaConsoleSwitch();
    // main.jsx renders right after this call: the first render sees CHECKING.
    expect(gatewayProbeState()).toBe(GATEWAY_STATE.CHECKING);
    expect(isOmegaConsoleEnabled()).toBe(false);
    respond(gatewayLive());
    await settled;
    expect(gatewayProbeState()).toBe(GATEWAY_STATE.UP);
    expect(isOmegaConsoleEnabled()).toBe(true);
    expect(seen).toEqual([GATEWAY_STATE.CHECKING, GATEWAY_STATE.UP]);
    unsubscribe();
  });

  it("ignores an answer that lands after a reset", async () => {
    const { fetchMock, respond } = deferredFetch();
    vi.stubGlobal("fetch", fetchMock);
    const stale = settleOmegaConsoleSwitch();
    resetGatewayProbe();
    respond(gatewayLive());
    await stale;
    expect(gatewayProbeState()).toBe(GATEWAY_STATE.IDLE);
    expect(isOmegaConsoleEnabled()).toBe(false);
  });

  it("asks once per page, however often it is asked", async () => {
    const fetchMock = vi.fn(async () => gatewayLive());
    vi.stubGlobal("fetch", fetchMock);
    await settleOmegaConsoleSwitch();
    await settleOmegaConsoleSwitch();
    await settleGatewayProbe();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toBe("/omega/api/healthz");
  });

  it("stays off where the UI answers 'no gateway', and asks nothing more", async () => {
    vi.useFakeTimers();
    const fetchMock = vi.fn(async () => uiNoGateway());
    vi.stubGlobal("fetch", fetchMock);
    await settleOmegaConsoleSwitch();
    expect(gatewayProbeState()).toBe(GATEWAY_STATE.DOWN);
    expect(isOmegaConsoleEnabled()).toBe(false);
    await vi.advanceTimersByTimeAsync(300_000);
    await askGatewayNow();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("asks again by itself after a lost question, and turns on when the gateway answers", async () => {
    vi.useFakeTimers();
    let offline = true;
    const fetchMock = vi.fn(async () => {
      if (offline) throw new TypeError("Failed to fetch");
      return gatewayLive();
    });
    vi.stubGlobal("fetch", fetchMock);
    await settleOmegaConsoleSwitch();
    expect(gatewayProbeState()).toBe(GATEWAY_STATE.SILENT);
    expect(isOmegaConsoleEnabled()).toBe(false);
    offline = false;
    await vi.advanceTimersByTimeAsync(GATEWAY_PROBE_AGAIN_MS[0]);
    expect(gatewayProbeState()).toBe(GATEWAY_STATE.UP);
    expect(isOmegaConsoleEnabled()).toBe(true);
    await vi.advanceTimersByTimeAsync(300_000);
    // Initial normal + manual sign-in check while offline, then 1 live probe.
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("gives a later question time for a slow server", async () => {
    vi.useFakeTimers();
    // Every answer takes 5 seconds, longer than the first question waits.
    const fetchMock = vi.fn(
      () =>
        new Promise((resolve) => {
          setTimeout(() => resolve(gatewayLive()), 5000);
        }),
    );
    vi.stubGlobal("fetch", fetchMock);
    settleOmegaConsoleSwitch();
    await vi.advanceTimersByTimeAsync(GATEWAY_PROBE_TIMEOUT_MS);
    expect(gatewayProbeState()).toBe(GATEWAY_STATE.SILENT);
    await vi.advanceTimersByTimeAsync(GATEWAY_PROBE_AGAIN_MS[0] + 5000);
    expect(gatewayProbeState()).toBe(GATEWAY_STATE.UP);
    expect(GATEWAY_PROBE_LATER_TIMEOUT_MS).toBeGreaterThan(5000);
  });

  it.each([[12], [25], [45]])(
    "opens for a server that always needs %s seconds",
    async (seconds) => {
      vi.useFakeTimers();
      const fetchMock = vi.fn(
        (_url, { signal }) =>
          new Promise((resolve, reject) => {
            const timer = setTimeout(
              () => resolve(gatewayLive()),
              seconds * 1000,
            );
            signal.addEventListener("abort", () => {
              clearTimeout(timer);
              reject(new DOMException("Aborted", "AbortError"));
            });
          }),
      );
      vi.stubGlobal("fetch", fetchMock);
      settleOmegaConsoleSwitch();
      await vi.advanceTimersByTimeAsync(150_000);
      expect(gatewayProbeState()).toBe(GATEWAY_STATE.UP);
      const asked = fetchMock.mock.calls.length;
      expect(asked).toBeLessThanOrEqual(5);
      await vi.advanceTimersByTimeAsync(300_000);
      expect(fetchMock).toHaveBeenCalledTimes(asked);
    },
  );

  it("waits no shorter after the person tries again", async () => {
    vi.useFakeTimers();
    let signal;
    vi.stubGlobal(
      "fetch",
      vi.fn((_url, init) => {
        signal = init.signal;
        return new Promise(() => {});
      }),
    );
    settleOmegaConsoleSwitch();
    // The first question (2 s), a pause (1 s), the second one (10 s).
    await vi.advanceTimersByTimeAsync(13_000);
    askGatewayNow();
    await vi.advanceTimersByTimeAsync(19_000);
    expect(signal.aborted).toBe(false);
    await vi.advanceTimersByTimeAsync(1000);
    expect(signal.aborted).toBe(true);
  });

  const ODD_ANSWERS = [
    ["a 408", () => answer(408, "", "text/plain")],
    ["a 200 JSON that is not the gateway's", () => answer(200, { ok: true })],
    ["a 200 JSON cut off in the middle", () => answer(200, '{"live":')],
    ["an empty 200", () => answer(200, "", "")],
  ];

  it.each(ODD_ANSWERS)(
    "does not take %s for a no, and opens at the next answer",
    async (_name, odd) => {
      vi.useFakeTimers();
      let now = odd;
      vi.stubGlobal(
        "fetch",
        vi.fn(async () => now()),
      );
      await settleOmegaConsoleSwitch();
      expect(gatewayProbeState()).toBe(GATEWAY_STATE.SILENT);
      now = gatewayLive;
      await vi.advanceTimersByTimeAsync(GATEWAY_PROBE_AGAIN_MS[0]);
      expect(gatewayProbeState()).toBe(GATEWAY_STATE.UP);
    },
  );

  it.each(ODD_ANSWERS)(
    "takes %s for a no when it comes three times, and asks nothing more",
    async (_name, odd) => {
      vi.useFakeTimers();
      const fetchMock = vi.fn(async () => odd());
      vi.stubGlobal("fetch", fetchMock);
      await settleOmegaConsoleSwitch();
      await vi.advanceTimersByTimeAsync(3000);
      expect(gatewayProbeState()).toBe(GATEWAY_STATE.DOWN);
      await vi.advanceTimersByTimeAsync(300_000);
      expect(questions(fetchMock)).toBe(3);
    },
  );

  it("asks again after a no only while the page that says so is open", async () => {
    vi.useFakeTimers();
    const fetchMock = vi.fn(async () => uiNoGateway());
    vi.stubGlobal("fetch", fetchMock);
    await settleOmegaConsoleSwitch();
    await vi.advanceTimersByTimeAsync(300_000);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Opened long after the answer: asked at once, then every 30 seconds.
    const close = watchGateway();
    expect(fetchMock).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(GATEWAY_PROBE_WATCH_MS);
    expect(fetchMock).toHaveBeenCalledTimes(3);

    const visibility = vi
      .spyOn(document, "visibilityState", "get")
      .mockReturnValue("hidden");
    await vi.advanceTimersByTimeAsync(300_000);
    expect(fetchMock).toHaveBeenCalledTimes(3);
    visibility.mockRestore();

    // A lost question does not change what is known.
    fetchMock.mockRejectedValueOnce(new TypeError("Failed to fetch"));
    await vi.advanceTimersByTimeAsync(GATEWAY_PROBE_WATCH_MS);
    expect(questions(fetchMock)).toBe(4);
    expect(gatewayProbeState()).toBe(GATEWAY_STATE.DOWN);

    close();
    await vi.advanceTimersByTimeAsync(300_000);
    expect(questions(fetchMock)).toBe(4);

    fetchMock.mockImplementation(async () => gatewayLive());
    watchGateway();
    await vi.advanceTimersByTimeAsync(0);
    expect(gatewayProbeState()).toBe(GATEWAY_STATE.UP);
    await vi.advanceTimersByTimeAsync(300_000);
    expect(questions(fetchMock)).toBe(5);
  });

  it("says that the sign-in expired after a no too, and opens once it is back", async () => {
    vi.useFakeTimers();
    let now = uiNoGateway;
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => now()),
    );
    await settleOmegaConsoleSwitch();
    expect(gatewayProbeState()).toBe(GATEWAY_STATE.DOWN);
    const close = watchGateway();
    now = () => answer(401, "Sign in", "text/html");
    await vi.advanceTimersByTimeAsync(GATEWAY_PROBE_WATCH_MS);
    expect(gatewayProbeState()).toBe(GATEWAY_STATE.SIGN_IN_EXPIRED);
    now = gatewayLive;
    await vi.advanceTimersByTimeAsync(GATEWAY_PROBE_AGAIN_MS[0]);
    expect(gatewayProbeState()).toBe(GATEWAY_STATE.UP);
    close();
  });

  it("asks every 30 seconds while that page is open, however long an answer takes", async () => {
    vi.useFakeTimers();
    const start = Date.now();
    const at = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(() => {
        at.push(Date.now() - start);
        return new Promise((resolve) => {
          setTimeout(() => resolve(uiNoGateway()), 400);
        });
      }),
    );
    settleOmegaConsoleSwitch();
    await vi.advanceTimersByTimeAsync(1000);
    // Opened right after the answer: nothing to ask yet.
    const close = watchGateway();
    await vi.advanceTimersByTimeAsync(GATEWAY_PROBE_WATCH_MS * 4);
    expect(at).toEqual([0, 31_000, 61_000, 91_000, 121_000]);
    close();
  });

  it("asks nothing for that page when the switch is set", async () => {
    vi.useFakeTimers();
    vi.stubEnv("VITE_OMEGA_CONSOLE", "0");
    const fetchMock = vi.fn(async () => gatewayLive());
    vi.stubGlobal("fetch", fetchMock);
    await settleOmegaConsoleSwitch();
    const close = watchGateway();
    await vi.advanceTimersByTimeAsync(300_000);
    expect(fetchMock).not.toHaveBeenCalled();
    close();
  });

  it("asks a silent gateway ever more rarely, and not from a hidden tab", async () => {
    vi.useFakeTimers();
    const fetchMock = vi.fn(async () => answer(502, "", "text/html"));
    vi.stubGlobal("fetch", fetchMock);
    await settleOmegaConsoleSwitch();
    await vi.advanceTimersByTimeAsync(60_000);
    // At 1, 3, 7, 15, 30 and 60 seconds.
    expect(fetchMock).toHaveBeenCalledTimes(7);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(fetchMock).toHaveBeenCalledTimes(9);
    const visibility = vi
      .spyOn(document, "visibilityState", "get")
      .mockReturnValue("hidden");
    await vi.advanceTimersByTimeAsync(120_000);
    expect(fetchMock).toHaveBeenCalledTimes(9);
    visibility.mockRestore();
    await vi.advanceTimersByTimeAsync(30_000);
    expect(fetchMock).toHaveBeenCalledTimes(10);
  });

  it("asks at once when the person tries again, one question at a time", async () => {
    vi.useFakeTimers();
    const { fetchMock, respond } = deferredFetch();
    const wrapped = vi.fn((url, init) => {
      if (init?.redirect === "manual") {
        return Promise.reject(new TypeError("Failed to fetch"));
      }
      return fetchMock(url, init);
    });
    fetchMock.mockRejectedValueOnce(new TypeError("Failed to fetch"));
    vi.stubGlobal("fetch", wrapped);
    await settleOmegaConsoleSwitch();
    const again = askGatewayNow();
    askGatewayNow();
    expect(fetchMock).toHaveBeenCalledTimes(2);
    respond(gatewayLive());
    await expect(again).resolves.toBe(GATEWAY_STATE.UP);
    await vi.advanceTimersByTimeAsync(300_000);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("reports SIGN_IN_EXPIRED on a proxy redirect or 401/403 and keeps asking until signed in", async () => {
    vi.useFakeTimers();
    let expired = true;
    const fetchMock = vi.fn(async (_url, init) => {
      if (!expired) return gatewayLive();
      if (init?.redirect === "manual") {
        return { type: "opaqueredirect", status: 0, ok: false };
      }
      throw new TypeError("Failed to fetch");
    });
    vi.stubGlobal("fetch", fetchMock);
    await settleOmegaConsoleSwitch();
    expect(gatewayProbeState()).toBe(GATEWAY_STATE.SIGN_IN_EXPIRED);
    expect(isOmegaConsoleEnabled()).toBe(false);
    expired = false;
    await vi.advanceTimersByTimeAsync(GATEWAY_PROBE_AGAIN_MS[0]);
    expect(gatewayProbeState()).toBe(GATEWAY_STATE.UP);
    expect(isOmegaConsoleEnabled()).toBe(true);
  });

  it.each([401, 403])(
    "reports SIGN_IN_EXPIRED on a direct %s from /healthz",
    async (status) => {
      await expect(
        askGateway({
          fetchImpl: async () => answer(status, "Sign in", "text/html"),
        }),
      ).resolves.toBe(GATEWAY_STATE.SIGN_IN_EXPIRED);
    },
  );

  it("distinguishes HTML 200 and old worker 503 Offline from a proxy vs an unconfigured SPA fallback", async () => {
    await expect(
      askGateway({
        fetchImpl: async (_url, init) =>
          init?.redirect === "manual"
            ? { type: "opaqueredirect", status: 0, ok: false }
            : answer(200, "<html>Sign in</html>", "text/html"),
      }),
    ).resolves.toBe(GATEWAY_STATE.SIGN_IN_EXPIRED);

    await expect(
      askGateway({
        fetchImpl: async () =>
          answer(200, "<html>App shell</html>", "text/html"),
      }),
    ).resolves.toBe(GATEWAY_STATE.DOWN);

    await expect(
      askGateway({
        fetchImpl: async (_url, init) =>
          init?.redirect === "manual"
            ? { type: "opaqueredirect", status: 0, ok: false }
            : new Response("Offline", { status: 503 }),
      }),
    ).resolves.toBe(GATEWAY_STATE.SIGN_IN_EXPIRED);
  });

  // Holds every question asked before `wellAt` until its time is over, and
  // answers the later ones after `takes`.
  const hangsUntil = (wellAt, takes = 0) => {
    const start = Date.now();
    return vi.fn(
      (_url, { signal }) =>
        new Promise((resolve, reject) => {
          signal.addEventListener("abort", () =>
            reject(new DOMException("Aborted", "AbortError")),
          );
          if (Date.now() - start >= wellAt) {
            setTimeout(() => resolve(gatewayLive()), takes);
          }
        }),
    );
  };

  // The person presses "Try again" whenever the button lets them.
  const opensAt = async (limit) => {
    let free = true;
    for (let second = 1; second <= limit; second += 1) {
      await vi.advanceTimersByTimeAsync(1000);
      if (gatewayProbeState() === GATEWAY_STATE.UP) return second;
      if (free) {
        free = false;
        askGatewayNow().then(() => {
          free = true;
        });
      }
    }
    return Infinity;
  };

  it.each([[20], [45], [80]])(
    "opens soon after a hang of %s seconds when the person tries again",
    async (seconds) => {
      vi.useFakeTimers();
      const fetchMock = hangsUntil(seconds * 1000);
      vi.stubGlobal("fetch", fetchMock);
      settleOmegaConsoleSwitch();
      expect(await opensAt(200)).toBeLessThanOrEqual(seconds + 12);
      const asked = fetchMock.mock.calls.length;
      await vi.advanceTimersByTimeAsync(300_000);
      expect(gatewayProbeState()).toBe(GATEWAY_STATE.UP);
      expect(fetchMock).toHaveBeenCalledTimes(asked);
    },
  );

  it.each([[12], [25], [45]])(
    "opens for a server that always needs %s seconds, however often the person tries again",
    async (seconds) => {
      vi.useFakeTimers();
      vi.stubGlobal("fetch", hangsUntil(0, seconds * 1000));
      settleOmegaConsoleSwitch();
      expect(await opensAt(200)).toBeLessThanOrEqual(150);
    },
  );

  it("opens UP instead of locking DOWN when sign-in returns between the two healthz looks", async () => {
    await expect(
      askGateway({
        fetchImpl: async (_url, init) =>
          init?.redirect === "manual" ? gatewayLive() : spaFallback(),
      }),
    ).resolves.toBe(GATEWAY_STATE.UP);

    await expect(
      askGateway({
        fetchImpl: async (_url, init) =>
          init?.redirect === "manual"
            ? gatewayLive()
            : new Response("Offline", { status: 503 }),
      }),
    ).resolves.toBe(GATEWAY_STATE.UP);

    await expect(
      askGateway({
        fetchImpl: async (_url, init) => {
          if (init?.redirect === "manual") return gatewayLive();
          throw new TypeError("Failed to fetch");
        },
      }),
    ).resolves.toBe(GATEWAY_STATE.UP);

    await expect(
      askGateway({
        fetchImpl: async (_url, init) => {
          if (init?.redirect === "manual") return spaFallback();
          throw new TypeError("Failed to fetch");
        },
      }),
    ).resolves.toBe(GATEWAY_STATE.SILENT);
  });

  it("transitions from SIGN_IN_EXPIRED to UP when sign-in returns mid-check during polling", async () => {
    vi.useFakeTimers();
    let stage = "expired";
    const fetchMock = vi.fn(async (_url, init) => {
      if (stage === "expired") {
        return init?.redirect === "manual"
          ? { type: "opaqueredirect", status: 0, ok: false }
          : spaFallback();
      }
      return init?.redirect === "manual" ? gatewayLive() : spaFallback();
    });
    vi.stubGlobal("fetch", fetchMock);
    await settleOmegaConsoleSwitch();
    expect(gatewayProbeState()).toBe(GATEWAY_STATE.SIGN_IN_EXPIRED);
    expect(isOmegaConsoleEnabled()).toBe(false);

    stage = "flip-mid-check";
    await vi.advanceTimersByTimeAsync(GATEWAY_PROBE_AGAIN_MS[0]);
    expect(gatewayProbeState()).toBe(GATEWAY_STATE.UP);
    expect(isOmegaConsoleEnabled()).toBe(true);
  });

  it.each([
    ["502 bad gateway", async () => answer(502, "<h1>502</h1>", "text/html")],
    ["503 draining", async () => answer(503, { error: "draining" })],
    ["429 rate limited", async () => answer(429, { error: "rate_limited" })],
    [
      "network error",
      async () => {
        throw new TypeError("Failed to fetch");
      },
    ],
  ])(
    "stays SILENT and recovers instead of locking DOWN when Look 2 hits %s",
    async (_label, look2) => {
      vi.useFakeTimers();
      let recovered = false;
      const fetchMock = vi.fn(async (_url, init) => {
        if (recovered) return gatewayLive();
        if (init?.redirect === "manual") return look2();
        return spaFallback();
      });
      vi.stubGlobal("fetch", fetchMock);
      await settleOmegaConsoleSwitch();
      expect(gatewayProbeState()).toBe(GATEWAY_STATE.SILENT);
      expect(isOmegaConsoleEnabled()).toBe(false);

      recovered = true;
      await vi.advanceTimersByTimeAsync(GATEWAY_PROBE_AGAIN_MS[0]);
      expect(gatewayProbeState()).toBe(GATEWAY_STATE.UP);
      expect(isOmegaConsoleEnabled()).toBe(true);
    },
  );

  it("stays SILENT instead of locking DOWN when Look 2 times out before askGateway's outer timer", async () => {
    vi.useFakeTimers();
    let look2Signal;
    const fetchImpl = vi.fn((_url, init) => {
      if (init?.redirect === "manual") {
        look2Signal = init.signal;
        return new Promise(() => {});
      }
      return Promise.resolve(spaFallback());
    });
    // Start an in-flight manual healthz check with a shorter timeout (500ms)
    // than askGateway's 2000ms outer timer so Look 2's timeout settles first.
    const inFlight = checkSignInExpired({
      fetchImpl,
      url: gatewayProbeUrl(),
      timeoutMs: 500,
    });
    const asked = askGateway({ fetchImpl, timeoutMs: 2000 });
    await vi.advanceTimersByTimeAsync(500);
    await expect(inFlight).resolves.toBe(false);
    await expect(asked).resolves.toBe(GATEWAY_STATE.SILENT);
    expect(fetchImpl).toHaveBeenCalledTimes(2);
    expect(look2Signal.aborted).toBe(true);
  });

  it("stays SILENT when a slow Look 1 leaves Look 2 timing out ahead of the outer timer", async () => {
    vi.useFakeTimers();
    let now = 1000;
    vi.spyOn(Date, "now").mockImplementation(() => now);
    let look2Signal;
    const fetchImpl = vi.fn((_url, init) => {
      if (init?.redirect === "manual") {
        look2Signal = init.signal;
        return new Promise(() => {});
      }
      return new Promise((resolve) => {
        setTimeout(() => {
          // Wall clock jumped +50ms ahead of the timer tick, so remaining = 50ms
          // and Look 2's timer fires at t=1950, strictly before the 2000ms outer timer.
          now = 2950;
          resolve(spaFallback());
        }, 1900);
      });
    });
    const asked = askGateway({ fetchImpl, timeoutMs: 2000 });
    await vi.advanceTimersByTimeAsync(1950);
    await expect(asked).resolves.toBe(GATEWAY_STATE.SILENT);
    expect(fetchImpl).toHaveBeenCalledTimes(2);
    expect(look2Signal.aborted).toBe(true);
  });

  it("settles off with no fetch at all", async () => {
    vi.stubGlobal("fetch", undefined);
    await expect(settleOmegaConsoleSwitch()).resolves.toBeUndefined();
    expect(gatewayProbeState()).toBe(GATEWAY_STATE.DOWN);
    expect(isOmegaConsoleEnabled()).toBe(false);
  });

  it.each([["0"], ["false"]])(
    "asks nothing and stays off with %s",
    async (value) => {
      vi.stubEnv("VITE_OMEGA_CONSOLE", value);
      const fetchMock = vi.fn(async () => gatewayLive());
      vi.stubGlobal("fetch", fetchMock);
      await settleOmegaConsoleSwitch();
      expect(fetchMock).not.toHaveBeenCalled();
      expect(gatewayProbeState()).toBe(GATEWAY_STATE.IDLE);
      expect(isOmegaConsoleEnabled()).toBe(false);
    },
  );

  it("asks nothing and is on with 1, as before", async () => {
    vi.stubEnv("VITE_OMEGA_CONSOLE", "1");
    const fetchMock = vi.fn(async () => uiNoGateway());
    vi.stubGlobal("fetch", fetchMock);
    await settleOmegaConsoleSwitch();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(gatewayProbeState()).toBe(GATEWAY_STATE.IDLE);
    expect(isOmegaConsoleEnabled()).toBe(true);
  });

  it("follows the runtime config's 0 over the probe", async () => {
    window.__FUTURE_AGI_CONFIG__ = { VITE_OMEGA_CONSOLE: "0" };
    const fetchMock = vi.fn(async () => gatewayLive());
    vi.stubGlobal("fetch", fetchMock);
    await settleOmegaConsoleSwitch();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(isOmegaConsoleEnabled()).toBe(false);
  });
});
