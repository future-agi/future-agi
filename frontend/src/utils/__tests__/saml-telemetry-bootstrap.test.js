import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { afterEach, describe, expect, it, vi } from "vitest";
import * as projection from "../saml-telemetry-urls";
import * as insights from "../insights-telemetry";
import * as embedGuard from "src/sections/omega/embed/telemetry/guard";
import * as embedGuards from "src/sections/omega/embed/telemetry/sdk-guards";
import { guardSentryTransport } from "src/sections/omega/embed/telemetry/sentry-replay-transport";
import * as linkEvents from "../replay-link-events";
import * as sentryPrivacy from "../sentry-privacy";

const main = readFileSync("src/main.jsx", "utf8");
const start = main.indexOf("Sentry.init({");
const end = main.indexOf("\n});", start) + "\n});".length;
const marked = "https://app.invalid/dashboard?keep=1&saml_code=example";
const clean = "https://app.invalid/dashboard?keep=1";

// Execute the shipped initialization, replacing only the SDK boundary. This
// checks that each configured callback actually uses the shared projection.
// `hooks` replaces imported scrubbers, for example with spies.
function sentryOptions(hooks = {}) {
  let options;
  // Replace only the build-time release value for this browserless execution.
  const source = main
    .slice(start, end)
    .replace("import.meta.env.VITE_APP_VERSION", "undefined");
  runInNewContext(source, {
    ...projection,
    ...insights,
    ...embedGuard,
    ...embedGuards,
    guardSentryTransport,
    ...linkEvents,
    ...sentryPrivacy,
    ...hooks,
    Sentry: {
      init(value) {
        options = value;
      },
      browserTracingIntegration: (value) => ({ name: "Tracing", ...value }),
      makeFetchTransport: (value) => value,
      reactRouterV6BrowserTracingIntegration: (value) => ({
        name: "Tracing",
        ...value,
      }),
      spotlightBrowserIntegration: () => ({ name: "Spotlight" }),
    },
    React: { useEffect() {} },
    useLocation() {},
    useNavigationType() {},
    createRoutesFromChildren() {},
    matchRoutes() {},
    SENTRY_SPOTLIGHT_ENABLED: false,
    SENTRY_DSN: "",
    CURRENT_ENVIRONMENT: "local",
    HOST_API: "https://api.invalid",
    sentryTracesSampleRate: 0.1,
    SENTRY_IGNORE_ERRORS: [],
  });
  return options;
}

