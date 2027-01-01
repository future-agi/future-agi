import { AxiosHeaders } from "axios";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  capture: vi.fn(),
  collector: { host: "https://collector.example.test" },
  auth: { refreshing: false, rememberMe: true, refreshToken: "synthetic-refresh" },
  queue: [],
  refreshTokenRequest: vi.fn(),
}));

vi.mock("src/config-global", () => ({
  HOST_API: "https://api.example.test/service",
  get POSTHOG_HOST() {
    return mocks.collector.host;
  },
  POSTHOG_KEY: "phc_test",
  CURRENT_ENVIRONMENT: "test",
}));
// The event goes through the real trackEvent allowlist; only the SDK call is
// replaced.
vi.mock("src/utils/PostHog/posthog", () => ({
  trackPostHogEvent: mocks.capture,
  resetPostHogUser: vi.fn(),
}));
vi.mock("src/utils/logger", () => ({
  default: { debug: vi.fn(), warn: vi.fn(), error: vi.fn() },
}));
vi.mock("src/api/contracts/openapi-contract-lazy", () => ({
  checkRequestContract: (config) => config,
  checkResponseContract: (response) => response,
}));
vi.mock("src/auth/context/jwt/utils", () => ({
  addToQueue: (entry) => mocks.queue.push(entry),
  clearTokens: vi.fn(),
  getIsRefreshing: () => mocks.auth.refreshing,
  getRefreshToken: () => mocks.auth.refreshToken,
  hasRefreshCredential: () => Boolean(mocks.auth.refreshToken),
  getRememberMe: () => mocks.auth.rememberMe,
  processQueue: (error, token) =>
    mocks.queue
      .splice(0)
      .forEach((entry) => (error ? entry.reject(error) : entry.resolve(token))),
  refreshTokenRequest: mocks.refreshTokenRequest,
  setIsRefreshing: vi.fn(),
  setSession: vi.fn(),
}));

import * as analytics from "../Mixpanel/mixpanel";
import client, { readQuery } from "../axios";
import { setApiErrorPageRoutes, trackApiError } from "../apiErrorEvent";

const API = "https://api.example.test/service";
const UUID = "7b0d3c2e-5f1a-4c8e-9d2b-3a4f5e6d7c8b";
const HEX = "a3f9c27e41b08d5f6e2a9c4b7d1e0f38";
const KEYS = [
  "dropped_count",
  "duration_ms",
  "error_code",
  "method",
  "page",
  "route",
  "sample_rate",
  "status_code",
  "transport_code",
];

// A small router supplied by the test, shaped like the app's declarations:
// users/:userId beside a static users page, settings words, skills with
// static siblings of :skillId, and Observe tabs under a project.
const ROUTES = [
  { path: "/", element: null },
  { path: "/shared/:token" },
  {
    path: "dashboard",
    children: [
      { path: "users" },
      { path: "users/:userId" },
      { path: "settings", children: [{ path: "developer" }, { path: "admin" }] },
      {
        path: "skills",
        children: [
          { index: true },
          { path: "reviews" },
          { path: ":skillId" },
          { path: ":skillId/edit" },
        ],
      },
      {
        path: "observe/:observeId",
        children: [{ path: "llm-tracing" }, { path: "sessions" }],
      },
    ],
  },
  { path: "*" },
];

const onRequest = (config) =>
  client.interceptors.request.handlers.find((handler) => handler?.fulfilled)
    .fulfilled(config);
const onError = (error) =>
  client.interceptors.response.handlers.find((handler) => handler?.rejected)
    .rejected(error);

const request = (url, extra = {}) => ({
  url,
  method: "get",
  baseURL: API,
  headers: {},
  ...extra,
});
const httpError = (config, status, data = {}, extra = {}) => ({
  config,
  code: status >= 500 ? "ERR_BAD_RESPONSE" : "ERR_BAD_REQUEST",
  request: {},
  response: { status, data, config, headers: {} },
  ...extra,
});
const succeed = vi.fn(async (config) => ({
  status: 200,
  statusText: "OK",
  data: {},
  headers: {},
  config,
}));
const events = () =>
  mocks.capture.mock.calls
    .filter(([name]) => name === "api_error")
    .map(([, properties]) => properties);
const setPage = (address) => window.history.replaceState({}, "", address);
const settle = (promise) => promise.then(
  () => undefined,
  () => undefined,
);

let withdrawRoutes;
let windowStart = 0;
beforeEach(() => {
  // Give each test fresh limiter windows without resetting the app modules.
  windowStart += 120_000;
  vi.spyOn(performance, "now").mockReturnValue(windowStart);
  mocks.capture.mockReset().mockReturnValue(true);
  mocks.refreshTokenRequest.mockReset();
  succeed.mockClear();
  mocks.queue.length = 0;
  Object.assign(mocks.auth, {
    refreshing: false,
    rememberMe: true,
    refreshToken: "synthetic-refresh",
  });
  mocks.collector.host = "https://collector.example.test";
  vi.spyOn(Math, "random").mockReturnValue(0.99);
  withdrawRoutes = setApiErrorPageRoutes(ROUTES);
});

