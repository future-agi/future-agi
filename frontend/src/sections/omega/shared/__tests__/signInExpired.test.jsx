import React from "react";
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  HEALTHZ_PROBE,
  OMEGA_STATE,
  OmegaError,
  SIGN_IN_EXPIRED_ACTION,
  SIGN_IN_EXPIRED_DESCRIPTION,
  SIGN_IN_EXPIRED_TITLE,
  checkSignInExpired,
  createOmegaClient,
  openOmegaStream,
  probeOmegaSession,
  probeSignInHealthz,
  resetSignInProbe,
} from "../index";
import {
  isUnanswered,
  makeErrorText,
  maySendAgain,
} from "../../sandboxes/api/makeOnce";
import { leftBefore } from "../../sandboxes/lib/notSent";
import { sandboxErrorText } from "../../sandboxes/lib/offerCopy";
import SandboxErrorState from "../../sandboxes/components/SandboxErrorState";
import DeploymentErrorState from "../../deployments/components/DeploymentErrorState";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-1" }),
}));

const opaqueRedirect = () => ({
  type: "opaqueredirect",
  status: 0,
  ok: false,
  headers: new Headers(),
});

const jsonResponse = (body, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });

const htmlResponse = (status = 200) =>
  new Response("<!doctype html><html><body>Sign in</body></html>", {
    status,
    headers: { "content-type": "text/html; charset=utf-8" },
  });

afterEach(() => {
  resetSignInProbe();
  vi.restoreAllMocks();
});

describe("checkSignInExpired", () => {
  it("asks <base>/healthz with same-origin, no-store and manual redirect", async () => {
    const fetchImpl = vi.fn(async () => opaqueRedirect());
    await expect(
      checkSignInExpired({ fetchImpl, basePath: "/omega/api" }),
    ).resolves.toBe(true);
    expect(fetchImpl).toHaveBeenCalledTimes(1);
    expect(fetchImpl).toHaveBeenCalledWith(
      "/omega/api/healthz",
      expect.objectContaining({
        method: "GET",
        credentials: "same-origin",
        cache: "no-store",
        redirect: "manual",
      }),
    );
  });

  it.each([
    ["opaqueredirect", () => opaqueRedirect(), true],
    ["302 redirect status", () => ({ status: 302, ok: false }), true],
    ["401 challenge", () => new Response("Sign in", { status: 401 }), true],
    ["403 challenge", () => new Response("Denied", { status: 403 }), true],
    ["200 JSON gateway live", () => jsonResponse({ live: true }), false],
    ["200 HTML SPA fallback", () => htmlResponse(200), false],
    [
      "404 not configured",
      () => jsonResponse({ error: "not_found" }, 404),
      false,
    ],
    ["502 bad gateway", () => htmlResponse(502), false],
    ["503 draining", () => jsonResponse({ error: "draining" }, 503), false],
  ])("classifies %s as %s", async (_name, make, expected) => {
    await expect(
      checkSignInExpired({ fetchImpl: async () => make() }),
    ).resolves.toBe(expected);
  });

  it("returns false when fetch rejects and deduplicates concurrent in-flight calls", async () => {
    await expect(
      checkSignInExpired({
        fetchImpl: async () => {
          throw new TypeError("Failed to fetch");
        },
      }),
    ).resolves.toBe(false);

    let resolveFetch;
    const fetchImpl = vi.fn(
      () =>
        new Promise((resolve) => {
          resolveFetch = resolve;
        }),
    );
    const first = checkSignInExpired({ fetchImpl, basePath: "/omega/api" });
    const second = checkSignInExpired({ fetchImpl, basePath: "/omega/api" });
    expect(fetchImpl).toHaveBeenCalledTimes(1);
    resolveFetch(opaqueRedirect());
    await expect(Promise.all([first, second])).resolves.toEqual([true, true]);
  });
});

