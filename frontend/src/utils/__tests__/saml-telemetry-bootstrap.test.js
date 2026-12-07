import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { describe, expect, it } from "vitest";
import * as projection from "../saml-telemetry-urls";

const main = readFileSync("src/main.jsx", "utf8");
const start = main.indexOf("Sentry.init({");
const end = main.indexOf("\n});", start) + "\n});".length;
const marked = "https://app.invalid/dashboard?keep=1&saml_code=example";
const clean = "https://app.invalid/dashboard?keep=1";

// The app and API origins of these fixtures (main.jsx passes HOST_API before
// Sentry.init; the page origin counts on its own).
projection.setTelemetryOwnOrigins({
  api: "https://api.invalid",
  pages: ["https://app.invalid"],
});

// Execute the shipped initialization, replacing only the SDK boundary. This
// checks that each configured callback actually uses the shared projection.
function sentryOptions({
  environment = "local",
  hostApi = "https://api.invalid",
} = {}) {
  let options;
  // Replace only the build-time release value for this browserless execution.
  const source = main
    .slice(start, end)
    .replace("import.meta.env.VITE_APP_VERSION", "undefined");
  runInNewContext(source, {
    ...projection,
    Sentry: {
      init(value) {
        options = value;
      },
      browserTracingIntegration: (value) => ({ name: "Tracing", ...value }),
    },
    SENTRY_DSN: "",
    CURRENT_ENVIRONMENT: environment,
    HOST_API: hostApi,
    sentryTracesSampleRate: 0.1,
    SENTRY_IGNORE_ERRORS: [],
  });
  return options;
}