afterEach(() => {
  withdrawRoutes();
  vi.restoreAllMocks();
  localStorage.clear();
  setPage("/");
});

describe("api_error properties", () => {
  it("sends exactly the nine properties, with templates and elapsed time", async () => {
    setPage(`/dashboard/observe/${UUID}/sessions?filter=private#row-${HEX}`);
    const config = await onRequest(
      request(`/tracer/project/${UUID}/`, { method: "PATCH" }),
    );
    performance.now.mockReturnValue(windowStart + 250.6);

    await expect(
      onError(
        httpError(config, 503, {
          error_code: "SERVICE_UNAVAILABLE",
          message: `private detail ${HEX}`,
        }),
      ),
    ).rejects.toMatchObject({ statusCode: 503 });

    expect(events()).toStrictEqual([
      {
        route: "/tracer/project/{id}/",
        method: "patch",
        status_code: 503,
        transport_code: "none",
        error_code: "SERVICE_UNAVAILABLE",
        duration_ms: 251,
        page: "/dashboard/observe/{id}/sessions",
        sample_rate: 1,
        dropped_count: 0,
      },
    ]);
    expect(Object.keys(events()[0]).sort()).toEqual(KEYS);
    expect(JSON.stringify(mocks.capture.mock.calls)).not.toMatch(
      new RegExp(`${UUID}|${HEX}|private`),
    );
  });

  it("keeps the first attempt's start when a request is retried", async () => {
    const first = await onRequest(request("/tracer/project/42/"));
    performance.now.mockReturnValue(windowStart + 490);
    const retried = await onRequest({ ...first });
    performance.now.mockReturnValue(windowStart + 890);
    await settle(onError(httpError(retried, 500)));
    expect(events()).toEqual([expect.objectContaining({ duration_ms: 890 })]);
  });

  it.each([
    ["OPTIONS", "other"],
    [undefined, "other"],
    ["DELETE", "delete"],
  ])("reports method %s as %s", async (method, expected) => {
    await settle(onError(httpError(request("/tracer/project/42/", { method }), 500)));
    expect(events()).toEqual([expect.objectContaining({ method: expected })]);
  });
});