describe("probeSignInHealthz", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it.each([
    ["opaqueredirect", () => opaqueRedirect(), HEALTHZ_PROBE.EXPIRED],
    [
      "302 redirect status",
      () => ({ status: 302, ok: false }),
      HEALTHZ_PROBE.EXPIRED,
    ],
    [
      "401 challenge",
      () => new Response("Sign in", { status: 401 }),
      HEALTHZ_PROBE.EXPIRED,
    ],
    [
      "403 challenge",
      () => new Response("Denied", { status: 403 }),
      HEALTHZ_PROBE.EXPIRED,
    ],
    [
      "200 JSON gateway live",
      () => jsonResponse({ live: true }),
      HEALTHZ_PROBE.LIVE,
    ],
    [
      "200 JSON gateway off",
      () => jsonResponse({ live: false }),
      HEALTHZ_PROBE.DOWN,
    ],
    [
      "200 JSON unrelated body",
      () => jsonResponse({ ok: true }),
      HEALTHZ_PROBE.DOWN,
    ],
    ["200 HTML SPA fallback", () => htmlResponse(200), HEALTHZ_PROBE.DOWN],
    [
      "404 not configured",
      () => jsonResponse({ error: "not_found" }, 404),
      HEALTHZ_PROBE.DOWN,
    ],
    [
      "malformed JSON 200",
      () =>
        new Response("{not json", {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
      HEALTHZ_PROBE.DOWN,
    ],
    [
      "200 JSON response without json()",
      () => ({
        ok: true,
        status: 200,
        headers: new Headers({ "content-type": "application/json" }),
      }),
      HEALTHZ_PROBE.DOWN,
    ],
    ["429 throttled", () => jsonResponse({}, 429), HEALTHZ_PROBE.SILENT],
    ["502 bad gateway", () => htmlResponse(502), HEALTHZ_PROBE.SILENT],
    [
      "503 draining",
      () => jsonResponse({ error: "draining" }, 503),
      HEALTHZ_PROBE.SILENT,
    ],
    [
      "network error response type",
      () => ({ type: "error", status: 0, ok: false }),
      HEALTHZ_PROBE.SILENT,
    ],
    [
      "status 0 non-redirect",
      () => ({ type: "default", status: 0, ok: false }),
      HEALTHZ_PROBE.SILENT,
    ],
    ["undefined response", () => undefined, HEALTHZ_PROBE.SILENT],
    [
      "mid-body network drop",
      () => ({
        ok: true,
        status: 200,
        headers: new Headers({ "content-type": "application/json" }),
        json: async () => {
          throw new TypeError("network error");
        },
      }),
      HEALTHZ_PROBE.SILENT,
    ],
  ])("classifies %s as %s", async (_name, make, expected) => {
    await expect(
      probeSignInHealthz({ fetchImpl: async () => make() }),
    ).resolves.toBe(expected);
  });

  it("resolves SILENT on fetch rejection or synchronous throw", async () => {
    await expect(
      probeSignInHealthz({
        fetchImpl: async () => {
          throw new TypeError("Failed to fetch");
        },
      }),
    ).resolves.toBe(HEALTHZ_PROBE.SILENT);

    await expect(
      probeSignInHealthz({
        fetchImpl: () => {
          throw new TypeError("fetch unavailable");
        },
      }),
    ).resolves.toBe(HEALTHZ_PROBE.SILENT);
  });

  it("resolves SILENT and aborts on timeout while fetch or response.json() hangs", async () => {
    vi.useFakeTimers();

    let fetchSignal;
    const hangingFetch = vi.fn((_url, init) => {
      fetchSignal = init.signal;
      return new Promise(() => {});
    });
    const fetchTimedOut = probeSignInHealthz({
      fetchImpl: hangingFetch,
      timeoutMs: 500,
    });
    await vi.advanceTimersByTimeAsync(500);
    await expect(fetchTimedOut).resolves.toBe(HEALTHZ_PROBE.SILENT);
    expect(fetchSignal.aborted).toBe(true);

    let jsonSignal;
    const hangingJson = vi.fn(() => new Promise(() => {}));
    const hangingJsonFetch = vi.fn((_url, init) => {
      jsonSignal = init.signal;
      return Promise.resolve({
        ok: true,
        status: 200,
        headers: new Headers({ "content-type": "application/json" }),
        json: hangingJson,
      });
    });
    const jsonTimedOut = probeSignInHealthz({
      fetchImpl: hangingJsonFetch,
      timeoutMs: 500,
    });
    await Promise.resolve();
    await Promise.resolve();
    expect(hangingJson).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(500);
    await expect(jsonTimedOut).resolves.toBe(HEALTHZ_PROBE.SILENT);
    expect(jsonSignal.aborted).toBe(true);

    let resolveLate;
    const lateJson = vi.fn(async () => ({ live: true }));
    const lateFetch = vi.fn(
      () =>
        new Promise((resolve) => {
          resolveLate = resolve;
        }),
    );
    const lateTimedOut = probeSignInHealthz({
      fetchImpl: lateFetch,
      timeoutMs: 500,
    });
    await vi.advanceTimersByTimeAsync(500);
    await expect(lateTimedOut).resolves.toBe(HEALTHZ_PROBE.SILENT);
    resolveLate({
      ok: true,
      status: 200,
      headers: new Headers({ "content-type": "application/json" }),
      json: lateJson,
    });
    await Promise.resolve();
    await Promise.resolve();
    expect(lateJson).not.toHaveBeenCalled();
  });

  it("deduplicates concurrent probeSignInHealthz and checkSignInExpired calls into one fetch", async () => {
    let resolveFirst;
    const fetchImpl = vi.fn(
      () =>
        new Promise((resolve) => {
          resolveFirst = resolve;
        }),
    );
    const probe = probeSignInHealthz({ fetchImpl, basePath: "/omega/api" });
    const check = checkSignInExpired({ fetchImpl, basePath: "/omega/api" });
    expect(fetchImpl).toHaveBeenCalledTimes(1);
    resolveFirst(jsonResponse({ live: true }));
    await expect(Promise.all([probe, check])).resolves.toEqual([
      HEALTHZ_PROBE.LIVE,
      false,
    ]);
  });
});

describe("omegaClient signInExpired marking", () => {
  const mint = async () => ({ token: "omega_delegate_a.b.1", expiresAt: 0 });

  it("keeps network_error and marks signInExpired when a data call throws and /healthz redirects", async () => {
    const fetchImpl = vi.fn(async (url, init) => {
      if (url === "/omega/api/healthz" && init?.redirect === "manual") {
        return opaqueRedirect();
      }
      throw new TypeError("Failed to fetch");
    });
    const client = createOmegaClient({
      basePath: "/omega/api",
      fetchImpl,
      mintAssertion: mint,
    });

    const result = await client.omegaFetch("/workspace/sandboxes");
    expect(result).toMatchObject({
      ok: false,
      state: OMEGA_STATE.UNAVAILABLE,
      status: null,
      code: "network_error",
      signInExpired: true,
    });

    await expect(
      client.omegaJson("/workspace/sandboxes"),
    ).rejects.toMatchObject({
      name: "OmegaError",
      state: OMEGA_STATE.UNAVAILABLE,
      status: null,
      code: "network_error",
      signInExpired: true,
    });
  });

  it("marks signInExpired on a key request with no answer, an HTML body, and an old worker 503 Offline", async () => {
    const proxyFetch = vi.fn(async (url, init) => {
      if (url === "/omega/api/healthz" && init?.redirect === "manual") {
        return opaqueRedirect();
      }
      throw new Error(`unexpected ${url}`);
    });

    // 1. Key request with no answer (status: null)
    const mintClient = createOmegaClient({
      basePath: "/omega/api",
      fetchImpl: proxyFetch,
      mintAssertion: async () => {
        throw new OmegaError({
          state: OMEGA_STATE.UNAVAILABLE,
          status: null,
          code: "session_exchange_unavailable",
          message: "Omega isn't available here right now.",
        });
      },
    });
    const mintRes = await mintClient.omegaFetch("/workspace/deployments");
    expect(mintRes).toMatchObject({
      ok: false,
      state: OMEGA_STATE.UNAVAILABLE,
      status: null,
      code: "session_exchange_unavailable",
      signInExpired: true,
    });

    // 2. HTML 200 body (same-origin sign-in page)
    const html200Client = createOmegaClient({
      basePath: "/omega/api",
      fetchImpl: async (url, init) =>
        url === "/omega/api/healthz" && init?.redirect === "manual"
          ? opaqueRedirect()
          : htmlResponse(200),
      mintAssertion: mint,
    });
    expect(
      await html200Client.omegaFetch("/workspace/deployments"),
    ).toMatchObject({
      ok: false,
      state: OMEGA_STATE.ERROR,
      status: 200,
      code: "malformed_response",
      signInExpired: true,
    });

    // 3. Old service worker's synthetic 503 Offline
    const sw503Client = createOmegaClient({
      basePath: "/omega/api",
      fetchImpl: async (url, init) =>
        url === "/omega/api/healthz" && init?.redirect === "manual"
          ? opaqueRedirect()
          : new Response("Offline", { status: 503 }),
      mintAssertion: mint,
    });
    expect(
      await sw503Client.omegaFetch("/workspace/deployments"),
    ).toMatchObject({
      ok: false,
      state: OMEGA_STATE.UNAVAILABLE,
      status: 503,
      signInExpired: true,
    });

    // 4. Non-JSON 401 and 403 proxy challenges (text/plain and empty body)
    for (const [status, body] of [
      [401, "Sign in"],
      [403, ""],
    ]) {
      const challengeClient = createOmegaClient({
        basePath: "/omega/api",
        fetchImpl: async (url, init) =>
          url === "/omega/api/healthz" && init?.redirect === "manual"
            ? opaqueRedirect()
            : new Response(body, { status }),
        mintAssertion: mint,
      });
      expect(
        await challengeClient.omegaFetch("/workspace/deployments"),
      ).toMatchObject({
        ok: false,
        status,
        signInExpired: true,
      });
    }

    // 5. 200 HTML body without content-type header
    const untypedHtmlClient = createOmegaClient({
      basePath: "/omega/api",
      fetchImpl: async (url, init) =>
        url === "/omega/api/healthz" && init?.redirect === "manual"
          ? opaqueRedirect()
          : new Response("<html>Sign in</html>", { status: 200 }),
      mintAssertion: mint,
    });
    expect(
      await untypedHtmlClient.omegaFetch("/workspace/deployments"),
    ).toMatchObject({
      ok: false,
      state: OMEGA_STATE.ERROR,
      status: 200,
      code: "malformed_response",
      signInExpired: true,
    });
  });

  it("does not mark signInExpired when the gateway is genuinely down or answers JSON 401", async () => {
    const downClient = createOmegaClient({
      basePath: "/omega/api",
      fetchImpl: async () => {
        throw new TypeError("Failed to fetch");
      },
      mintAssertion: mint,
    });
    const downRes = await downClient.omegaFetch("/workspace/sandboxes");
    expect(downRes.code).toBe("network_error");
    expect(downRes.signInExpired).toBeUndefined();

    const fetch401 = vi.fn(async () =>
      jsonResponse({ error: "unauthorized", message: "bad token" }, 401),
    );
    const json401Client = createOmegaClient({
      basePath: "/omega/api",
      fetchImpl: fetch401,
      mintAssertion: mint,
    });
    const res401 = await json401Client.omegaFetch("/workspace/sandboxes");
    expect(res401.status).toBe(401);
    expect(res401.signInExpired).toBeUndefined();
    expect(fetch401).toHaveBeenCalledTimes(1);
  });

  it("preserves signInExpired through probeOmegaSession when mintAssertion carries it", async () => {
    const probed = await probeOmegaSession({
      fetchImpl: async () => jsonResponse({ ready: true }),
      mintAssertion: async () => {
        throw new OmegaError({
          state: OMEGA_STATE.UNAVAILABLE,
          status: null,
          code: "session_exchange_unavailable",
          signInExpired: true,
        });
      },
    });
    expect(probed.signInExpired).toBe(true);
  });

  it("keeps gateway_unavailable and marks signInExpired on probeOmegaSession when /readyz fails behind an expired proxy", async () => {
    const expiredProbe = await probeOmegaSession({
      mintAssertion: mint,
      fetchImpl: async (url, init) => {
        if (url === "/omega/api/healthz" && init?.redirect === "manual") {
          return opaqueRedirect();
        }
        throw new TypeError("Failed to fetch");
      },
    });
    expect(expiredProbe).toMatchObject({
      state: OMEGA_STATE.UNAVAILABLE,
      code: "gateway_unavailable",
      signInExpired: true,
    });

    const downProbe = await probeOmegaSession({
      mintAssertion: mint,
      fetchImpl: async () => {
        throw new TypeError("Failed to fetch");
      },
    });
    expect(downProbe.code).toBe("gateway_unavailable");
    expect(downProbe.signInExpired).toBe(false);
  });
});

describe("omegaStream with signInExpired", () => {
  it("stops immediately without looping reconnects when signInExpired is true", async () => {
    const omegaFetch = vi.fn(async () => ({
      ok: false,
      state: OMEGA_STATE.UNAVAILABLE,
      status: null,
      code: "network_error",
      signInExpired: true,
    }));
    const states = [];
    const stream = openOmegaStream("/workspace/deployments/dep-1/logs", {
      omegaFetch,
      onState: (s) => states.push(s),
      retryDelayMs: 1,
      maxReconnects: 5,
    });
    const done = await stream.done;
    expect(done).toMatchObject({
      ok: false,
      code: "network_error",
      signInExpired: true,
    });
    expect(omegaFetch).toHaveBeenCalledTimes(1);
    expect(states).toHaveLength(1);
  });
});

describe("makeOnce and sandboxErrorText when sign-in expires", () => {
  it("stops retrying immediately on signInExpired and keeps may-have-been-made only when the request may have left", () => {
    const expiredLost = new OmegaError({
      state: OMEGA_STATE.UNAVAILABLE,
      status: null,
      code: "network_error",
      signInExpired: true,
    });
    const expiredSignIn = new OmegaError({
      state: OMEGA_STATE.ERROR,
      status: 200,
      code: "malformed_response",
      signInExpired: true,
    });
    const expired401 = new OmegaError({
      state: OMEGA_STATE.REFUSED,
      status: 401,
      code: null,
      message:
        "Future AGI couldn't confirm your sign-in with Omega. Try again in a moment. If it keeps happening, contact Future AGI support.",
      signInExpired: true,
    });
    const plainMalformed200 = new OmegaError({
      state: OMEGA_STATE.ERROR,
      status: 200,
      code: "malformed_response",
    });
    const expiredBeforeSend = new OmegaError({
      state: OMEGA_STATE.UNAVAILABLE,
      status: null,
      code: "session_exchange_unavailable",
      signInExpired: true,
    });
    const expiredAfterSend = leftBefore(
      new OmegaError({
        state: OMEGA_STATE.UNAVAILABLE,
        status: null,
        code: "session_exchange_unavailable",
        signInExpired: true,
      }),
    );

    expect(maySendAgain(0, expiredSignIn, 0)).toBe(false);
    expect(maySendAgain(0, expired401, 0)).toBe(false);
    expect(maySendAgain(0, plainMalformed200, 0)).toBe(false);
    expect(maySendAgain(0, expiredBeforeSend, 0)).toBe(false);
    expect(sandboxErrorText(expiredLost)).toBe(
      "Your sign-in to this site has expired. Reload the page.",
    );
    expect(sandboxErrorText(expiredSignIn)).toBe(
      "Your sign-in to this site has expired. Reload the page.",
    );
    expect(sandboxErrorText(expired401)).toBe(
      "Your sign-in to this site has expired. Reload the page.",
    );
    expect(isUnanswered(expiredSignIn)).toBe(true);
    expect(isUnanswered(expired401)).toBe(true);
    expect(isUnanswered(plainMalformed200)).toBe(true);
    expect(isUnanswered(expiredBeforeSend)).toBe(false);
    expect(isUnanswered(expiredAfterSend)).toBe(true);

    for (const error of [
      expiredLost,
      expiredSignIn,
      expired401,
      expiredAfterSend,
    ]) {
      const text = makeErrorText(error, {
        what: "The new sandbox",
        where: "the list of sandboxes",
      });
      expect(text).toContain(
        "Your sign-in to this site has expired. Reload the page.",
      );
      expect(text).toContain("may have been made all the same");
    }
    expect(
      makeErrorText(plainMalformed200, {
        what: "The new sandbox",
        where: "the list of sandboxes",
      }),
    ).toContain("may have been made all the same");
    expect(
      makeErrorText(expiredBeforeSend, {
        what: "The new sandbox",
        where: "the list of sandboxes",
      }),
    ).toBe("Your sign-in to this site has expired. Reload the page.");
  });
});

describe("Error panels with signInExpired", () => {
  it("renders the sign-in expired copy and Reload page button on SandboxErrorState and DeploymentErrorState", () => {
    const expiredError = {
      state: OMEGA_STATE.UNAVAILABLE,
      status: null,
      code: "network_error",
      signInExpired: true,
    };

    const queryClient = new QueryClient();
    const { unmount } = render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <SandboxErrorState error={expiredError} onRetry={vi.fn()} />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(screen.getByText(SIGN_IN_EXPIRED_TITLE)).toBeInTheDocument();
    expect(screen.getByText(SIGN_IN_EXPIRED_DESCRIPTION)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: SIGN_IN_EXPIRED_ACTION }),
    ).toBeInTheDocument();
    unmount();

    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <DeploymentErrorState error={expiredError} onRetry={vi.fn()} />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(screen.getByText(SIGN_IN_EXPIRED_TITLE)).toBeInTheDocument();
    expect(screen.getByText(SIGN_IN_EXPIRED_DESCRIPTION)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: SIGN_IN_EXPIRED_ACTION }),
    ).toBeInTheDocument();
  });
});
