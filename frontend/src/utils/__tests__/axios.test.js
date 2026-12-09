import { afterEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ resetPostHogUser: vi.fn() }));

vi.mock("../PostHog/posthog", async (importOriginal) => ({
  ...(await importOriginal()),
  resetPostHogUser: mocks.resetPostHogUser,
}));

import axiosInstance, { endpoints } from "../axios";

vi.mock("../recaptchaService", () => ({ getRecaptchaToken: vi.fn() }));

describe("axios response shape", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
  });

  it.each([new Error("network unavailable"), { response: { status: 503 } }])(
    "preserves the session when a token refresh cannot complete",
    async (failure) => {
      localStorage.setItem("rememberMe", "true");
      localStorage.setItem("refreshToken", "synthetic-refresh");
      vi.spyOn(axiosInstance, "post").mockRejectedValue(failure);
      const config = { url: "/accounts/user-info/", method: "get" };
      const rejected = axiosInstance.interceptors.response.handlers[0].rejected;
      try {
        await expect(
          rejected({ config, response: { status: 401, config } }),
        ).rejects.toBe(failure);
        expect(localStorage.getItem("refreshToken")).toBe("synthetic-refresh");
      } finally {
        localStorage.clear();
      }
    },
  );

  it("resets the analytics identity when a session without a refresh token is signed out", async () => {
    mocks.resetPostHogUser.mockClear();
    vi.spyOn(axiosInstance, "post").mockRejectedValue(new Error("no refresh"));
    const config = { url: "/accounts/user-info/", method: "get" };
    const rejected = axiosInstance.interceptors.response.handlers[0].rejected;
    try {
      await rejected({ config, response: { status: 401, config } }).catch(
        () => {},
      );
      expect(mocks.resetPostHogUser).toHaveBeenCalled();
    } finally {
      localStorage.clear();
    }
  });

  it("keeps the analytics identity when a token refresh cannot complete", async () => {
    mocks.resetPostHogUser.mockClear();
    localStorage.setItem("rememberMe", "true");
    localStorage.setItem("refreshToken", "synthetic-refresh");
    vi.spyOn(axiosInstance, "post").mockRejectedValue(
      new Error("network unavailable"),
    );
    const config = { url: "/accounts/user-info/", method: "get" };
    const rejected = axiosInstance.interceptors.response.handlers[0].rejected;
    try {
      await rejected({ config, response: { status: 401, config } }).catch(
        () => {},
      );
      expect(mocks.resetPostHogUser).not.toHaveBeenCalled();
    } finally {
      localStorage.clear();
    }
  });

  it("propagates a refused refresh instead of trying to refresh itself", async () => {
    localStorage.setItem("rememberMe", "true");
    localStorage.setItem("refreshToken", "synthetic-refresh");
    const post = vi.spyOn(axiosInstance, "post").mockRejectedValue(new Error());
    const config = { url: endpoints.auth.refreshToken, method: "post" };
    const rejected = axiosInstance.interceptors.response.handlers[0].rejected;
    try {
      await expect(
        rejected({ config, response: { status: 401, config } }),
      ).rejects.toMatchObject({ statusCode: 401 });
      expect(post).not.toHaveBeenCalled();
    } finally {
      localStorage.clear();
    }
  });

  it("keeps request bodies immutable and lets contract validation catch drift", () => {
    const fulfilled = axiosInstance.interceptors.request.handlers.find(
      (handler) => handler.fulfilled,
    )?.fulfilled;

    const body = {
      query_config: {
        time_range: { preset: "7D" },
        metrics: [{ name: "Latency", type: "system_metric" }],
      },
      queryConfig: {
        timeRange: { preset: "7D" },
        metrics: [{ name: "Latency", type: "system_metric" }],
      },
    };
    const config = {
      url: "/tracer/dashboard/7f9d0f16-9d42-48b6-9bb8-44cdb1a9c0ab/widgets/preview/",
      method: "post",
      data: body,
    };

    expect(() => fulfilled(config)).toThrowError(
      "request body contract validation failed",
    );
    expect(config.data).toEqual({
      query_config: {
        time_range: { preset: "7D" },
        metrics: [{ name: "Latency", type: "system_metric" }],
      },
      queryConfig: {
        timeRange: { preset: "7D" },
        metrics: [{ name: "Latency", type: "system_metric" }],
      },
    });
  });

  it("preserves canonical response keys without adding camelCase aliases", () => {
    const fulfilled = axiosInstance.interceptors.response.handlers.find(
      (handler) => handler.fulfilled,
    )?.fulfilled;

    const response = {
      data: {
        created_at: "2026-05-13T00:00:00Z",
        span_attributes: {
          "gen_ai.usage.total_tokens": 42,
        },
      },
    };

    const result = fulfilled(response);

    expect(result.data.created_at).toBe("2026-05-13T00:00:00Z");
    expect(result.data.createdAt).toBeUndefined();
    expect(result.data.span_attributes).toEqual({
      "gen_ai.usage.total_tokens": 42,
    });
    expect(result.data.spanAttributes).toBeUndefined();
    expect(Object.keys(result.data.span_attributes)).toEqual([
      "gen_ai.usage.total_tokens",
    ]);
  });

  it("warns by default when documented error responses drift from the generated contract", async () => {
    const rejected = axiosInstance.interceptors.response.handlers.find(
      (handler) => handler.rejected,
    )?.rejected;
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});

    const error = {
      config: { url: "/accounts/2fa/recovery-codes/", method: "get" },
      response: {
        status: 400,
        config: { url: "/accounts/2fa/recovery-codes/", method: "get" },
        data: "not-an-error-envelope",
      },
    };

    await expect(rejected(error)).rejects.toMatchObject({ statusCode: 400 });
    expect(warn).toHaveBeenCalledWith(
      expect.stringContaining("response contract validation failed"),
      expect.objectContaining({ kind: "response" }),
    );
  });

  it("can fail fast on response drift when strict response contracts are enabled", async () => {
    vi.stubEnv("VITE_API_CONTRACT_STRICT_RESPONSES", "true");

    const rejected = axiosInstance.interceptors.response.handlers.find(
      (handler) => handler.rejected,
    )?.rejected;
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});

    const error = {
      config: { url: "/accounts/2fa/recovery-codes/", method: "get" },
      response: {
        status: 400,
        config: { url: "/accounts/2fa/recovery-codes/", method: "get" },
        data: "not-an-error-envelope",
      },
    };

    await expect(rejected(error)).rejects.toMatchObject({
      name: "ApiContractValidationError",
      details: { kind: "response" },
    });
    expect(warn).not.toHaveBeenCalled();
  });

  it("preserves the public API error envelope for callers", async () => {
    const rejected = axiosInstance.interceptors.response.handlers.find(
      (handler) => handler.rejected,
    )?.rejected;

    const errorEnvelope = {
      status: false,
      type: "validation_error",
      code: "required",
      detail: "name: This field is required.",
      message: "name: This field is required.",
      result: "name: This field is required.",
      attr: "name",
      details: { name: ["This field is required."] },
    };

    const error = {
      code: "ECONNABORTED",
      config: { url: "/accounts/2fa/recovery-codes/", method: "get" },
      response: {
        status: 400,
        config: { url: "/accounts/2fa/recovery-codes/", method: "get" },
        data: errorEnvelope,
      },
    };

    await expect(rejected(error)).rejects.toMatchObject({
      ...errorEnvelope,
      statusCode: 400,
      transportCode: "ECONNABORTED",
    });
  });

  describe("an account with no active organization", () => {
    const original = window.location;
    // A browser location: the interceptor reads the path as well as the URL.
    const at = (href) => {
      const { origin, pathname, search } = new URL(href);
      return Object.defineProperty(window, "location", {
        configurable: true,
        writable: true,
        value: { href, origin, pathname, search },
      });
    };
    const refusal = (code) => ({
      config: { url: "/model-hub/develops/get-datasets/", method: "get" },
      response: {
        status: 403,
        config: { url: "/model-hub/develops/get-datasets/", method: "get" },
        data: {
          status: false,
          type: "client_error",
          code,
          detail: "This account has no active organization membership.",
          message: "This account has no active organization membership.",
          result: "This account has no active organization membership.",
        },
      },
    });
    const rejected = () =>
      axiosInstance.interceptors.response.handlers.find(
        (handler) => handler.rejected,
      )?.rejected;

    afterEach(() => {
      Object.defineProperty(window, "location", {
        configurable: true,
        writable: true,
        value: original,
      });
    });

    it("opens the org-removed screen on the no_active_organization refusal", async () => {
      vi.spyOn(console, "warn").mockImplementation(() => {});
      at("http://localhost/dashboard/develop");

      await expect(
        rejected()(refusal("no_active_organization")),
      ).rejects.toMatchObject({
        code: "no_active_organization",
        statusCode: 403,
      });
      expect(window.location.href).toBe("/auth/jwt/org-removed");
    });

    it("stays put when the org-removed screen itself gets the refusal", async () => {
      vi.spyOn(console, "warn").mockImplementation(() => {});
      at("http://localhost/auth/jwt/org-removed");

      await expect(
        rejected()(refusal("no_active_organization")),
      ).rejects.toMatchObject({ statusCode: 403 });
      expect(window.location.href).toBe(
        "http://localhost/auth/jwt/org-removed",
      );
    });

    it("leaves any other 403 answer to the caller", async () => {
      vi.spyOn(console, "warn").mockImplementation(() => {});
      at("http://localhost/dashboard/develop");

      await expect(
        rejected()(refusal("permission_denied")),
      ).rejects.toMatchObject({ code: "permission_denied", statusCode: 403 });
      expect(window.location.href).toBe("http://localhost/dashboard/develop");
    });
  });

  it.each([
    ["any other error", 400, "required"],
    ["a workspace refusal no recovery claimed", 403, "workspace_unavailable"],
  ])(
    "never lets a response body mark %s as handled",
    async (_, status, code) => {
      vi.spyOn(console, "warn").mockImplementation(() => {});
      const rejected = axiosInstance.interceptors.response.handlers.find(
        (handler) => handler.rejected,
      )?.rejected;
      const config = { url: "/model-hub/datasets/create/", method: "post" };
      let caught;
      await rejected({
        config,
        response: {
          status,
          config,
          data: {
            code,
            message: "Shown only when no recovery explains it.",
            handledBy: "workspace-recovery",
          },
        },
      }).catch((error) => {
        caught = error;
      });
      expect(caught).toMatchObject({ code, statusCode: status });
      expect(caught.handledBy).toBeUndefined();
    },
  );

  it.each([
    ["14", 14],
    ["0", 0],
    [14, 14],
    [" 12 ", 12],
    [undefined, undefined],
    ["", undefined],
    ["-1", undefined],
    ["1.5", undefined],
    ["1e3", undefined],
    ["Infinity", undefined],
    ["9007199254740992", undefined],
    ["<script>14</script>", undefined],
    ["Wed, 21 Oct 2026 07:28:00 GMT", undefined],
    [["14", "15"], undefined],
  ])(
    "preserves only validated Retry-After seconds from 429 headers (%s)",
    async (header, seconds) => {
      const rejected = axiosInstance.interceptors.response.handlers.find(
        (handler) => handler.rejected,
      ).rejected;
      const error = {
        config: { url: "/tracer/eval-task/sampling_preview/", method: "post" },
        response: {
          status: 429,
          headers: { "retry-after": header },
          data: { detail: "Throttled", retryAfterSeconds: "untrusted body" },
        },
      };
      await expect(rejected(error)).rejects.toMatchObject({
        statusCode: 429,
        retryAfterSeconds: seconds,
      });
    },
  );

  it("leaves non-throttle error envelopes unchanged even with Retry-After", async () => {
    const rejected = axiosInstance.interceptors.response.handlers.find(
      (handler) => handler.rejected,
    ).rejected;
    await expect(
      rejected({
        config: { url: "/tracer/eval-task/sampling_preview/", method: "post" },
        response: {
          status: 503,
          headers: { "retry-after": "14" },
          data: { detail: "Unavailable" },
        },
      }),
    ).rejects.toEqual({
      statusCode: 503,
      transportCode: undefined,
      responseHeaders: { "x-request-id": undefined },
      detail: "Unavailable",
    });
  });

  it("preserves errors raised before a request receives a response", async () => {
    const rejected = axiosInstance.interceptors.response.handlers.find(
      (handler) => handler.rejected,
    )?.rejected;

    await expect(
      rejected({
        name: "ApiContractValidationError",
        message: "source: Required",
        config: {
          url: "/simulate/api/harness-jobs/preflight/",
          method: "post",
        },
      }),
    ).rejects.toMatchObject({ message: "source: Required" });
  });

  it("keeps a signed-out viewer on a shared link when it needs sign-in", async () => {
    const rejected = axiosInstance.interceptors.response.handlers.find(
      (handler) => handler.rejected,
    )?.rejected;
    window.history.pushState({}, "", "/shared/share-token");
    localStorage.removeItem("refreshToken");
    localStorage.removeItem("rememberMe");
    const config = { url: "/tracer/shared/share-token/", method: "get" };
    const error = {
      config,
      response: {
        status: 401,
        config,
        data: { status: false, message: "Authentication required" },
      },
    };

    await expect(rejected(error)).rejects.toMatchObject({ statusCode: 401 });
    expect(window.location.pathname).toBe("/shared/share-token");
    window.history.pushState({}, "", "/");
  });

  it("drops a dead session and retries a public shared link without it", async () => {
    const rejected = axiosInstance.interceptors.response.handlers.find(
      (handler) => handler.rejected,
    )?.rejected;
    window.history.pushState({}, "", "/shared/share-token");
    localStorage.setItem("accessToken", "stale");
    localStorage.removeItem("refreshToken");
    localStorage.removeItem("rememberMe");
    const sent = [];
    const config = {
      url: "/tracer/shared/share-token/",
      method: "get",
      headers: { Authorization: "Bearer stale" },
      adapter: async (retried) => {
        sent.push(retried.headers?.Authorization ?? null);
        return {
          data: { resource_type: "error_feed_issue" },
          status: 200,
          statusText: "OK",
          headers: {},
          config: retried,
        };
      },
    };
    const error = {
      config,
      response: { status: 401, config, data: { status: false } },
    };

    try {
      const response = await rejected(error);
      expect(response.data).toEqual({ resource_type: "error_feed_issue" });
      expect(sent).toEqual([null]);
      expect(localStorage.getItem("accessToken")).toBeNull();
    } finally {
      window.history.pushState({}, "", "/");
    }
  });
});