describe("api_error emission and sampling", () => {
  it.each([500, 502, 503, 504])("always sends a final %i", async (status) => {
    await settle(onError(httpError(request("/tracer/project/42/"), status)));
    expect(events()).toEqual([
      expect.objectContaining({ status_code: status, sample_rate: 1 }),
    ]);
    expect(Math.random).not.toHaveBeenCalled();
  });

  it.each([
    [{ code: "ERR_NETWORK", request: {} }, "ERR_NETWORK"],
    [{ request: {} }, "ERR_NETWORK"],
    [{ code: "ECONNABORTED", request: {} }, "ECONNABORTED"],
    [{ code: "ETIMEDOUT", request: {} }, "ETIMEDOUT"],
  ])("always sends a transport failure (%o)", async (failure, transport) => {
    await expect(
      onError({ config: request("/tracer/project/42/"), ...failure }),
    ).rejects.toMatchObject({ transportCode: transport });
    expect(events()).toStrictEqual([
      {
        route: "/tracer/project/{id}/",
        method: "get",
        status_code: 0,
        transport_code: transport,
        error_code: "none",
        duration_ms: 0,
        page: "/",
        sample_rate: 1,
        dropped_count: 0,
      },
    ]);
  });

  it.each([403, 404, 400, 422])("samples a final %i at 25 percent", async (status) => {
    Math.random.mockReturnValue(0.25);
    await settle(onError(httpError(request("/tracer/project/42/"), status)));
    expect(events()).toEqual([]);

    Math.random.mockReturnValue(0.2499);
    await settle(onError(httpError(request("/tracer/project/42/"), status)));
    expect(events()).toEqual([
      expect.objectContaining({ status_code: status, sample_rate: 0.25 }),
    ]);
  });

  it("sends nothing for a cancelled request", async () => {
    Math.random.mockReturnValue(0);
    await expect(
      onError({
        config: request("/tracer/project/42/"),
        code: "ERR_CANCELED",
        message: "canceled",
      }),
    ).rejects.toMatchObject({ transportCode: "ERR_CANCELED" });
    expect(events()).toEqual([]);
  });

  it("sends nothing for a failure without a status or transport code", async () => {
    await expect(
      onError(new Error("Context credentials cannot be combined")),
    ).rejects.toMatchObject({ message: "Context credentials cannot be combined" });
    expect(events()).toEqual([]);
  });

  // trackEvent catches a failing SDK call itself, so this case does not
  // depend on the interceptor's guard; the cases below do.
  it("keeps the caller's error when the SDK call fails", async () => {
    mocks.capture.mockImplementation(() => {
      throw new Error("synthetic transport failure");
    });
    await expect(
      onError(httpError(request("/tracer/project/42/"), 503, { detail: "x" })),
    ).rejects.toMatchObject({ statusCode: 503, detail: "x" });
  });

  // These failures are thrown synchronously inside trackApiError, before
  // trackEvent is reached, so only the interceptor's own guard keeps them from
  // replacing the caller's error.
  const analyticsFailure = new Error("synthetic analytics failure");
  const throwAnalyticsFailure = () => {
    throw analyticsFailure;
  };

  it.each([
    [
      "while timing a final 5xx",
      503,
      () => {
        const config = request("/tracer/project/42/");
        const startedAt = vi.fn(throwAnalyticsFailure);
        // Read only by trackApiError in the error path.
        Object.defineProperty(config, "_apiErrorStartedAt", {
          get: startedAt,
          enumerable: true,
        });
        return { config, thrower: startedAt };
      },
    ],
    [
      "while reading the rate limiter clock",
      503,
      () => {
        performance.now.mockImplementationOnce(throwAnalyticsFailure);
        return { config: request("/tracer/project/42/"), thrower: performance.now };
      },
    ],
    [
      "while sampling a final 4xx",
      404,
      () => {
        Math.random.mockImplementation(throwAnalyticsFailure);
        return { config: request("/tracer/project/42/"), thrower: Math.random };
      },
    ],
  ])(
    "keeps the caller's error when the event throws %s",
    async (_label, status, arrange) => {
      const { config, thrower } = arrange();
      const outcome = await onError(httpError(config, status, { detail: "x" })).then(
        () => {
          throw new Error("expected the request to be rejected");
        },
        (rejection) => rejection,
      );
      expect(thrower).toHaveBeenCalled();
      expect(outcome).not.toBe(analyticsFailure);
      expect(outcome).toStrictEqual({
        detail: "x",
        statusCode: status,
        transportCode: status >= 500 ? "ERR_BAD_RESPONSE" : "ERR_BAD_REQUEST",
      });
      expect(events()).toEqual([]);
    },
  );

  it("keeps the refresh failure as the caller's error when the event throws", async () => {
    Math.random.mockImplementation(throwAnalyticsFailure);
    const refusal = { statusCode: 401 };
    mocks.refreshTokenRequest.mockRejectedValue(refusal);
    const outcome = await onError(
      httpError(request("/accounts/user-info/"), 401),
    ).then(
      () => {
        throw new Error("expected the request to be rejected");
      },
      (rejection) => rejection,
    );
    expect(Math.random).toHaveBeenCalled();
    expect(outcome).toBe(refusal);
    expect(events()).toEqual([]);
  });
});

describe("api_error and pre-authentication requests", () => {
  it.each([
    ["post", "/accounts/token/", "LOGIN_INVALID_CREDENTIALS"],
    ["post", "/accounts/signup/", "SIGNUP_VALIDATION_FAILED"],
    ["post", "/accounts/aws-marketplace/signup/"],
    ["post", "/accounts/gcp-marketplace/signup/"],
    ["post", "/accounts/password-reset-initiate/"],
    ["post", `/accounts/password-reset-confirm/${UUID}/${HEX}/`],
    ["get", `/accounts/activate/${UUID}/${HEX}/`],
    ["get", `/accounts/accept-invitation/${UUID}/${HEX}/`],
    ["post", `/accounts/accept-invitation/${UUID}/${HEX}/`],
    ["get", "/saml2_auth/login/?provider=example"],
    ["get", "/saml2_auth/idp-login/"],
    ["post", "/accounts/2fa/verify/totp/"],
    ["post", "/accounts/2fa/verify/recovery/"],
    ["post", "/accounts/2fa/verify/passkey/options/"],
    ["post", "/accounts/2fa/verify/passkey/"],
    ["post", "/accounts/passkey/authenticate/options/"],
    ["post", "/accounts/passkey/authenticate/verify/"],
    ["get", "/accounts/config/"],
    ["post", "/accounts/aws-marketplace/verify-token/"],
    ["post", "/accounts/gcp-marketplace/verify-token/"],
    ["post", "/accounts/aws-marketplace/launch-software/"],
    ["post", "/saml2_auth/acs/"],
    ["get", "/saml2_auth/auth/callback/"],
    ["get", "/saml2_auth/complete/"],
    ["get", "/saml2_auth/github/callback/"],
    ["get", "/saml2_auth/microsoft/callback/"],
  ])("does not report a failed %s %s", async (method, url, errorCode = "INVALID_REQUEST") => {
    Math.random.mockReturnValue(0); // An eligible 400 would be sampled in.
    const error = httpError(request(url, { method }), 400, { error_code: errorCode });
    await expect(onError(error)).rejects.toMatchObject({ statusCode: 400 });
    expect(events()).toEqual([]);
  });

  it.each([
    ["post", "/accounts/token/refresh/", 401],
    ["get", "/accounts/user-info/", 500],
    ["post", "/accounts/2fa/totp/confirm/", 400],
  ])("still reports a failed %s %s", async (method, url, status) => {
    Math.random.mockReturnValue(0);
    await settle(onError(httpError(request(url, { method }), status)));
    expect(events()).toEqual([expect.objectContaining({ route: url, status_code: status })]);
  });
});