describe("Sentry callback URL configuration", () => {
  it("passes the API host as an app origin before Sentry starts", () => {
    const call = main.indexOf("setTelemetryOwnOrigins({ api: HOST_API });");
    expect(call).toBeGreaterThan(-1);
    expect(call).toBeLessThan(start);
  });

  // With the API on the page origin ("/api"), telemetry cannot tell API
  // requests from pages: the client stays disabled, which also keeps Replay
  // from starting (AfterFirstPaint checks enabled).
  it.each([
    ["production", "/api", false],
    ["production", "api", false],
    ["staging", "/backend/api", false],
    ["production", "https://api.invalid", true],
    ["staging", "https://api.invalid/backend", true],
    ["local", "https://api.invalid", false],
    // An absolute HOST_API on the page origin (a reverse proxy at /api), or
    // on an origin the app is served from: the API is on a page origin.
    ["production", `${window.location.origin}/api`, false],
    ["staging", "https://app.invalid/api", false],
  ])(
    "on %s with HOST_API %s, the client is enabled: %s",
    (environment, hostApi, enabled) => {
      expect(sentryOptions({ environment, hostApi }).enabled).toBe(enabled);
    },
  );

  it("projects navigation breadcrumbs before buffering", () => {
    const options = sentryOptions();
    expect(
      options.beforeBreadcrumb({ data: { from: marked, to: "/ordinary" } }),
    ).toEqual({ data: { from: clean, to: "/ordinary" } });
  });

  it("projects error URLs while retaining ordinary diagnostics", () => {
    const options = sentryOptions();
    expect(
      options.beforeSend({
        message: marked,
        request: { url: marked },
        extra: { counter: 2 },
      }),
    ).toEqual({
      message: clean,
      request: { url: clean },
      extra: { counter: 2 },
    });
  });

  it("beforeSend projects URLs in the extra data the logger attaches", () => {
    // Shape of logger.error(message, data) without an Error.
    expect(
      sentryOptions().beforeSend({
        message: "Request failed",
        extra: { data: { url: marked, list: [marked] }, attempt: 2 },
      }),
    ).toEqual({
      message: "Request failed",
      extra: { data: { url: clean, list: [clean] }, attempt: 2 },
    });
  });

  it.each([
    "sso_token",
    "access_token",
    "refresh_token",
    "onboarding_token",
  ])("beforeSend removes %s from the page URL, breadcrumbs, contexts and extra", (name) => {
    // Synthetic value.
    const value = "sgn-7d41c0e9b2";
    for (const [url, expected] of [
      [
        `https://app.invalid/auth/jwt/login?${name}=${value}&next=%2Fdashboard`,
        "https://app.invalid/auth/jwt/login?next=%2Fdashboard",
      ],
      [
        `https://app.invalid/auth/jwt/login#${name}=${value}`,
        "https://app.invalid/auth/jwt/login",
      ],
    ]) {
      const safe = sentryOptions().beforeSend({
        request: { url },
        breadcrumbs: [{ category: "navigation", data: { to: url } }],
        contexts: { page: { url } },
        extra: { data: url },
      });
      expect(JSON.stringify(safe)).not.toContain(value);
      expect(safe.request.url).toBe(expected);
    }
  });

  it.each([
    "/node_modules/.vite/deps/chunk.js",
    "/assets/recording-registry.js",
    "/assets/session-recording.js",
    "/assets/rrweb-compiled.js",
  ])("retains the existing error filter for %s", (filename) => {
    expect(
      sentryOptions().beforeSend({
        exception: { values: [{ stacktrace: { frames: [{ filename }] } }] },
      }),
    ).toBeNull();
  });

  it("projects transaction URLs", () => {
    expect(
      sentryOptions().beforeSendTransaction({
        type: "transaction",
        transaction: marked,
        spans: [{ description: marked }],
      }),
    ).toEqual({
      type: "transaction",
      transaction: clean,
      spans: [{ description: clean }],
    });
  });

  it("projects standalone span URLs", () => {
    expect(
      sentryOptions().beforeSendSpan({
        description: marked,
        attributes: { "url.full": marked, duration: 2 },
      }),
    ).toEqual({
      description: clean,
      attributes: { "url.full": clean, duration: 2 },
    });
  });

  it("leaves Replay registration to the post-paint effect", () => {
    expect(
      sentryOptions().integrations.find(
        (integration) => integration.name === "Replay",
      ),
    ).toBeUndefined();
  });

  it("reduces the request URL in preprocessEvent, before the SDK truncates it", () => {
    const integration = sentryOptions().integrations.find(
      (item) => item.name === "SamlUrlPrivacy",
    );
    // Synthetic credentials: a user name long enough for the 250-character
    // cut to fall inside it.
    const href = `https://${"u".repeat(300)}:pw-5b2e@app.invalid/dashboard?keep=1&saml_code=example`;
    const event = { request: { url: href, headers: { Referer: href } } };
    integration.preprocessEvent(event);
    expect(event.request).toEqual({
      url: clean,
      headers: { Referer: clean },
    });
  });

  it("projects Replay metadata through the configured event processor", () => {
    const integration = sentryOptions().integrations.find(
      (item) => item.name === "SamlUrlPrivacy",
    );
    expect(
      integration.processEvent({ type: "replay_event", urls: [marked] }),
    ).toEqual({ type: "replay_event", urls: [clean] });
  });

  describe("credentials in the URL path", () => {
    // Synthetic reset-link values.
    const reset =
      "https://app.invalid/auth/jwt/verify/TVRJek5EVTI/c8x-5f2a1b3c";
    const resetSafe = "https://app.invalid/auth/jwt/verify/:uid/:token";
    const call =
      "https://api.invalid/accounts/password-reset-confirm/TVRJek5EVTI/c8x-5f2a1b3c/";
    const callSafe =
      "https://api.invalid/accounts/password-reset-confirm/:uid/:token/";

    it("beforeBreadcrumb replaces them in navigation and request URLs", () => {
      const options = sentryOptions();
      expect(
        options.beforeBreadcrumb({ data: { from: "/x", to: reset } }),
      ).toEqual({ data: { from: "/x", to: resetSafe } });
      expect(
        options.beforeBreadcrumb({ data: { method: "POST", url: call } }),
      ).toEqual({ data: { method: "POST", url: callSafe } });
    });

    it("beforeSend replaces them in the request, tags and transaction", () => {
      expect(
        sentryOptions().beforeSend({
          transaction: reset,
          request: { url: reset, headers: { Referer: reset } },
          tags: { url: reset },
        }),
      ).toEqual({
        transaction: resetSafe,
        request: { url: resetSafe, headers: { Referer: resetSafe } },
        tags: { url: resetSafe },
      });
    });

    it("beforeSendTransaction replaces them in the name and spans", () => {
      expect(
        sentryOptions().beforeSendTransaction({
          type: "transaction",
          transaction: reset,
          spans: [{ description: `POST ${call}` }],
        }),
      ).toEqual({
        type: "transaction",
        transaction: resetSafe,
        spans: [{ description: `POST ${callSafe}` }],
      });
    });

    it("beforeSendSpan replaces them in standalone spans", () => {
      expect(
        sentryOptions().beforeSendSpan({
          description: reset,
          data: { "url.full": call },
        }),
      ).toEqual({ description: resetSafe, data: { "url.full": callSafe } });
    });

    it("beforeBreadcrumb replaces them in console arguments", () => {
      expect(
        sentryOptions().beforeBreadcrumb({
          category: "console",
          level: "log",
          message: "Opened [object Object]",
          data: {
            arguments: ["Opened", { link: { url: reset }, list: [call] }],
            logger: "console",
          },
        }),
      ).toEqual({
        category: "console",
        level: "log",
        message: "Opened [object Object]",
        data: {
          arguments: ["Opened", { link: { url: resetSafe }, list: [callSafe] }],
          logger: "console",
        },
      });
    });

    it("beforeSendSpan replaces them in the interaction span's transaction", () => {
      expect(
        sentryOptions().beforeSendSpan({
          op: "ui.interaction.click",
          origin: "auto.http.browser.inp",
          description: "body > button",
          data: {
            "sentry.origin": "auto.http.browser.inp",
            "sentry.exclusive_time": 80,
            transaction: "/auth/jwt/verify/TVRJek5EVTI/c8x-5f2a1b3c",
          },
        }),
      ).toEqual({
        op: "ui.interaction.click",
        origin: "auto.http.browser.inp",
        description: "body > button",
        data: {
          "sentry.origin": "auto.http.browser.inp",
          "sentry.exclusive_time": 80,
          transaction: "/auth/jwt/verify/:uid/:token",
        },
      });
    });

    it("beforeSend replaces them in exception frame paths", () => {
      expect(
        sentryOptions().beforeSend({
          exception: {
            values: [
              {
                type: "TypeError",
                value: "failed",
                stacktrace: {
                  frames: [{ filename: reset, abs_path: reset, lineno: 1 }],
                },
              },
            ],
          },
        }),
      ).toEqual({
        exception: {
          values: [
            {
              type: "TypeError",
              value: "failed",
              stacktrace: {
                frames: [
                  { filename: resetSafe, abs_path: resetSafe, lineno: 1 },
                ],
              },
            },
          ],
        },
      });
    });

    it("the event processor and transport hook replace them for Replay", () => {
      const integration = sentryOptions().integrations.find(
        (item) => item.name === "SamlUrlPrivacy",
      );
      expect(
        integration.processEvent({ type: "replay_event", urls: [reset] }),
      ).toEqual({ type: "replay_event", urls: [resetSafe] });
      let hook;
      integration.setup({
        on(name, callback) {
          hook = callback;
        },
      });
      const envelope = [{ trace: { transaction: reset } }, []];
      hook(envelope);
      expect(envelope[0]).toEqual({ trace: { transaction: resetSafe } });
    });
  });

  it("projects sampling headers through the configured transport hook", () => {
    const integration = sentryOptions().integrations.find(
      (item) => item.name === "SamlUrlPrivacy",
    );
    let hook;
    integration.setup({
      on(name, callback) {
        expect(name).toBe("beforeEnvelope");
        hook = callback;
      },
    });
    const envelope = [{ trace: { transaction: marked, sampled: "true" } }, []];
    hook(envelope);
    expect(envelope[0]).toEqual({
      trace: { transaction: clean, sampled: "true" },
    });
  });
});