describe("Sentry callback URL configuration", () => {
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

  it("leaves link codes, user names and search text out of the callbacks", () => {
    const options = sentryOptions();
    expect(
      options.beforeSend({
        message: "Cannot navigate to /shared/example",
        request: {
          url: "https://name:pw@app.invalid/skills?search=Jane",
          headers: {
            Referer: "https://app.invalid/auth/jwt/verify/id/example",
          },
        },
      }),
    ).toEqual({
      // A token path in error text replaces the whole text.
      message: "[Filtered protocol URL]",
      request: {
        url: "https://app.invalid/skills?search=",
        headers: {
          Referer: "https://app.invalid/auth/jwt/verify/[redacted]/auth-secret-redacted",
        },
      },
    });
    expect(
      options.beforeBreadcrumb({
        category: "xhr",
        data: { url: "https://files.invalid/a.png?X-Amz-Signature=example" },
      }),
    ).toEqual({
      category: "xhr",
      data: { url: "https://files.invalid/a.png" },
    });
    expect(
      options.beforeSendSpan({
        description: "GET https://api.invalid/tracer/shared/example/",
        data: { "http.query": "?search=Jane" },
      }),
    ).toEqual({
      description: "GET https://api.invalid/tracer/shared/auth-secret-redacted/",
      data: { "http.query": "?search=" },
    });
  });

  it("leaves span page codes and twice-encoded names out of the callbacks", () => {
    const options = sentryOptions();
    expect(
      options.beforeSendSpan({
        op: "ui.interaction.click",
        data: { transaction: "/shared/example" },
      }),
    ).toEqual({
      op: "ui.interaction.click",
      data: { transaction: "/shared/auth-secret-redacted" },
    });
    expect(
      options.beforeSendSpan({
        op: "ui.webvital.lcp",
        attributes: { transaction: "/auth/jwt/verify/id/example" },
      }),
    ).toEqual({
      op: "ui.webvital.lcp",
      attributes: {
        transaction: "/auth/jwt/verify/[redacted]/auth-secret-redacted",
      },
    });
    expect(
      options.beforeSendSpan({
        op: "http.client",
        data: {
          url: "https://api.invalid/v1/?next=%252Fdownload%253FX-Amz-Signature%253Dexample",
        },
      }),
    ).toEqual({
      op: "http.client",
      data: { url: "https://api.invalid/v1/?next=%252Fdownload" },
    });
    expect(
      options.beforeSend({
        request: {
          url: "https://app.invalid/auth/jwt/login?returnTo=%252Fdashboard%253Fsso_token%253Dexample",
        },
      }),
    ).toEqual({
      request: {
        url: "https://app.invalid/auth/jwt/login?returnTo=%252Fdashboard",
      },
    });
    const transaction = options.beforeSendTransaction({
      type: "transaction",
      transaction: "/dashboard",
      spans: [
        {
          op: "ui.interaction.click",
          data: { transaction: "/shared/example" },
        },
      ],
    });
    expect(transaction.spans[0].data.transaction).toBe(
      "/shared/auth-secret-redacted",
    );
  });

  it.each([
    ["/shared/example", "/shared/auth-secret-redacted"],
    [
      "/auth/jwt/invitation/accept/id/example",
      "/auth/jwt/invitation/accept/[redacted]/auth-secret-redacted",
    ],
  ])(
    "leaves the page code out of a slow import's extra.path %s",
    (path, clean) => {
      // The shape lazyWithRetry.js reports for a slow chunk.
      const event = {
        message: "Lazy import still pending after 10000ms",
        level: "warning",
        tags: { source: "lazyWithRetry" },
        extra: { path },
      };
      expect(sentryOptions().beforeSend(event)).toEqual({
        ...event,
        extra: { path: clean },
      });
    },
  );

  it("leaves Replay registration to the post-paint effect", () => {
    expect(
      sentryOptions().integrations.find(
        (integration) => integration.name === "Replay",
      ),
    ).toBeUndefined();
  });

  it("projects Replay metadata through the configured event processor", () => {
    const integration = sentryOptions().integrations.find(
      (item) => item.name === "SamlUrlPrivacy",
    );
    expect(
      integration.processEvent({ type: "replay_event", urls: [marked] }),
    ).toEqual({ type: "replay_event", urls: [clean] });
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

describe("Insights projection in the configured callbacks", () => {
  const visit = (path) => window.history.replaceState(null, "", path);
  afterEach(() => visit("/"));

  // A distinctive topic name, unchanged by URL encoding.
  const topic = "zzTopicRefundLoopQq";
  const listUrl =
    "https://api.invalid/tracer/eval-task/list_eval_tasks/?name=" +
    encodeURIComponent(`Did this session involve "${topic}"?`);

  it("runs the SAML projection first, then the Insights one", () => {
    const saml = vi.fn(projection.scrubSamlBreadcrumb);
    const guard = vi.fn(insights.scrubInsightsBreadcrumb);
    const options = sentryOptions({
      scrubSamlBreadcrumb: saml,
      scrubInsightsBreadcrumb: guard,
    });
    const hint = { event: { type: "click" } };
    const result = options.beforeBreadcrumb(
      { category: "navigation", data: { from: marked, to: "/ordinary" } },
      hint,
    );
    expect(saml.mock.invocationCallOrder[0]).toBeLessThan(
      guard.mock.invocationCallOrder[0],
    );
    expect(guard).toHaveBeenCalledWith(saml.mock.results[0].value, hint);
    expect(result).toEqual({
      category: "navigation",
      data: { from: clean, to: "/ordinary" },
    });
  });

  it.each([
    ["beforeSendSpan", "scrubSamlSpan", "scrubInsightsSpan"],
    ["beforeSendTransaction", "scrubSamlTelemetryEvent", "scrubInsightsEvent"],
    ["beforeSend", "scrubSamlTelemetryEvent", "scrubInsightsEvent"],
  ])("chains %s through %s, then %s", (hook, first, second) => {
    const saml = vi.fn(projection[first]);
    const guard = vi.fn(insights[second]);
    const options = sentryOptions({ [first]: saml, [second]: guard });
    options[hook]({ description: marked, request: { url: marked } });
    expect(saml).toHaveBeenCalledOnce();
    expect(guard).toHaveBeenCalledWith(saml.mock.results[0].value);
  });

  it("registers the Insights event processor beside the SAML one", () => {
    const names = sentryOptions().integrations.map((item) => item.name);
    expect(names).toEqual(
      expect.arrayContaining(["SamlUrlPrivacy", "InsightsUrlPrivacy"]),
    );
    expect(names.indexOf("InsightsUrlPrivacy")).toBeGreaterThan(
      names.indexOf("SamlUrlPrivacy"),
    );
  });

  it("keeps a topic name out of the xhr breadcrumb and the http.client span on a topic page", () => {
    visit("/dashboard/insights/p1/topics/failures/t1");
    const options = sentryOptions();
    const breadcrumb = options.beforeBreadcrumb({
      category: "xhr",
      type: "http",
      data: { method: "GET", url: listUrl, status_code: 200 },
    });
    const span = options.beforeSendSpan({
      op: "http.client",
      description: `GET ${listUrl}`,
      data: {
        url: listUrl,
        "http.method": "GET",
        "http.query": listUrl.slice(listUrl.indexOf("?")),
      },
    });
    expect(JSON.stringify([breadcrumb, span])).not.toContain(topic);
    expect(breadcrumb.data.url).toBe(
      "https://api.invalid/tracer/eval-task/list_eval_tasks/",
    );
    expect(span.data["http.query"]).toBe("");
  });

  it("leaves the same request untouched off Insights pages", () => {
    visit("/dashboard/tasks");
    const breadcrumb = {
      category: "xhr",
      type: "http",
      data: { method: "GET", url: listUrl, status_code: 200 },
    };
    expect(sentryOptions().beforeBreadcrumb(breadcrumb)).toEqual(breadcrumb);
  });
});