describe("api_error rate limits", () => {
  it("leaves all five remaining slots and counts no drops for pre-auth failures", () => {
    const config = request("/tracer/project/42/");
    for (let status = 510; status < 535; status += 1) {
      trackApiError(httpError(config, status));
    }
    expect(events()).toHaveLength(25);
    mocks.capture.mockClear();

    const login = httpError(request("/accounts/token/", { method: "post" }), 503);
    for (let i = 0; i < 6; i += 1) trackApiError(login);
    expect(events()).toEqual([]);

    const failure = httpError(config, 503);
    for (let i = 0; i < 5; i += 1) trackApiError(failure);
    expect(events().map(({ dropped_count }) => dropped_count)).toEqual([0, 0, 0, 0, 0]);
  });

  it("sends five of 1000 identical 503s and reports the 995 drops once", () => {
    const failure = httpError(request("/tracer/project/42/"), 503);
    for (let i = 0; i < 5; i += 1) trackApiError(failure);
    performance.now.mockReturnValue(windowStart + 59_999);
    for (let i = 5; i < 1000; i += 1) trackApiError(failure);
    expect(events()).toHaveLength(5);

    performance.now.mockReturnValue(windowStart + 60_000);
    trackApiError(failure);
    expect(events()).toHaveLength(6);
    expect(events().at(-1).dropped_count).toBe(995);
    trackApiError(failure);
    expect(events().at(-1).dropped_count).toBe(0);
  });

  it("sends 30 of 40 distinct keys and reports the ten global drops", () => {
    const config = request("/tracer/project/42/");
    for (let status = 500; status < 540; status += 1) {
      trackApiError(httpError(config, status));
    }
    expect(events()).toHaveLength(30);

    performance.now.mockReturnValue(windowStart + 60_000);
    trackApiError(httpError(config, 539));
    expect(events()).toHaveLength(31);
    expect(events().at(-1).dropped_count).toBe(10);
  });

  it("leaves global slots for other keys and counts a drop at both limits once", () => {
    const config = request("/tracer/project/42/");
    const failure = httpError(config, 500);
    for (let i = 0; i < 6; i += 1) trackApiError(failure);
    expect(events()).toHaveLength(5);

    for (let status = 501; status <= 525; status += 1) {
      trackApiError(httpError(config, status));
      expect(events().at(-1)).toMatchObject({
        status_code: status,
        dropped_count: status === 501 ? 1 : 0,
      });
    }
    trackApiError(failure);
    expect(events()).toHaveLength(30);

    performance.now.mockReturnValue(windowStart + 60_000);
    trackApiError(failure);
    expect(events()).toHaveLength(31);
    expect(events().at(-1).dropped_count).toBe(1);
  });

  it("preserves pending drops and both budgets when capture fails", () => {
    const config = request("/tracer/project/42/");
    for (let status = 510; status < 530; status += 1) {
      trackApiError(httpError(config, status));
    }
    for (let i = 0; i < 6; i += 1) trackApiError(httpError(config, 500));
    expect(events()).toHaveLength(25);

    const failure = httpError(config, 503);
    mocks.capture.mockReturnValueOnce(false);
    trackApiError(failure);
    expect(mocks.capture).toHaveLastReturnedWith(false);
    mocks.capture.mockClear();

    // All five remaining global slots can still be used by this key.
    for (let i = 0; i < 5; i += 1) trackApiError(failure);
    expect(events().map(({ dropped_count }) => dropped_count)).toEqual([1, 0, 0, 0, 0]);
  });

  it("shares a budget across IDs on one template but not across methods", () => {
    for (let id = 0; id < 6; id += 1) {
      trackApiError(httpError(request(`/tracer/project/${id}/`), 503));
    }
    const post = httpError(request("/tracer/project/42/", { method: "post" }), 503);
    for (let i = 0; i < 5; i += 1) trackApiError(post);
    expect(events()).toHaveLength(10);
    expect(events()[5]).toMatchObject({ method: "post", dropped_count: 1 });
    expect(events().at(-1)).toMatchObject({ method: "post", dropped_count: 0 });
  });

  it("does not spend budget or count drops for sampled-out 4xx failures", () => {
    const failure = httpError(request("/tracer/project/42/"), 404);
    Math.random.mockReturnValue(0.25);
    for (let i = 0; i < 40; i += 1) trackApiError(failure);
    expect(events()).toHaveLength(0);

    Math.random.mockReturnValue(0);
    for (let i = 0; i < 5; i += 1) trackApiError(failure);
    expect(events().map(({ dropped_count }) => dropped_count)).toEqual([0, 0, 0, 0, 0]);
  });
});

describe("api_error and the readQuery GET fallback", () => {
  const url = "/tracer/dashboard/metrics/";
  const rejectWith = (status) => (config) =>
    Promise.reject(httpError(config, status));

  it.each([200, 405, 500])(
    "reports only the final outcome when the GET returns %i",
    async (status) => {
      // A prematurely reported POST 405 would be sampled in.
      Math.random.mockReturnValue(0);
      const adapter = vi.fn()
        .mockImplementationOnce(rejectWith(405))
        .mockImplementationOnce(status === 200 ? succeed : rejectWith(status));
      const result = readQuery(url, { adapter });
      if (status === 200) {
        await expect(result).resolves.toMatchObject({ status });
        expect(events()).toEqual([]);
      } else {
        await expect(result).rejects.toMatchObject({ statusCode: status });
        expect(events()).toEqual([
          expect.objectContaining({ route: url, method: "get", status_code: status }),
        ]);
      }
      expect(adapter.mock.calls.map(([config]) => config.method)).toEqual([
        "post",
        "get",
      ]);
    },
  );

  it.each([0.2499, 0.25])(
    "samples the POST 405 once when the GET URL is too long (draw %f)",
    async (draw) => {
      Math.random.mockReturnValue(draw);
      const adapter = vi.fn(rejectWith(405));
      await expect(
        readQuery(url, { adapter, params: { cursor: "x".repeat(8192) } }),
      ).rejects.toThrow(/too large for legacy GET compatibility/);
      expect(adapter.mock.calls.map(([config]) => config.method)).toEqual(["post"]);
      expect(Math.random).toHaveBeenCalledTimes(1);
      const postFailure = expect.objectContaining({
        route: url,
        method: "post",
        status_code: 405,
        sample_rate: 0.25,
      });
      expect(events()).toEqual(draw < 0.25 ? [postFailure] : []);
    },
  );

  it("still reports a 405 on a direct POST to the same picker", async () => {
    Math.random.mockReturnValue(0);
    await expect(client.post(url, {}, { adapter: rejectWith(405) })).rejects
      .toMatchObject({ statusCode: 405 });
    expect(events()).toEqual([
      expect.objectContaining({ method: "post", status_code: 405 }),
    ]);
  });
});

describe("api_error and 401 handling", () => {
  const url = "/accounts/user-info/";

  it("sends nothing for a 401 that a token refresh recovers", async () => {
    Math.random.mockReturnValue(0);
    mocks.refreshTokenRequest.mockResolvedValueOnce({
      data: { access: "synthetic-access" },
    });
    await expect(
      onError(httpError(request(url, { adapter: succeed }), 401)),
    ).resolves.toMatchObject({ status: 200 });
    expect(succeed).toHaveBeenCalledTimes(1);
    expect(events()).toEqual([]);
  });

  it("sends nothing for a queued 401 retried after another request's refresh", async () => {
    Math.random.mockReturnValue(0);
    mocks.auth.refreshing = true;
    const pending = onError(httpError(request(url, { adapter: succeed }), 401));
    await vi.waitFor(() => expect(mocks.queue).toHaveLength(1));
    mocks.queue.shift().resolve("synthetic-access");
    await expect(pending).resolves.toMatchObject({ status: 200 });
    expect(events()).toEqual([]);
  });

  it("sends nothing for a shared-link request retried without the stale session", async () => {
    Math.random.mockReturnValue(0);
    setPage("/shared/synthetic-share-token");
    Object.assign(mocks.auth, { rememberMe: false, refreshToken: null });
    const config = request("/tracer/shared/synthetic-share-token/", {
      adapter: succeed,
      headers: { Authorization: "Bearer stale" },
    });
    await expect(onError(httpError(config, 401))).resolves.toMatchObject({
      status: 200,
    });
    expect(events()).toEqual([]);
  });

  const final401 = {
    "without a refresh token": () => {
      Object.assign(mocks.auth, { rememberMe: false, refreshToken: null });
      mocks.refreshTokenRequest.mockRejectedValue(new Error("No refresh token"));
      return onError(httpError(request(url), 401));
    },
    "when the refresh is refused": () => {
      mocks.refreshTokenRequest.mockRejectedValue({ statusCode: 401 });
      return onError(httpError(request(url), 401));
    },
    "when the refresh cannot complete": () => {
      mocks.refreshTokenRequest.mockRejectedValue({ statusCode: 503 });
      return onError(httpError(request(url), 401));
    },
    "after the retried request fails again": () =>
      onError(httpError(request(url, { _retry: true }), 401)),
    "when the refresh it waited for fails": async () => {
      mocks.auth.refreshing = true;
      const pending = onError(httpError(request(url), 401));
      await vi.waitFor(() => expect(mocks.queue).toHaveLength(1));
      mocks.queue.shift().reject({ statusCode: 401 });
      return pending;
    },
  };

  it.each(Object.entries(final401))(
    "samples a final 401 %s at 25 percent",
    async (_label, run) => {
      Math.random.mockReturnValue(0.25);
      await settle(run());
      expect(events()).toEqual([]);

      Math.random.mockReturnValue(0.2499);
      await settle(run());
      expect(events()).toStrictEqual([
        {
          route: "/accounts/user-info/",
          method: "get",
          status_code: 401,
          transport_code: "none",
          error_code: "none",
          duration_ms: 0,
          page: "/",
          sample_rate: 0.25,
          dropped_count: 0,
        },
      ]);
    },
  );
});

describe("api_error route and page templates", () => {
  it.each([
    [`/tracer/project/${UUID}/`, "/tracer/project/{id}/"],
    ["/tracer/project/12345/tags/", "/tracer/project/{id}/tags/"],
    [`/tracer/project/${HEX}/`, "/tracer/project/{id}/"],
    // Words that are literals elsewhere in the catalogue ("admin" under
    // /usage/, "analytics" under /agentcc/) are IDs at a parameter position.
    ["/tracer/project/admin/", "/tracer/project/{id}/"],
    ["/tracer/project/developer/tags/", "/tracer/project/{id}/tags/"],
    ["/model-hub/custom-models/analytics/", "/model-hub/custom-models/{id}/"],
    [
      `/tracer/shared/${HEX}/traces/${UUID}/`,
      "/tracer/shared/{id}/traces/{id}/",
    ],
    // Literals declared at that position stay.
    ["/tracer/project/list_projects/", "/tracer/project/list_projects/"],
    ["/usage/admin/pricing/", "/usage/admin/pricing/"],
    ["/api/public/ingestion?batch=1", "/api/public/ingestion"],
    // An encoded "/" stays inside its segment.
    [
      `/agentcc/request-logs/sessions/${encodeURIComponent(`admin/${UUID}`)}/`,
      "/agentcc/request-logs/sessions/{id}/",
    ],
    // Not declared, or declared only as part of a segment ("login{format}").
    ["/not-a-route/42/", "unmatched"],
    ["/saml2_auth/not-an-endpoint", "unmatched"],
    ["/tracer/project/42/unknown/", "unmatched"],
    ["/tracer//project/", "unmatched"],
    // Off the API origin or outside its mount.
    ["https://external.example.test/service/tracer/project/42/", "unmatched"],
    ["https://api.example.test/outside/tracer/project/42/", "unmatched"],
  ])("reports %s as %s", async (path, route) => {
    await settle(onError(httpError(request(path), 503)));
    expect(events()).toEqual([expect.objectContaining({ route })]);
    expect(JSON.stringify(events())).not.toMatch(
      new RegExp(`${UUID}|${HEX}|12345|42`),
    );
  });

  it("reports the remainder of a relayed path as one parameter", async () => {
    await settle(
      onError(
        httpError(
          request(`/simulate/api/harness/ingress/${HEX}/v1/chat/completions`),
          502,
          { error_code: "UPSTREAM_CODE" },
        ),
      ),
    );
    expect(events()).toEqual([
      expect.objectContaining({
        route: "/simulate/api/harness/ingress/{id}/{id}",
        // The relayed body is another service's.
        error_code: "none",
      }),
    ]);
  });

  it("never reads a code from a relayed response, even on an unmatched path", async () => {
    await settle(
      onError(
        httpError(
          request(`/simulate/api/harness/ingress/${HEX}/v1//chat`),
          502,
          { error_code: "UPSTREAM_CODE" },
        ),
      ),
    );
    expect(events()).toEqual([
      expect.objectContaining({ route: "unmatched", error_code: "none" }),
    ]);
  });

  it.each([
    ["/dashboard/users/admin", "/dashboard/users/{id}"],
    ["/dashboard/users/developer", "/dashboard/users/{id}"],
    [`/dashboard/users/${UUID}`, "/dashboard/users/{id}"],
    ["/dashboard/users/12345", "/dashboard/users/{id}"],
    ["/dashboard/settings/developer", "/dashboard/settings/developer"],
    ["/dashboard/skills/reviews", "/dashboard/skills/reviews"],
    ["/dashboard/skills/reviews/edit", "/dashboard/skills/{id}/edit"],
    [`/dashboard/observe/${HEX}/llm-tracing`, "/dashboard/observe/{id}/llm-tracing"],
    [`/shared/${HEX}?next=/x#y`, "/shared/{id}"],
    [`/unknown/${UUID}`, "/{id}"],
  ])("reports page %s as %s", async (address, page) => {
    setPage(address);
    await settle(onError(httpError(request("/tracer/project/42/"), 503)));
    expect(events()).toEqual([expect.objectContaining({ page })]);
    expect(JSON.stringify(events())).not.toMatch(
      new RegExp(`${UUID}|${HEX}|12345|admin|/x`),
    );
  });

  it("reports the page as unmatched before the router has published its routes", async () => {
    withdrawRoutes();
    setPage(`/dashboard/users/${UUID}`);
    await settle(onError(httpError(request("/tracer/project/42/"), 503)));
    expect(events()).toEqual([expect.objectContaining({ page: "unmatched" })]);
  });
});

describe("api_error error_code", () => {
  it("preserves result.error_code on a 409 instant eval confirmation", async () => {
    Math.random.mockReturnValue(0);
    const config = request("/tracer/instant-eval/start/", { method: "post" });
    const data = {
      status: false,
      code: "confirm_required",
      result: { error_code: "INSTANT_EVAL_CONFIRM", rows_to_read: 6000 },
    };
    await settle(onError(httpError(config, 409, data)));
    expect(events()).toEqual([
      expect.objectContaining({ status_code: 409, error_code: "INSTANT_EVAL_CONFIRM" }),
    ]);
  });

  it.each([
    [{ error_code: "SERVICE_UNAVAILABLE" }, "SERVICE_UNAVAILABLE"],
    // The backend envelope for errors raised with an explicit code.
    [
      { status: false, result: { error_code: "LOGIN_SERVICE_UNAVAILABLE" } },
      "LOGIN_SERVICE_UNAVAILABLE",
    ],
    [{ error_code: "UNDECLARED_CODE_123" }, "other"],
    [{ result: { error_code: "UNDECLARED_CODE_123" } }, "other"],
    [{ error_code: "none" }, "other"],
    [{ code: "NOT_THE_ERROR_CODE", detail: "x" }, "none"],
    [{ error_code: null }, "none"],
    [{ error_code: "lowercase" }, "other"],
    [{ error_code: "A".repeat(65) }, "other"],
    [{ error_code: 503 }, "other"],
    [{ error_code: "WITH SPACE" }, "other"],
    ["<html>Bad gateway</html>", "none"],
  ])("reports %o as %s", async (data, errorCode) => {
    const track = vi.spyOn(analytics, "trackEvent");
    await settle(onError(httpError(request("/tracer/project/42/"), 503, data)));
    // Check extraction before trackEvent applies its own allowlist.
    expect(track).toHaveBeenCalledWith(
      "api_error",
      expect.objectContaining({ error_code: errorCode }),
    );
    expect(events()).toEqual([expect.objectContaining({ error_code: errorCode })]);
  });

  it("reads the code from an API response even when the route is not in the catalogue", async () => {
    await settle(
      onError(
        httpError(request("/data-connector/connection/42/"), 503, {
          error_code: "SERVICE_UNAVAILABLE",
        }),
      ),
    );
    expect(events()).toEqual([
      expect.objectContaining({
        route: "unmatched",
        error_code: "SERVICE_UNAVAILABLE",
      }),
    ]);
  });

  it.each([
    ["https://external.example.test/service/tracer/project/42/"],
    ["https://api.example.test/outside/tracer/project/42/"],
    ["/tracer/project/42/", { baseURL: "https://external.example.test/service" }],
  ])("ignores a code from a response off the API (%s)", async (url, extra) => {
    await settle(
      onError(httpError(request(url, extra), 503, { error_code: "EXTERNAL_CODE" })),
    );
    expect(events()).toEqual([
      expect.objectContaining({ route: "unmatched", error_code: "none" }),
    ]);
  });

  it("ignores a code from a response redirected off the API", async () => {
    await settle(
      onError(
        httpError(
          request("/tracer/project/42/"),
          503,
          { error_code: "EXTERNAL_CODE" },
          { request: { responseURL: "https://external.example.test/elsewhere" } },
        ),
      ),
    );
    expect(events()).toEqual([
      expect.objectContaining({
        route: "/tracer/project/{id}/",
        error_code: "none",
      }),
    ]);
  });
});

describe("api_error and the analytics collector", () => {
  it("excludes the collector by origin and path, without decoding", async () => {
    mocks.collector.host = `${API}/ingest`;
    await settle(onError(httpError(request("/ingest/batch/"), 503)));
    await settle(onError(httpError(request(`${API}/ingest/e/?ip=1`), 503)));
    expect(events()).toEqual([]);

    // An ordinary endpoint whose encoded segment decodes to the collector's
    // address, a product ingestion endpoint and a look-alike path are sent.
    const encoded = encodeURIComponent("../../../ingest/batch");
    await settle(
      onError(httpError(request(`/agentcc/request-logs/sessions/${encoded}/`), 503)),
    );
    await settle(onError(httpError(request("/api/public/ingestion"), 503)));
    await settle(onError(httpError(request("/ingestion/batch/"), 503)));
    expect(events().map(({ route }) => route)).toEqual([
      "/agentcc/request-logs/sessions/{id}/",
      "/api/public/ingestion",
      "unmatched",
    ]);
  });

  it("excludes the default collector when none is configured", async () => {
    mocks.collector.host = undefined;
    await settle(onError(httpError(request("https://us.i.posthog.com/e/"), 503)));
    expect(events()).toEqual([]);
    await settle(
      onError(httpError(request("https://us.i.posthog.com.example.test/e/"), 503)),
    );
    expect(events()).toEqual([expect.objectContaining({ route: "unmatched" })]);
  });

  it("excludes a collector on another origin without excluding the API", async () => {
    await settle(
      onError(httpError(request("https://collector.example.test/batch/"), 503)),
    );
    expect(events()).toEqual([]);
    await settle(onError(httpError(request("/tracer/project/42/"), 503)));
    expect(events()).toEqual([
      expect.objectContaining({ route: "/tracer/project/{id}/" }),
    ]);
  });
});

describe("api_error reads", () => {
  // Records the string keys read from `target`.
  const recorded = (target, reads) =>
    new Proxy(target, {
      get(object, key, receiver) {
        if (typeof key === "string") reads.push(key);
        return Reflect.get(object, key, receiver);
      },
    });

  const sensitiveConfig = () => ({
    url: "/tracer/project/42/",
    method: "post",
    baseURL: API,
    data: { prompt: "synthetic body" },
    params: { q: "synthetic parameter" },
    headers: new AxiosHeaders({ "X-Custom": "synthetic header" }),
    transformRequest: [],
  });

  it("never reads the request body, parameters or headers in either interceptor", async () => {
    const reads = [];
    // Not awaited: awaiting the proxy would itself read "then". The contract
    // check is mocked to return the config synchronously.
    const config = onRequest(recorded(sensitiveConfig(), reads));
    // The existing request interceptors check cookie transport (method/url) and context credentials (headers).
    expect(new Set(reads)).toEqual(
      new Set(["_apiErrorStartedAt", "method", "url", "headers"]),
    );

    reads.length = 0;
    await settle(onError(httpError(config, 503, { error_code: "SERVICE_DOWN" })));
    expect(events()).toHaveLength(1);
    expect(reads).not.toContain("data");
    expect(reads).not.toContain("params");
    expect(reads).not.toContain("transformRequest");
    for (const key of reads) {
      expect([
        "headers",
        "url",
        "baseURL",
        "allowAbsoluteUrls",
        "method",
        "_apiErrorStartedAt",
      ]).toContain(key);
    }
  });

  it("reads only URL fields from the request and error_code from the response", () => {
    const configReads = [];
    const errorReads = [];
    const responseReads = [];
    const bodyReads = [];
    const requestReads = [];
    trackApiError(
      recorded(
        {
          code: "ERR_BAD_RESPONSE",
          config: recorded(sensitiveConfig(), configReads),
          request: recorded({ responseURL: `${API}/tracer/project/42/` }, requestReads),
          response: recorded(
            {
              status: 503,
              headers: { "x-private": "synthetic" },
              data: recorded(
                { error_code: "LOGIN_SERVICE_UNAVAILABLE", detail: "synthetic detail" },
                bodyReads,
              ),
            },
            responseReads,
          ),
        },
        errorReads,
      ),
    );

    expect(events()).toEqual([
      expect.objectContaining({
        error_code: "LOGIN_SERVICE_UNAVAILABLE",
        route: "/tracer/project/{id}/",
      }),
    ]);
    expect(new Set(configReads)).toEqual(
      new Set(["url", "baseURL", "method", "_apiErrorStartedAt"]),
    );
    expect(new Set(errorReads)).toEqual(
      new Set(["code", "response", "config", "request"]),
    );
    expect(new Set(responseReads)).toEqual(new Set(["status", "data"]));
    expect(new Set(bodyReads)).toEqual(new Set(["error_code"]));
    expect(new Set(requestReads)).toEqual(new Set(["responseURL"]));
  });

  it.each(["12345", UUID, HEX, "private-slug", "admin"])(
    "rejects an untemplated ID segment %s in a direct trackEvent call",
    async (segment) => {
      const { trackEvent } = await import("../Mixpanel/mixpanel");
      trackEvent("api_error", {
        route: `/tracer/project/${segment}/`,
        page: `/dashboard/users/${segment}`,
      });
      expect(events()).toEqual([
        expect.objectContaining({ route: "unmatched", page: "unmatched" }),
      ]);
    },
  );

  it("validates the values again in the trackEvent allowlist", async () => {
    const { trackEvent } = await import("../Mixpanel/mixpanel");
    trackEvent("api_error", {
      route: "https://example.test/tracer/project/42/?email=a@b.test",
      method: "TRACE",
      status_code: "503",
      transport_code: "ERR_BAD_RESPONSE",
      error_code: "free text",
      duration_ms: -5,
      page: "/dashboard/users/someone@example.test",
      sample_rate: 0.5,
      dropped_count: -1,
      extra_field: "must not pass",
    });
    expect(events()).toStrictEqual([
      {
        route: "unmatched",
        method: "other",
        transport_code: "other",
        error_code: "other",
        page: "unmatched",
      },
    ]);
  });
});
