import { describe, expect, it, vi } from "vitest";
import { ONE_TIME_PARAM_PREFIXES, ONE_TIME_PARAMS } from "../analytics-url";
import {
  filterReplayRecordingEvent,
  noteSentryReplayPath,
  scrubProtocolUrl,
  scrubSamlBreadcrumb,
  scrubSamlRecordingEvent,
  scrubSamlTelemetryEvent,
  scrubSamlSpan,
  scrubSamlEnvelopeHeaders,
  samlUrlPrivacyIntegration,
} from "../saml-telemetry-urls";

const initial = "a".repeat(43);
const late = "b".repeat(43);
const initialUrl = `https://app.owned.invalid/auth/jwt/login#saml_code=${initial}`;
const lateUrl = `/dashboard/develop?keep=1&saml_code=${late}`;
// Text typed into the Skills library's file-text search.
const typedPhrase = "quarterly-handoff-notes";

describe("known Sentry protocol URL fields", () => {
  it.each([
    [initialUrl, "https://app.owned.invalid/auth/jwt/login"],
    [lateUrl, "/dashboard/develop?keep=1"],
    [`GET ${initialUrl}`, "GET https://app.owned.invalid/auth/jwt/login"],
    [
      `https://api.owned.invalid/%73aml2_auth/complete/?c=${late}`,
      "https://api.owned.invalid/%73aml2_auth/complete/",
    ],
    [`/saml2_auth%2Fcomplete/?c=${late}`, "/saml2_auth%2Fcomplete/"],
    [
      `/backend/%73aml2_auth%2fcomplete/?C=${late}&keep=1`,
      "/backend/%73aml2_auth%2fcomplete/?keep=1",
    ],
    [
      `https://idp.owned.invalid/app/okta/sso/saml/redirect?SAMLRequest=${initial}&RelayState=${late}&keep=1`,
      "https://idp.owned.invalid/app/okta/sso/saml/redirect?keep=1",
    ],
    [`/saml2_auth/%ZZ/complete/?c=${late}`, "[Filtered protocol URL]"],
    [`/%73aml2_auth/%ZZ/complete/?c=${late}`, "[Filtered protocol URL]"],
    [
      `https://api.owned.invalid/saml2_auth/complete/?c=${late}&keep=1`,
      "https://api.owned.invalid/saml2_auth/complete/?keep=1",
    ],
    [
      `https://api.owned.invalid/backend/saml2_auth/complete/?c=${late}`,
      "https://api.owned.invalid/backend/saml2_auth/complete/",
    ],
    [
      `https://app.owned.invalid/?%73aml_code=${late}#ordinary`,
      "https://app.owned.invalid/#ordinary",
    ],
    [
      `/auth/jwt/login?access_token=${late}&refresh_token=${initial}`,
      "/auth/jwt/login",
    ],
    [`https://[broken/?saml_code=${late}`, "[Filtered protocol URL]"],
    [`Failed to execute history for ${initialUrl}`, "[Filtered protocol URL]"],
    [
      `https://app.owned.invalid/dashboard?keep=1&%73AML_CODE=${late}&%52elayState=${initial}`,
      "https://app.owned.invalid/dashboard?keep=1",
    ],
    // An encoded capability key nested in another parameter's value is not a
    // removable key; the URL field fails closed instead of keeping it.
    [
      `/dashboard?next=%2Fauth%2Fjwt%2Flogin%3F%73aml_code%3D${late}`,
      "[Filtered protocol URL]",
    ],
    // The same holds when a sibling capability key was projected out.
    [
      `/x?saml_code=${initial}&next=%2Fy%3Fsaml_code%3D${late}`,
      "[Filtered protocol URL]",
    ],
    [
      `/x?saml_code=${initial}&next=/y?saml_code=${late}`,
      "[Filtered protocol URL]",
    ],
    [
      `/x?saml_code=${initial}#/route?access_token=${late}`,
      "[Filtered protocol URL]",
    ],
    [
      `/x?saml_code=${initial}&next=%2Fy%3Fcode%3Dordinary`,
      "/x?next=%2Fy%3Fcode%3Dordinary",
    ],
    [
      `https://app.owned.invalid/auth/jwt/login?returnTo=%2Fdashboard%2Fdevelop&aws_link_code=${late}`,
      "https://app.owned.invalid/auth/jwt/login?returnTo=%2Fdashboard%2Fdevelop",
    ],
    [`/auth/jwt/login#aws_link_code=${late}`, "/auth/jwt/login"],
    [`/auth/jwt/register?onboarding_token=${late}`, "/auth/jwt/register"],
    [`/auth/jwt/register?onboarding_gcp_token=${late}`, "/auth/jwt/register"],
    [
      `/dashboard/develop?challenge_token=${late}&keep=1`,
      "/dashboard/develop?keep=1",
    ],
    [
      `https://app.owned.invalid/dashboard/develop#requires_two_factor=true&challenge_token=${late}`,
      "https://app.owned.invalid/dashboard/develop#requires_two_factor=true",
    ],
  ])("redacts structured protocol URL %s", (input, expected) => {
    expect(scrubProtocolUrl(input)).toBe(expected);
    expect(scrubProtocolUrl(expected)).toBe(expected);
  });

  it.each([
    "https://docs.owned.invalid/?code=javascript#ordinary",
    "/dashboard/?keep=https://docs.owned.invalid/guide#section",
    "Ordinary error with no protocol URL",
    "/saml2_authentication/complete/?c=ordinary",
    "/SAML2_AUTH/complete/?c=case-sensitive-unrelated",
    "a".repeat(40000),
    null,
    undefined,
    42,
  ])("preserves nonprotocol diagnostic %s", (value) => {
    expect(scrubProtocolUrl(value)).toBe(value);
  });

  it.each([
    `Failed to navigate to https://other.invalid/%73aml2_auth%2Fcomplete/?c=${late}`,
    `Cannot navigate to /backend/%73aml2_auth%2fcomplete/?%63=${late}&keep=1`,
    `Cannot navigate to https://other.invalid/%73aml2_auth?state=${late}`,
    `Cannot navigate to /%73aml2_auth%2Fcomplete/#code=${late}`,
    `Cannot navigate to /%73aml2_auth/%ZZ/complete/?c=${late}`,
  ])("projects encoded callback URLs in error text: %s", (message) => {
    expect(scrubProtocolUrl(message)).toBe("[Filtered protocol URL]");
    const event = {
      message,
      logentry: { message, formatted: message },
      exception: { values: [{ type: "SecurityError", value: message }] },
    };
    const original = JSON.stringify(event);
    const safe = scrubSamlTelemetryEvent(event);
    expect(safe).toEqual({
      message: "[Filtered protocol URL]",
      logentry: {
        message: "[Filtered protocol URL]",
        formatted: "[Filtered protocol URL]",
      },
      exception: {
        values: [{ type: "SecurityError", value: "[Filtered protocol URL]" }],
      },
    });
    expect(JSON.stringify(event)).toBe(original);
    expect(scrubSamlTelemetryEvent(safe)).toEqual(safe);
  });

  it.each([
    "Failed to navigate to https://docs.invalid/%67uide/?code=javascript",
    "Failed to navigate to https://docs.invalid/?next=%2Fsaml2_auth%2F&c=ordinary",
    "Cannot navigate to /%73aml2_authentication/complete/?c=ordinary",
    "Cannot navigate to /%53AML2_AUTH/complete/?c=ordinary",
    "Cannot navigate to /%73aml2_auth%2Fcomplete/?keep=ordinary",
  ])("preserves ordinary error diagnostics: %s", (message) => {
    expect(scrubProtocolUrl(message)).toBe(message);
    expect(scrubSamlTelemetryEvent({ message })).toEqual({ message });
  });

  it.each([
    `Failed to navigate to https://other.invalid/auth/jwt/login?%73aml_code=${late}`,
    `Cannot navigate to /dashboard/develop?keep=1&%73AML_CODE=${late}`,
    `Cannot navigate to https://other.invalid/dashboard#%6Fauth_code=${late}`,
    `Cannot navigate to https://other.invalid/#/route?%61ccess_token=${late}`,
    `Navigation rejected ?%73aml_code=${late}`,
    `Navigation rejected ?keep=1&%52elayState=${late}`,
  ])("projects encoded callback parameters in error text: %s", (message) => {
    expect(scrubProtocolUrl(message)).toBe("[Filtered protocol URL]");
    const event = {
      message,
      logentry: { message, formatted: message },
      exception: { values: [{ type: "SecurityError", value: message }] },
    };
    const original = JSON.stringify(event);
    const safe = scrubSamlTelemetryEvent(event);
    expect(safe).toEqual({
      message: "[Filtered protocol URL]",
      logentry: {
        message: "[Filtered protocol URL]",
        formatted: "[Filtered protocol URL]",
      },
      exception: {
        values: [{ type: "SecurityError", value: "[Filtered protocol URL]" }],
      },
    });
    expect(JSON.stringify(safe)).not.toContain(late);
    expect(JSON.stringify(event)).toBe(original);
    expect(scrubSamlTelemetryEvent(safe)).toEqual(safe);
  });

  it.each([
    "Failed to navigate to https://docs.invalid/guide/?%63ode=javascript",
    "Failed to navigate to https://docs.invalid/guide/?keep=1&%73tate=ordinary",
    "Navigation rejected ?%63ode=ordinary&%73tate=ordinary",
    "Failed to navigate to https://docs.invalid/guide/?%73aml_codex=ordinary",
    "Failed to navigate to https://docs.invalid/guide/?keep=%73aml_code",
    "Ordinary 100% complete diagnostic with %ZZ and %",
  ])("preserves ordinary encoded error diagnostics: %s", (message) => {
    expect(scrubProtocolUrl(message)).toBe(message);
    expect(scrubSamlTelemetryEvent({ message })).toEqual({ message });
  });

  it.each([
    [
      `https://other.invalid/auth/jwt/login?saml_code=${late}`,
      "https://other.invalid/auth/jwt/login",
    ],
    [
      `https://other.invalid/auth/jwt/login?%73aml_code=${late}`,
      "https://other.invalid/auth/jwt/login",
    ],
    [
      `Failed to navigate to /dashboard?%73so_token=${late}`,
      "[Filtered protocol URL]",
    ],
    [
      `/backend/%73aml2_auth%2fcomplete/?%63=${late}`,
      "/backend/%73aml2_auth%2fcomplete/",
    ],
  ])("projects parameterized logentry value %s", (param, expected) => {
    // Shape of an actual parameterized captureMessage event.
    const template = "Cannot navigate to %s (attempt %s)";
    const event = { logentry: { message: template, params: [param, 2] } };
    const original = JSON.stringify(event);
    const safe = scrubSamlTelemetryEvent(event);
    expect(safe).toEqual({
      logentry: { message: template, params: [expected, 2] },
    });
    expect(JSON.stringify(safe)).not.toContain(late);
    expect(JSON.stringify(event)).toBe(original);
    expect(scrubSamlTelemetryEvent(safe)).toEqual(safe);
  });

  it("preserves ordinary parameterized logentry values", () => {
    const event = {
      logentry: {
        message: "Cannot navigate to %s after %s attempts (%s)",
        params: [
          "https://docs.invalid/guide/?code=javascript&state=ordinary",
          3,
          null,
        ],
      },
    };
    expect(scrubSamlTelemetryEvent(event)).toEqual(event);
  });

  it.each([
    [`/model-hub/skills/?content_search=${typedPhrase}`, "/model-hub/skills/"],
    [
      `https://api.example.invalid/model-hub/skills/?page=2&Content_Search=${typedPhrase}`,
      "https://api.example.invalid/model-hub/skills/?page=2",
    ],
    [
      `GET /model-hub/skills/?%63ontent_search=${typedPhrase}&tag=ops`,
      "GET /model-hub/skills/?tag=ops",
    ],
    // Nested in another parameter's value it cannot be removed on its own.
    [
      `/dashboard/skills?next=%2Fmodel-hub%2Fskills%2F%3Fcontent_search%3D${typedPhrase}`,
      "[Filtered protocol URL]",
    ],
  ])("removes the file-text search from URL %s", (input, expected) => {
    expect(scrubProtocolUrl(input)).toBe(expected);
    expect(scrubProtocolUrl(expected)).toBe(expected);
  });

  it("removes the file-text search from request breadcrumbs, HTTP spans and events without changing them", () => {
    const listUrl = `https://api.example.invalid/model-hub/skills/?content_search=${typedPhrase}&page=3`;
    const cleanUrl = "https://api.example.invalid/model-hub/skills/?page=3";
    const breadcrumb = {
      category: "fetch",
      data: { method: "GET", url: listUrl },
    };
    const scrubbedCrumb = scrubSamlBreadcrumb(breadcrumb);
    expect(scrubbedCrumb.data).toEqual({ method: "GET", url: cleanUrl });
    expect(scrubbedCrumb).not.toHaveProperty("message");

    // The query beside a scrubbed URL goes with it.
    const spanData = {
      "url.full": listUrl,
      "url.query": `?content_search=${typedPhrase}&page=3`,
      "http.query": `content_search=${typedPhrase}&page=3`,
      "http.response.status_code": 200,
    };
    const span = { description: `GET ${listUrl}`, data: spanData };
    const scrubbedSpan = scrubSamlSpan(span);
    expect(scrubbedSpan.description).toBe(`GET ${cleanUrl}`);
    expect(scrubbedSpan.data).toEqual({
      "url.full": cleanUrl,
      "http.response.status_code": 200,
    });
    // A query recorded without its URL is checked on its own.
    const lone = { "http.query": `page=1&content_search=${typedPhrase}` };
    expect(scrubSamlSpan({ data: lone }).data).toEqual({});

    const event = scrubSamlTelemetryEvent({
      request: {
        url: "https://api.example.invalid/model-hub/skills/",
        query_string: [
          ["page", "3"],
          ["content_search", typedPhrase],
        ],
      },
      breadcrumbs: [breadcrumb],
      spans: [span, { data: lone }],
    });
    expect(event.request).toEqual({
      url: "https://api.example.invalid/model-hub/skills/",
    });
    expect(JSON.stringify(event)).not.toContain(typedPhrase);
    expect(breadcrumb.data.url).toBe(listUrl);
    expect(spanData["url.full"]).toBe(listUrl);
  });

  it.each([
    ["text", `page=2&content_search=${typedPhrase}`],
    ["percent-encoded text", `%63ontent_search=${typedPhrase}`],
    [
      "key/value pairs",
      [
        ["page", "2"],
        ["CONTENT_SEARCH", typedPhrase],
      ],
    ],
    ["a dictionary", { page: "2", content_search: typedPhrase }],
  ])("drops a request query with the file-text search as %s", (_, query) => {
    const request = { url: "/model-hub/skills/", query_string: query };
    expect(scrubSamlTelemetryEvent({ request }).request).toEqual({
      url: "/model-hub/skills/",
    });
  });

  it("keeps request queries without a file-text search", () => {
    const span = { data: { "url.query": "?tag=policy&page=2" } };
    expect(scrubSamlSpan(span)).toEqual(span);
    const request = {
      url: "/model-hub/skills/contexts/",
      query_string: { tag: "ops" },
    };
    expect(scrubSamlTelemetryEvent({ request })).toEqual({ request });
  });

  it("removes the file-text search from breadcrumb messages and data", () => {
    const failed = scrubSamlBreadcrumb({
      category: "console",
      message: `Request failed: /model-hub/skills/?content_search=${typedPhrase}`,
    });
    expect(failed.message).toBe("[Filtered protocol URL]");
    const logged = scrubSamlBreadcrumb({
      category: "console",
      message: `POST /model-hub/skills/?content_search=${typedPhrase}&page=1`,
    });
    expect(logged.message).toBe("POST /model-hub/skills/?page=1");
    const plain = { category: "console", message: "Loaded 12 skills" };
    expect(scrubSamlBreadcrumb(plain).message).toBe("Loaded 12 skills");
    const request = scrubSamlBreadcrumb({
      category: "fetch",
      data: { method: "GET", content_search: typedPhrase },
    });
    expect(request.data).toEqual({ method: "GET" });
  });

  it("covers actual event/transaction/performance fields without mutating input", () => {
    const event = {
      type: "transaction",
      transaction: initialUrl,
      request: { url: lateUrl, method: "GET" },
      breadcrumbs: [
        {
          category: "navigation",
          data: { from: initialUrl, to: lateUrl, extra: "keep" },
        },
      ],
      spans: [
        {
          op: "browser.load",
          description: initialUrl,
          data: { "http.url": lateUrl, duration: 23 },
          attributes: { "url.full": initialUrl },
        },
      ],
      contexts: {
        trace: {
          op: "navigation",
          description: initialUrl,
          "url.full": lateUrl,
        },
        custom: { diagnostic: "keep" },
      },
      urls: [initialUrl, lateUrl],
      exception: {
        values: [
          { type: "SecurityError", value: `Cannot navigate to ${initialUrl}` },
        ],
      },
      message: "Ordinary safe diagnostic",
    };
    const original = JSON.stringify(event);
    const safe = scrubSamlTelemetryEvent(event);
    expect(JSON.stringify(safe)).not.toContain(initial);
    expect(JSON.stringify(safe)).not.toContain(late);
    expect(safe.spans[0].data.duration).toBe(23);
    expect(safe.exception.values[0].type).toBe("SecurityError");
    expect(safe.message).toBe("Ordinary safe diagnostic");
    expect(JSON.stringify(event)).toBe(original);
  });

  it("projects a marketplace link code kept by navigation timing, LoAF and Replay", () => {
    // The app removes ?aws_link_code with replaceState, but the navigation
    // performance entry, script invoker and Replay URL list keep the arrival URL.
    const arrival = `https://app.owned.invalid/auth/jwt/login?returnTo=%2Fdashboard%2Fdevelop&aws_link_code=${late}`;
    const clean =
      "https://app.owned.invalid/auth/jwt/login?returnTo=%2Fdashboard%2Fdevelop";
    const span = {
      op: "browser.navigation",
      description: arrival,
      data: { "performance.entry.name": arrival, duration: 12 },
      attributes: { "browser.script.invoker": arrival },
    };
    expect(scrubSamlSpan(span)).toEqual({
      ...span,
      description: clean,
      data: { "performance.entry.name": clean, duration: 12 },
      attributes: { "browser.script.invoker": clean },
    });
    // Auth-route replay events are dropped outright; non-auth replay URLs strip aws_link_code.
    expect(
      samlUrlPrivacyIntegration().processEvent({
        type: "replay_event",
        urls: [arrival],
      }),
    ).toBeNull();
    const dashboardReplay = samlUrlPrivacyIntegration().processEvent({
      type: "replay_event",
      urls: [
        `https://app.owned.invalid/dashboard/develop?aws_link_code=${late}`,
      ],
    });
    expect(dashboardReplay.urls).toEqual([
      "https://app.owned.invalid/dashboard/develop",
    ]);
    expect(
      JSON.stringify(
        scrubSamlRecordingEvent({
          type: 5,
          data: { tag: "performanceSpan", payload: span },
        }),
      ),
    ).not.toContain(late);
  });

  it("redacts navigation before breadcrumb buffering", () => {
    const result = scrubSamlBreadcrumb({
      category: "navigation",
      data: { from: initialUrl, to: lateUrl },
      level: "info",
    });
    expect(result.data).toEqual({
      from: "https://app.owned.invalid/auth/jwt/login",
      to: "/dashboard/develop?keep=1",
    });
    expect(result.level).toBe("info");
  });

  it.each(["data", "attributes"])(
    "projects captured Long Animation Frame URL fields in %s",
    (key) => {
      // Field names/shape from installed SDK9.47.1's actual full-app transaction.
      // Credentials and URL values are synthetic; no captured capability is stored.
      const span = {
        op: "ui.long-animation-frame",
        description: "Main UI thread blocked",
        [key]: {
          "browser.script.invoker": initialUrl,
          "browser.script.invoker_type": "classic-script",
          "code.filepath": initialUrl,
          "code.function": "renderApplication",
          "browser.script.source_char_position": 42,
        },
      };
      const original = JSON.stringify(span);
      const expected = {
        ...span,
        [key]: {
          ...span[key],
          "browser.script.invoker": "https://app.owned.invalid/auth/jwt/login",
          "code.filepath": "https://app.owned.invalid/auth/jwt/login",
        },
      };
      expect(scrubSamlSpan(span)).toEqual(expected);
      expect(
        scrubSamlTelemetryEvent({ type: "transaction", spans: [span] }).spans,
      ).toEqual([expected]);
      expect(
        scrubSamlRecordingEvent({
          type: 5,
          data: { tag: "performanceSpan", payload: span },
        }).data.payload,
      ).toEqual(expected);
      expect(JSON.stringify(span)).toBe(original);
      expect(scrubSamlSpan(expected)).toEqual(expected);
    },
  );

  it.each([
    ["Window.requestAnimationFrame", "src/components/App.jsx"],
    ["setTimeout", "https://assets.owned.invalid/app.js?build=7"],
    ["onClick", "/src/ordinary-file.ts"],
    [null, 42],
  ])(
    "preserves ordinary script invoker %s and source %s",
    (invoker, filepath) => {
      const span = {
        description: "Main UI thread blocked",
        data: {
          "browser.script.invoker": invoker,
          "code.filepath": filepath,
          "code.function": "renderApplication",
          "custom.diagnostic": initialUrl,
        },
      };
      expect(scrubSamlSpan(span)).toEqual(span);
    },
  );

  const dashboard = "https://app.invalid/dashboard/develop";
  const resetUrl = `https://app.invalid/accounts/password-reset-confirm/id/${late}/`;
  const dashboardReplay = {
    type: "replay_event",
    urls: [dashboard],
    request: { url: dashboard, headers: { Referer: dashboard } },
  };

  it("drops the entire replay segment for an auth checkout in its URL history", () => {
    const integration = samlUrlPrivacyIntegration();
    expect(integration.name).toBe("SamlUrlPrivacy");
    expect(
      integration.processEvent({
        ...dashboardReplay,
        urls: [dashboard, initialUrl],
      }),
    ).toBeNull();
    expect(integration.processEvent(dashboardReplay)).toEqual(dashboardReplay);
  });

  it.each([
    ["request.url (login)", initialUrl, dashboard],
    ["request.url (reset)", resetUrl, dashboard],
    ["request.headers.Referer", dashboard, resetUrl],
  ])(
    "drops a replay with empty URL history and a blocked HttpContext %s",
    (_, url, referer) => {
      const integration = samlUrlPrivacyIntegration();
      expect(
        integration.processEvent({
          type: "replay_event",
          urls: [],
          request: { url, headers: { Referer: referer } },
        }),
      ).toBeNull();
      expect(integration.processEvent(dashboardReplay)).toEqual(
        dashboardReplay,
      );
    },
  );

  async function freshPage() {
    vi.resetModules();
    return import("../saml-telemetry-urls");
  }

  it("blocks later segments when only Replay's URL history saw the token visit", async () => {
    const integration = (await freshPage()).samlUrlPrivacyIntegration();
    expect(integration.processEvent(dashboardReplay)).toEqual(dashboardReplay);
    expect(
      integration.processEvent({
        ...dashboardReplay,
        urls: [initialUrl, resetUrl, dashboard],
      }),
    ).toBeNull();
    for (let id = 1; id <= 3; id++) {
      expect(
        integration.processEvent({ ...dashboardReplay, segment_id: id }),
      ).toBeNull();
    }
  });

  it.each([
    ["/auth/jwt/invitation/accept/id/example", true],
    ["/auth/jwt/invitation/set-password/id/example", false],
    ["/auth/jwt/verify/id/example", true],
    ["/%61uth/jwt/verify/%2f/example", false],
    ["/shared/example", false],
    ["/review/example", false],
  ])(
    "blocks every segment after visiting %s (at init: %s) until reload",
    async (path, atInit) => {
      const { href } = window.location;
      const { state } = window.history;
      try {
        window.history.replaceState(null, "", atInit ? path : "/dashboard");
        const page = await freshPage();
        const integration = page.samlUrlPrivacyIntegration();
        if (!atInit) {
          window.history.replaceState(null, "", path);
          page.noteSentryReplayPath(window.location.pathname);
        }
        window.history.replaceState(null, "", "/dashboard");
        page.noteSentryReplayPath(window.location.pathname);
        for (let id = 1; id <= 3; id++) {
          const segment = {
            ...dashboardReplay,
            segment_id: id,
            timestamp: Date.now() / 1000 + id * 60,
          };
          expect(integration.processEvent(segment)).toBeNull();
        }
        const reloaded = (await freshPage()).samlUrlPrivacyIntegration();
        expect(reloaded.processEvent(dashboardReplay)).toEqual(dashboardReplay);
      } finally {
        window.history.replaceState(state, "", href);
      }
    },
  );

  it("uses only segment URL checks after login", () => {
    const { href } = window.location;
    const { state } = window.history;
    try {
      window.history.replaceState(null, "", "/auth/jwt/login");
      const integration = samlUrlPrivacyIntegration();
      window.history.replaceState(null, "", "/dashboard");
      noteSentryReplayPath(window.location.pathname);
      expect(integration.processEvent(dashboardReplay)).toEqual(
        dashboardReplay,
      );
      expect(
        integration.processEvent({ ...dashboardReplay, urls: [initialUrl] }),
      ).toBeNull();
    } finally {
      window.history.replaceState(state, "", href);
    }
  });

  it("keeps an ordinary dashboard replay segment", () => {
    expect(samlUrlPrivacyIntegration().processEvent(dashboardReplay)).toEqual(
      dashboardReplay,
    );
  });

  const consoleEvent = (...args) => ({
    type: 5,
    data: {
      tag: "breadcrumb",
      payload: { category: "console", data: { arguments: args } },
    },
  });

  it.each([
    [resetUrl, true],
    [dashboard, false],
    ["Redirecting to /auth/jwt/login#example", true],
    [`From "${dashboard}" to '${resetUrl}'`, true],
    [`Redirecting to ${dashboard}`, false],
  ])("filters nested console argument URL %s", (target, blocked) => {
    const event = consoleEvent("redirect", { response: { target } });
    expect(filterReplayRecordingEvent(event)).toEqual(blocked ? null : event);
  });

  it.each([
    ["/auth/jwt/login", true],
    [dashboard, false],
  ])(
    "filters console message URL %s with a truncated argument",
    (url, blocked) => {
      const event = consoleEvent("Redirecting to ...");
      event.data.payload.message = `Redirecting to ${url}`;
      expect(filterReplayRecordingEvent(event)).toEqual(blocked ? null : event);
    },
  );

  it.each([
    [resetUrl, true],
    [dashboard, false],
  ])("filters console argument property name %s", (url, blocked) => {
    const event = consoleEvent({ response: { [url]: 200 } });
    expect(filterReplayRecordingEvent(event)).toEqual(blocked ? null : event);
  });

  it.each(["message", "key"])(
    "enforces the console %s character budget before parsing",
    (field) => {
      const eventFor = (value) => {
        if (field === "key") return consoleEvent({ [value]: true });
        const event = consoleEvent();
        event.data.payload.message = value;
        return event;
      };
      const NativeURL = globalThis.URL;
      const parse = vi.fn(function (...args) {
        return new NativeURL(...args);
      });
      vi.stubGlobal("URL", parse);
      try {
        const atLimit = dashboard.padEnd(4096, "x");
        const oversized = `${atLimit}x`;
        const clean = eventFor(atLimit);
        expect(filterReplayRecordingEvent(clean)).toEqual(clean);
        expect(parse.mock.calls.map(([url]) => url)).toContain(atLimit);
        expect(filterReplayRecordingEvent(eventFor(oversized))).toBeNull();
        expect(parse.mock.calls.map(([url]) => url)).not.toContain(oversized);
        expect(
          filterReplayRecordingEvent(
            eventFor("/auth/jwt/login".padStart(4096)),
          ),
        ).toBeNull();
      } finally {
        vi.unstubAllGlobals();
      }
    },
  );

  it.each([
    [`${dashboard},https://app.invalid/auth/jwt/login`, true],
    [`${dashboard},/auth/jwt/login`, true],
    [`${dashboard}https://app.invalid/auth/jwt/login`, true],
    [`${dashboard},${dashboard},/dashboard`, false],
  ])("checks every URL in the console list %s", (list, blocked) => {
    const event = consoleEvent(list);
    expect(filterReplayRecordingEvent(event)).toEqual(blocked ? null : event);
  });

  it("drops a console breadcrumb with a reset URL at depth six", () => {
    const event = consoleEvent({
      a: { b: { c: { d: { target: resetUrl } } } },
    });
    expect(filterReplayRecordingEvent(event)).toBeNull();
  });

  it.each([
    [198, false],
    [199, true],
  ])(
    "drops a clean object with %i fields only above the 200-node budget",
    (size, blocked) => {
      // The arguments array and the object itself count as two nodes.
      const fields = Array.from({ length: size }, (_, i) => [i, i]);
      const event = consoleEvent(Object.fromEntries(fields));
      expect(filterReplayRecordingEvent(event)).toEqual(blocked ? null : event);
    },
  );

  it.each([
    [20, false],
    [21, true],
  ])(
    "drops a string with %i dashboard URLs only above the candidate budget",
    (size, blocked) => {
      const urls = Array(size).fill(dashboard).join(" ");
      const event = consoleEvent(`Visited ${urls}`);
      expect(filterReplayRecordingEvent(event)).toEqual(blocked ? null : event);
    },
  );

  it("projects actual standalone DSC transaction without mutating cached sampling context", () => {
    const trace = Object.freeze({
      transaction: initialUrl,
      trace_id: "1".repeat(32),
      public_key: "owned",
      sampled: "true",
      sample_rate: "1",
      sample_rand: "0.25",
      release: "owned-release",
      environment: "staging",
    });
    const headers = Object.freeze({ trace, sent_at: "2026-11-03T00:00:00Z" });
    const safe = scrubSamlEnvelopeHeaders(headers);
    expect(safe).toEqual({
      ...headers,
      trace: {
        ...trace,
        transaction: "https://app.owned.invalid/auth/jwt/login",
      },
    });
    expect(headers.trace).toBe(trace);
    expect(trace.transaction).toBe(initialUrl);
    expect(safe.trace).not.toBe(trace);
    expect(scrubSamlEnvelopeHeaders(safe)).toBe(safe);
  });

  it.each([
    { trace: { transaction: "Main UI thread blocked", sampled: "true" } },
    {
      trace: {
        transaction: "/ordinary?code=javascript",
        trace_id: "1".repeat(32),
      },
    },
    { event_id: "2".repeat(32), sent_at: "2026-11-03T00:00:00Z" },
  ])("preserves nonprotocol envelope headers %s", (headers) => {
    expect(scrubSamlEnvelopeHeaders(headers)).toBe(headers);
  });

  it("registers the public transport hook and preserves envelope item identities", () => {
    let hook;
    samlUrlPrivacyIntegration().setup({
      on(name, callback) {
        expect(name).toBe("beforeEnvelope");
        hook = callback;
      },
    });
    const header = {
      trace: { transaction: initialUrl, trace_id: "1".repeat(32) },
    };
    const items = [[{ type: "span" }, { data: { diagnostic: "keep" } }]];
    const envelope = [header, items];
    hook(envelope);
    expect(envelope[0].trace.transaction).toBe(
      "https://app.owned.invalid/auth/jwt/login",
    );
    expect(header.trace.transaction).toBe(initialUrl);
    expect(envelope[1]).toBe(items);
  });

  it.each([
    { type: 4, data: { href: initialUrl, width: 1280, height: 720 } },
    {
      type: 5,
      data: {
        tag: "breadcrumb",
        payload: {
          category: "navigation",
          data: { from: initialUrl, to: lateUrl },
        },
      },
    },
    {
      type: 5,
      data: {
        tag: "performanceSpan",
        payload: {
          op: "browser.load",
          description: initialUrl,
          data: { previous: lateUrl },
        },
      },
    },
  ])("covers actual rrweb URL fields before compression", (input) => {
    const result = scrubSamlRecordingEvent(input);
    expect(JSON.stringify(result)).not.toContain(initial);
    expect(JSON.stringify(result)).not.toContain(late);
    expect(result.type).toBe(input.type);
  });

  it("does not replace Replay DOM masking or arbitrary application content", () => {
    const snapshot = {
      type: 2,
      data: { node: { textContent: "ordinary rendered content" } },
    };
    expect(scrubSamlRecordingEvent(snapshot)).toBe(snapshot);
    const custom = {
      type: 5,
      data: {
        tag: "custom",
        payload: { message: "ordinary content", data: { counter: 2 } },
      },
    };
    expect(scrubSamlRecordingEvent(custom)).toEqual(custom);
  });
});

describe("one-time values and personal text in error-report URLs", () => {
  const FILTERED = "[Filtered protocol URL]";
  const code = "c".repeat(40);
  const uid = "MTIzNDU";
  const person = "Jane%20Doe";
  const file = "https://bucket.storage.invalid/uploads/report.pdf";
  // A name with its first letter percent-encoded.
  const encodeFirst = (name) =>
    `%${name.charCodeAt(0).toString(16)}${name.slice(1)}`;

  const expectScrubbed = (input, expected) => {
    expect(scrubProtocolUrl(input)).toBe(expected);
    expect(scrubProtocolUrl(expected)).toBe(expected);
  };

  const oneTimeNames = [
    ...ONE_TIME_PARAMS,
    ...ONE_TIME_PARAM_PREFIXES.map((prefix) => `${prefix}partner_id`),
  ];

  // Each one-time name in the query (also in upper case and with an encoded
  // letter), in the fragment, after a request method, and in error text or
  // an encoded returnTo, where the whole value is replaced as before.
  const oneTimeRows = oneTimeNames.flatMap((name) => [
    [`/dashboard?keep=1&${name}=${code}`, "/dashboard?keep=1"],
    [`/dashboard?keep=1&${name.toUpperCase()}=${code}`, "/dashboard?keep=1"],
    [`/dashboard?keep=1&${encodeFirst(name)}=${code}`, "/dashboard?keep=1"],
    [
      `https://app.invalid/dashboard#${name}=${code}`,
      "https://app.invalid/dashboard",
    ],
    [
      `GET https://api.invalid/v1/?${name}=${code}`,
      "GET https://api.invalid/v1/",
    ],
    [`Cannot navigate to /dashboard?${name}=${code}`, FILTERED],
    [`Cannot navigate to /dashboard?${encodeFirst(name)}=${code}`, FILTERED],
    [`/auth/jwt/login?returnTo=%2Fdashboard%3F${name}%3D${code}`, FILTERED],
  ]);

  it.each(oneTimeRows)("removes a one-time name: %s", (input, expected) => {
    expectScrubbed(input, expected);
    expect(scrubProtocolUrl(input)).not.toContain(code);
  });

  it.each([
    "X-Amz-Signature",
    "X-Amz-Credential",
    "X-Amz-Date",
    "x-amz-any-later-name",
    "X-Goog-Signature",
    "X-Goog-Credential",
    "Signature",
    "sig",
    "AWSAccessKeyId",
    "GoogleAccessId",
    "Key-Pair-Id",
  ])("removes the storage signature name %s", (name) => {
    expectScrubbed(`${file}?keep=1&${name}=${code}`, `${file}?keep=1`);
    expectScrubbed(`${file}#${name}=${code}`, file);
    expectScrubbed(
      `${file}?keep=1&${encodeFirst(name)}=${code}`,
      `${file}?keep=1`,
    );
    expect(scrubProtocolUrl(`Image failed: ${file}?${name}=${code}`)).toBe(
      FILTERED,
    );
  });

  it("removes a whole signed storage link's query, also as a span's lcp.url", () => {
    const signed =
      `${file}?X-Amz-Algorithm=AWS4-HMAC-SHA256` +
      "&X-Amz-Credential=AKIA%2F20261211%2Fus-east-1%2Fs3%2Faws4_request" +
      "&X-Amz-Date=20261211T000000Z&X-Amz-Expires=900" +
      `&X-Amz-SignedHeaders=host&X-Amz-Signature=${code}`;
    expectScrubbed(signed, file);
    expectScrubbed(signed.replaceAll("-", "%2D"), file);
    const span = {
      op: "ui.webvital.lcp",
      attributes: { "lcp.url": signed, "lcp.size": 1200 },
    };
    expect(scrubSamlSpan(span)).toEqual({
      ...span,
      attributes: { "lcp.url": file, "lcp.size": 1200 },
    });
  });

  it.each([
    "/dashboard/develop?code=print&state=open&c=1",
    "https://docs.invalid/guide?code=javascript#code=sample",
    "Cannot navigate to /dashboard/develop?code=print&state=open",
    "/dashboard/gateway/guardrails/policies?policy=p1",
  ])("keeps code and state on a page that is not a callback: %s", (url) => {
    expect(scrubProtocolUrl(url)).toBe(url);
  });

  it("still removes code and state on a sign-in callback", () => {
    expectScrubbed(
      `/saml2_auth/complete/?code=${code}&state=${code}&keep=1`,
      "/saml2_auth/complete/?keep=1",
    );
  });

  // Each PAGE_PARAMS entry (analytics-url.js), on its own pages.
  it.each([
    // support-sign-in
    [`/sos?access=${code}&refresh=${code}&keep=1`, "/sos?keep=1"],
    [`/sos?code=${code}&keep=1`, "/sos?keep=1"],
    [`https://app.invalid/SOS/?refresh=${code}`, "https://app.invalid/SOS/"],
    // signin-unlock
    [
      `https://app.invalid/auth/jwt/unlock-account?token=${code}&keep=1`,
      "https://app.invalid/auth/jwt/unlock-account?keep=1",
    ],
    // mcp-authorization, also under a path prefix
    [
      `/mcp/authorize?request_id=${code}&code=${code}&state=${code}&scope=read`,
      "/mcp/authorize?scope=read",
    ],
    [
      `https://api.invalid/api/mcp/oauth/approve-info/?request_id=${code}`,
      "https://api.invalid/api/mcp/oauth/approve-info/",
    ],
    [
      `GET https://api.invalid/mcp/oauth/token?code=${code}&state=${code}`,
      "GET https://api.invalid/mcp/oauth/token",
    ],
    // sso-callback: token, beside the callback names removed before
    [`/saml2_auth/acs/?token=${code}&keep=1`, "/saml2_auth/acs/?keep=1"],
    [`/saml2_auth/acs/#token=${code}`, "/saml2_auth/acs/"],
    // connector-callback
    [
      `/integrations/slack/callback/?code=${code}&state=${code}&c=${code}`,
      "/integrations/slack/callback/",
    ],
    [
      `https://api.invalid/falcon-ai/mcp-connectors/42/oauth/callback/?code=${code}&state=${code}`,
      "https://api.invalid/falcon-ai/mcp-connectors/42/oauth/callback/",
    ],
    // github-install-return
    [
      `/dashboard/settings/integrations?github=complete&code=${code}&state=${code}&installation_id=9`,
      "/dashboard/settings/integrations?github=complete&installation_id=9",
    ],
    [
      `/dashboard/settings/workspace/w1/integrations?code=${code}`,
      "/dashboard/settings/workspace/w1/integrations",
    ],
    // Such a page inside a sign-in returnTo, encoded once and twice.
    [
      `/auth/jwt/login?returnTo=%2Fmcp%2Fauthorize%3Frequest_id%3D${code}%26scope%3Dread`,
      "/auth/jwt/login?returnTo=%2Fmcp%2Fauthorize%3Fscope%3Dread",
    ],
    [
      `/x?next=%252Fmcp%252Fauthorize%253Frequest_id%253D${code}`,
      "/x?next=%252Fmcp%252Fauthorize",
    ],
    // Error text with one is replaced whole, as for callback names.
    [`Cannot navigate to /mcp/authorize?request_id=${code}`, FILTERED],
  ])("removes a page's own one-time names: %s", (input, expected) => {
    expectScrubbed(input, expected);
    expect(scrubProtocolUrl(input)).not.toContain(code);
  });

  it.each([
    "/dashboard/gateway/logs?request_id=req-1&code=200&state=open",
    "/dashboard/settings/access?access=read&refresh=5",
    "/dashboard/settings/integrations/conn-1?code=1&state=2",
    "/auth/jwt/login?returnTo=%2Fdashboard%3Frequest_id%3Dreq-1",
    "Cannot navigate to /dashboard/develop?token=abc&access=read",
    // The callback rule keeps its own letter case.
    "/SAML2_AUTH/acs/?token=upper-case-path",
  ])("keeps the same names on other pages: %s", (url) => {
    expect(scrubProtocolUrl(url)).toBe(url);
  });

  it("cleans a span's query field for the page its URL opens", () => {
    const page = "https://api.invalid/mcp/oauth/approve-info/";
    const span = {
      op: "http.client",
      data: {
        url: `${page}?request_id=${code}`,
        "http.query": `?request_id=${code}`,
        "url.query": `request_id=${code}&a=1`,
      },
    };
    expect(scrubSamlSpan(span)).toEqual({
      op: "http.client",
      data: { url: page, "http.query": "", "url.query": "a=1" },
    });
    const callback = {
      data: {
        url: `https://api.invalid/saml2_auth/acs/?code=${code}`,
        "http.query": `?code=${code}&token=${code}&keep=1`,
      },
    };
    expect(scrubSamlSpan(callback)).toEqual({
      data: {
        url: "https://api.invalid/saml2_auth/acs/",
        "http.query": "?keep=1",
      },
    });
    const other = {
      data: {
        url: "https://api.invalid/tracer/x/",
        "http.query": "?request_id=r1",
      },
    };
    expect(scrubSamlSpan(other)).toEqual(other);
  });

  // Web vital and interaction spans name their page in `transaction`, in
  // data or in attributes.
  const transactionRows = ["data", "attributes"].flatMap((field) =>
    ["ui.interaction.click", "ui.webvital.lcp"].flatMap((op) => [
      [field, op, `/shared/${code}`, "/shared/[redacted]"],
      [
        field,
        op,
        `/auth/jwt/verify/${uid}/${code}`,
        "/auth/jwt/verify/[redacted]/[redacted]",
      ],
    ]),
  );

  it.each(transactionRows)(
    "cleans %s.transaction of a %s span: %s",
    (field, op, page, clean) => {
      const span = { op, [field]: { transaction: page } };
      expect(scrubSamlSpan(span)).toEqual({
        op,
        [field]: { transaction: clean },
      });
      const event = scrubSamlTelemetryEvent({ spans: [span] });
      expect(JSON.stringify(event)).not.toContain(code);
    },
  );

  // A capability or one-time name in a URL encoded twice inside another
  // URL's parameter, or deeper, is removed there.
  it.each([
    [
      `/x?next=%252Fdashboard%253Fsso_token%253D${code}`,
      "/x?next=%252Fdashboard",
    ],
    [
      `/x?next=%252Fdashboard%253Fkeep%253D1%2526X-Amz-Signature%253D${code}`,
      "/x?next=%252Fdashboard%253Fkeep%253D1",
    ],
    [
      `https://app.invalid/auth/jwt/login?returnTo=%252Fdashboard%253Fsaml_code%253D${code}`,
      "https://app.invalid/auth/jwt/login?returnTo=%252Fdashboard",
    ],
    // A returnTo inside a returnTo.
    [
      `/x?next=%2Fauth%2Fjwt%2Flogin%3FreturnTo%3D%25252Fdashboard%25253Fid_token%25253D${code}`,
      "/x?next=%2Fauth%2Fjwt%2Flogin%3FreturnTo%3D%25252Fdashboard",
    ],
    // Error text with one is replaced whole.
    [
      `Cannot navigate to /x?next=%252Fdashboard%253Fsso_token%253D${code}`,
      FILTERED,
    ],
  ])("removes a twice-encoded nested name: %s", (input, expected) => {
    expectScrubbed(input, expected);
    expect(scrubProtocolUrl(input)).not.toContain(code);
  });

  it.each([
    [
      `/auth/jwt/invitation/accept/${uid}/${code}`,
      "/auth/jwt/invitation/accept/[redacted]/[redacted]",
    ],
    [
      `/auth/jwt/invitation/set-password/${uid}/${code}/`,
      "/auth/jwt/invitation/set-password/[redacted]/[redacted]/",
    ],
    [
      `https://app.invalid/auth/jwt/verify/${uid}/${code}?next=1`,
      "https://app.invalid/auth/jwt/verify/[redacted]/[redacted]?next=1",
    ],
    [`/shared/${code}`, "/shared/[redacted]"],
    [
      `https://app.invalid/shared/${code}#trace`,
      "https://app.invalid/shared/[redacted]#trace",
    ],
    [
      `https://api.invalid/accounts/accept-invitation/${uid}/${code}/`,
      "https://api.invalid/accounts/accept-invitation/[redacted]/[redacted]/",
    ],
    [
      `POST https://api.invalid/accounts/password-reset-confirm/${uid}/${code}/`,
      "POST https://api.invalid/accounts/password-reset-confirm/[redacted]/[redacted]/",
    ],
    [
      `https://api.invalid/accounts/activate/${uid}/${code}/`,
      "https://api.invalid/accounts/activate/[redacted]/[redacted]/",
    ],
    [
      `https://api.invalid/tracer/shared/${code}/traces/t1/`,
      "https://api.invalid/tracer/shared/[redacted]/traces/t1/",
    ],
    [`/review/${code}`, "/review/[redacted]"],
    [
      `https://api.invalid/model-hub/review-links/${code}/items/i1/`,
      "https://api.invalid/model-hub/review-links/[redacted]/items/i1/",
    ],
    // Under a path prefix.
    [
      `https://app.invalid/app/auth/jwt/verify/${uid}/${code}`,
      "https://app.invalid/app/auth/jwt/verify/[redacted]/[redacted]",
    ],
    [
      `https://api.invalid/api/accounts/accept-invitation/${uid}/${code}/`,
      "https://api.invalid/api/accounts/accept-invitation/[redacted]/[redacted]/",
    ],
    // Encoded letters and letter case, as the router reads them.
    [`/%73hared/${code}`, "/shared/[redacted]"],
    [`/x?next=%2F%2573hared%2F${code}`, FILTERED],
    [`/SHARED/${code}`, "/SHARED/[redacted]"],
    [
      `/%61uth/jwt/%76erify/${uid}/${code}`,
      "/auth/jwt/verify/[redacted]/[redacted]",
    ],
    [
      `/auth/jwt/invitation/set%2Dpassword/${uid}/${code}`,
      "/auth/jwt/invitation/set-password/[redacted]/[redacted]",
    ],
    // An encoded slash or ? inside one parameter, as written and one
    // encoding deeper.
    [
      `/auth/jwt/verify/${uid}%2F${uid}/${code}`,
      "/auth/jwt/verify/[redacted]/[redacted]",
    ],
    [
      `/auth/jwt/verify/${uid}%3F${uid}/${code}`,
      "/auth/jwt/verify/[redacted]/[redacted]",
    ],
    [`/shared/${code}%2F${code}`, "/shared/[redacted]"],
    [`/x?next=%2Fauth%2Fjwt%2Fverify%2F${uid}%253F${uid}%2F${code}`, FILTERED],
    // Encoded slashes: a link inside another URL's parameter, encoded once
    // or twice.
    [`/auth/jwt/login?returnTo=%2Fshared%2F${code}`, FILTERED],
    [
      `/auth/jwt/login?returnTo=%2Fauth%2Fjwt%2Fverify%2F${uid}%2F${code}%3Fx%3D1`,
      FILTERED,
    ],
    [`/x?next=%252Fshared%252F${code}`, FILTERED],
    [`/x?next=https%3A%2F%2Fapp.invalid%2Fshared%2F${code}`, FILTERED],
    // In error text: the whole text is replaced, as for sign-in codes.
    [`Cannot navigate to /shared/${code} (attempt 2)`, FILTERED],
    [
      `Failed to fetch https://api.invalid/accounts/accept-invitation/${uid}/${code}/`,
      FILTERED,
    ],
    // A link cut off after its first parameter.
    [`/auth/jwt/verify/${code}`, "/auth/jwt/verify/[redacted]"],
  ])("replaces the codes in the token path %s", (input, expected) => {
    expectScrubbed(input, expected);
    expect(scrubProtocolUrl(input)).not.toContain(code);
    expect(scrubProtocolUrl(input)).not.toContain(uid);
  });

  it.each([
    "/src/pages/shared/SharedView.jsx",
    "src/pages/shared/SharedView.jsx",
    "https://app.invalid/src/pages/shared/SharedView.jsx",
    "webpack:///src/pages/shared/SharedView.jsx",
    "Error at /src/pages/shared/SharedView.jsx:12:3",
    "/dashboard/shared/abc",
    "/sharedx/abc",
    "https://api.invalid/tracer/shared-links/abc/",
    "/auth/jwt/verify",
    "/auth/jwt/verify/",
  ])("keeps a path that is not a token route: %s", (path) => {
    expect(scrubProtocolUrl(path)).toBe(path);
    const span = { data: { "code.filepath": path } };
    expect(scrubSamlSpan(span)).toEqual(span);
  });

  // A relative path to a shared/ folder reads as a /shared/ link to the
  // sign-in step's token-path check, which replaces the whole text.
  it.each([
    "../shared/index.js",
    "./shared/BuildFilesField.jsx",
    "Cannot find module './shared/CodeSnippet'",
  ])("replaces a relative shared/ path whole: %s", (path) => {
    expect(scrubProtocolUrl(path)).toBe(FILTERED);
  });

  it.each([
    ["https://name:pw@app.invalid/dashboard", "https://app.invalid/dashboard"],
    ["https://name@app.invalid/", "https://app.invalid/"],
    ["https://name:p@ss@app.invalid/x?keep=1", "https://app.invalid/x?keep=1"],
    ["GET https://name:pw@api.invalid/v1/", "GET https://api.invalid/v1/"],
    ["wss://name:pw@ws.invalid/socket", "wss://ws.invalid/socket"],
    [
      `https://name:pw@app.invalid/x?saml_code=${code}`,
      "https://app.invalid/x",
    ],
    [
      "Failed to load https://name:pw@cdn.invalid/app.js",
      "Failed to load https://cdn.invalid/app.js",
    ],
    [
      "Redirect to /login?next=https://name:pw@app.invalid/x",
      "Redirect to /login?next=https://app.invalid/x",
    ],
  ])("removes a user name and password: %s", (input, expected) => {
    expectScrubbed(input, expected);
    expect(scrubProtocolUrl(input)).not.toContain("name");
  });

  it.each([
    "https://app.invalid/invite?email=person@example.invalid",
    "Contact person@example.invalid",
    "mailto:person@example.invalid",
    "https://app.invalid/@team/page",
  ])("keeps an address without a user name: %s", (value) => {
    expect(scrubProtocolUrl(value)).toBe(value);
  });

  const once = encodeURIComponent(person);
  const twice = encodeURIComponent(once);
  it.each([
    [`/skills?search=${person}&tag=support`, "/skills?search=&tag=support"],
    [`/skills?tag=support&search=${person}`, "/skills?tag=support&search="],
    [`/skills?search=a%26b+${person}&page=2`, "/skills?search=&page=2"],
    [
      `https://app.invalid/skills#search=${person}`,
      "https://app.invalid/skills#search=",
    ],
    [
      `https://app.invalid/#/skills?search=${person}`,
      "https://app.invalid/#/skills?search=",
    ],
    [
      `https://api.invalid/accounts/users/?page=1&search=${person}`,
      "https://api.invalid/accounts/users/?page=1&search=",
    ],
    // A returnTo, encoded once (the sign-in link AuthGuard builds) and twice.
    [
      `/auth/jwt/login?returnTo=%2Fskills%3Fsearch%3D${once}%26tag%3Dsupport`,
      "/auth/jwt/login?returnTo=%2Fskills%3Fsearch%3D%26tag%3Dsupport",
    ],
    [
      `/auth/jwt/login?returnTo=%2Fskills%3Ftag%3Dx%26search%3D${once}%2526b`,
      "/auth/jwt/login?returnTo=%2Fskills%3Ftag%3Dx%26search%3D",
    ],
    [
      `/x?next=%2Fauth%2Fjwt%2Flogin%3FreturnTo%3D%252Fskills%253Fsearch%253D${twice}%2526tag%253Dx`,
      "/x?next=%2Fauth%2Fjwt%2Flogin%3FreturnTo%3D%252Fskills%253Fsearch%253D%2526tag%253Dx",
    ],
    [
      `Cannot navigate to /skills?search=${person} (attempt 2)`,
      "Cannot navigate to /skills?search= (attempt 2)",
    ],
  ])("removes search text: %s", (input, expected) => {
    expectScrubbed(input, expected);
    expect(scrubProtocolUrl(input)).not.toContain("Jane");
  });

  it.each([
    "/skills?research=1",
    "/skills?searchable=true&search_mode=all",
    "/skills?tag=search",
    "/x?q=hello",
  ])("keeps other parameters that mention search: %s", (url) => {
    expect(scrubProtocolUrl(url)).toBe(url);
  });

  it.each([
    "https://app.invalid/dashboard/develop?page=2&sort=name#top",
    "/dashboard/observe/p1/trace/t1?tab=spans",
    "https://api.invalid/accounts/users/?page=1&limit=20",
    "/auth/jwt/login?returnTo=%2Fdashboard%2Fdevelop",
    "https://cdn.invalid/assets/index-abc123.js",
    "GET https://api.invalid/tracer/trace/list/?project_id=p1",
    "Failed to fetch dynamically imported module: https://app.invalid/a.js",
  ])("keeps an ordinary URL unchanged: %s", (url) => {
    expect(scrubProtocolUrl(url)).toBe(url);
  });

  it("cleans the query and fragment fields of a request span", () => {
    const url = `https://api.invalid/accounts/users/?page=1&search=${person}`;
    const span = {
      op: "http.client",
      description: `GET ${url}`,
      data: {
        url,
        "http.query": `?page=1&search=${person}`,
        "http.fragment": `#sso_token=${code}`,
        "url.query": `page=1&X-Amz-Signature=${code}`,
        "http.method": "GET",
      },
    };
    const original = JSON.stringify(span);
    const clean = "https://api.invalid/accounts/users/?page=1&search=";
    expect(scrubSamlSpan(span)).toEqual({
      ...span,
      description: `GET ${clean}`,
      data: {
        ...span.data,
        url: clean,
        "http.query": "?page=1&search=",
        "http.fragment": "",
        "url.query": "page=1",
      },
    });
    expect(JSON.stringify(span)).toBe(original);
    const ordinary = { data: { "http.query": "?page=2", "url.query": "a=1" } };
    expect(scrubSamlSpan(ordinary)).toEqual(ordinary);
  });

  it("cleans the Referer header of an event's request", () => {
    const event = {
      request: {
        url: `https://app.invalid/dashboard?search=${person}`,
        headers: {
          Referer: `https://app.invalid/auth/jwt/invitation/accept/${uid}/${code}`,
          "User-Agent": "Mozilla/5.0",
        },
      },
    };
    const original = JSON.stringify(event);
    expect(scrubSamlTelemetryEvent(event)).toEqual({
      request: {
        url: "https://app.invalid/dashboard?search=",
        headers: {
          Referer:
            "https://app.invalid/auth/jwt/invitation/accept/[redacted]/[redacted]",
          "User-Agent": "Mozilla/5.0",
        },
      },
    });
    expect(JSON.stringify(event)).toBe(original);
  });

  it("leaves the values out of every field of an error event", () => {
    const event = {
      message: `Cannot navigate to /shared/${code}`,
      transaction: `/auth/jwt/verify/${uid}/${code}`,
      exception: {
        values: [
          {
            type: "TypeError",
            value: `Failed to fetch https://name:pw@api.invalid/tracer/shared/${code}/`,
          },
        ],
      },
      breadcrumbs: [
        {
          category: "navigation",
          data: { from: `/skills?search=${person}`, to: `/shared/${code}` },
        },
        {
          category: "xhr",
          data: { url: `${file}?X-Amz-Signature=${code}`, status_code: 200 },
        },
      ],
      contexts: {
        trace: { "url.full": `https://app.invalid/shared/${code}` },
      },
      request: {
        url: `https://app.invalid/auth/jwt/login?returnTo=%252Fdashboard%253Fsso_token%253D${code}`,
      },
      spans: [
        {
          op: "ui.interaction.click",
          data: { transaction: `/shared/${code}` },
        },
        {
          op: "ui.webvital.lcp",
          attributes: { transaction: `/auth/jwt/verify/${uid}/${code}` },
        },
        {
          op: "http.client",
          data: {
            url: `https://api.invalid/v1/export/?next=%252Fdownload%253FX-Amz-Signature%253D${code}`,
          },
        },
      ],
    };
    const safe = scrubSamlTelemetryEvent(event);
    const text = JSON.stringify(safe);
    for (const value of [code, uid, "Jane", "name:pw"]) {
      expect(text).not.toContain(value);
    }
    expect(text).toContain("/shared/[redacted]");
    expect(text).toContain("/auth/jwt/verify/[redacted]/[redacted]");
    expect(safe.request.url).toBe(
      "https://app.invalid/auth/jwt/login?returnTo=%252Fdashboard",
    );
    expect(safe.spans.map((span) => span.data ?? span.attributes)).toEqual([
      { transaction: "/shared/[redacted]" },
      { transaction: "/auth/jwt/verify/[redacted]/[redacted]" },
      { url: "https://api.invalid/v1/export/?next=%252Fdownload" },
    ]);
  });

  it("cleans every string in an event's extra data", () => {
    // A slow lazy import reports location.pathname in extra.path.
    const event = {
      message: "Lazy import still pending after 10000ms",
      extra: {
        path: `/shared/${code}`,
        nested: { list: [`/auth/jwt/verify/${uid}/${code}`, 3] },
        count: 2,
      },
    };
    const original = JSON.stringify(event);
    expect(scrubSamlTelemetryEvent(event)).toEqual({
      message: "Lazy import still pending after 10000ms",
      extra: {
        path: "/shared/[redacted]",
        nested: { list: ["/auth/jwt/verify/[redacted]/[redacted]", 3] },
        count: 2,
      },
    });
    expect(JSON.stringify(event)).toBe(original);
  });

  it.each([
    `Cannot navigate to https://[broken/saml2_auth/acs/?token=${code}`,
    `https://[broken/saml2_auth/acs/?token=${code}`,
  ])("replaces an unparseable callback URL with a token: %s", (value) => {
    expect(scrubProtocolUrl(value)).toBe(FILTERED);
  });

  it("reads long inputs in one pass", () => {
    // Error text, which has no length limit (a whole URL field over 32768
    // characters is replaced before these steps).
    const links = `Visited ${`/shared/${code} `.repeat(5000)}`;
    // A token path in error text replaces the whole text.
    expect(scrubProtocolUrl(links)).toBe(FILTERED);
    const unfinished = `Visited /auth/jwt/verify/${"x".repeat(50000)}`;
    expect(scrubProtocolUrl(unfinished)).toBe(
      "Visited /auth/jwt/verify/[redacted]",
    );
    const searches = `Visited /skills?${"search=a&".repeat(10000)}`;
    expect(scrubProtocolUrl(searches)).toBe(
      `Visited /skills?${"search=&".repeat(10000)}`,
    );
    const users = `Visited https://${"a@".repeat(20000)}host/`;
    expect(scrubProtocolUrl(users)).toBe("Visited https://host/");
    for (const unchanged of [
      `Visited %${"25".repeat(50000)}`,
      `Visited ${"//a".repeat(20000)}`,
      `Visited ${"=%2F".repeat(20000)}`,
      `Visited ${"?onboarding_x".repeat(10000)}`,
      `Visited ${"%3Fsearch".repeat(10000)}`,
      `Visited ${"a".repeat(50000)}://`,
    ]) {
      expect(scrubProtocolUrl(unchanged)).toBe(unchanged);
    }
  });
});

describe("path-segment token URL normalization", () => {
  const uid = "uid-9f8e7d6c";
  const secretToken = "tok-a1b2c3d4e5f6g7h8";

  it.each([
    [
      `/auth/jwt/invitation/accept/${uid}/${secretToken}`,
      "/auth/jwt/invitation/accept/[redacted]/[redacted]",
    ],
    [
      `https://app.owned.invalid/auth/jwt/invitation/set-password/${uid}/${secretToken}?keep=1`,
      "https://app.owned.invalid/auth/jwt/invitation/set-password/[redacted]/[redacted]?keep=1",
    ],
    [
      `GET https://app.owned.invalid/auth/jwt/verify/${uid}/${secretToken}`,
      "GET https://app.owned.invalid/auth/jwt/verify/[redacted]/[redacted]",
    ],
    [
      `https://api.owned.invalid/accounts/accept-invitation/${uid}/${secretToken}/`,
      "https://api.owned.invalid/accounts/accept-invitation/[redacted]/[redacted]/",
    ],
    [
      `/accounts/password-reset-confirm/${uid}/${secretToken}`,
      "/accounts/password-reset-confirm/[redacted]/[redacted]",
    ],
    [
      `https://app.owned.invalid/shared/${secretToken}?tab=overview`,
      "https://app.owned.invalid/shared/[redacted]?tab=overview",
    ],
    [
      `https://app.owned.invalid/shared/${secretToken}%2Fextra`,
      "https://app.owned.invalid/shared/[redacted]",
    ],
    [
      `/app/auth/jwt/invitation/accept/${uid}/${secretToken}`,
      "/app/auth/jwt/invitation/accept/[redacted]/[redacted]",
    ],
    [
      `Failed to load https://app.owned.invalid/auth/jwt/invitation/accept/${uid}/${secretToken}`,
      "[Filtered protocol URL]",
    ],
    [
      `/dashboard?next=%2Fauth%2Fjwt%2Finvitation%2Faccept%2F${uid}%2F${secretToken}`,
      "[Filtered protocol URL]",
    ],
  ])("replaces path segments for %s", (input, expected) => {
    const result = scrubProtocolUrl(input);
    expect(result).toBe(expected);
    expect(result).not.toContain(secretToken);
  });

  it.each([
    "/dashboard/projects/123",
    "https://app.owned.invalid/dashboard/shared/123",
    "/auth/jwt/login",
    "/auth/jwt/invitation/accept/[redacted]/[redacted]",
    "/shared/[redacted]",
  ])("leaves unrelated or already-normalized URL %s unchanged", (input) => {
    expect(scrubProtocolUrl(input)).toBe(input);
  });

  it("normalizes breadcrumbs, transactions, spans, and request URLs on invitation routes", () => {
    const inviteUrl = `https://app.owned.invalid/auth/jwt/invitation/accept/${uid}/${secretToken}`;
    const sharedUrl = `https://app.owned.invalid/shared/${secretToken}`;

    const breadcrumb = scrubSamlBreadcrumb({
      category: "navigation",
      data: { from: "/dashboard", to: inviteUrl },
    });
    expect(breadcrumb.data.to).toBe(
      "https://app.owned.invalid/auth/jwt/invitation/accept/[redacted]/[redacted]",
    );
    expect(breadcrumb.data.from).toBe("/dashboard");

    const span = scrubSamlSpan({
      description: `GET ${sharedUrl}`,
      data: { "http.url": sharedUrl },
      attributes: { "url.full": inviteUrl },
    });
    expect(span.description).toBe(
      "GET https://app.owned.invalid/shared/[redacted]",
    );
    expect(span.data["http.url"]).toBe(
      "https://app.owned.invalid/shared/[redacted]",
    );
    expect(span.attributes["url.full"]).toBe(
      "https://app.owned.invalid/auth/jwt/invitation/accept/[redacted]/[redacted]",
    );

    const event = scrubSamlTelemetryEvent({
      transaction: inviteUrl,
      request: { url: inviteUrl },
      breadcrumbs: [{ category: "navigation", data: { to: sharedUrl } }],
      spans: [{ description: `GET ${inviteUrl}` }],
      urls: [inviteUrl, "/dashboard/projects"],
    });
    expect(JSON.stringify(event)).not.toContain(secretToken);
    expect(JSON.stringify(event)).not.toContain(uid);
    expect(event.transaction).toBe(
      "https://app.owned.invalid/auth/jwt/invitation/accept/[redacted]/[redacted]",
    );
    expect(event.urls).toEqual([
      "https://app.owned.invalid/auth/jwt/invitation/accept/[redacted]/[redacted]",
      "/dashboard/projects",
    ]);
  });
});

describe("URL reduction follow-ups", () => {
  it("strips userinfo from JSON-escaped @ in event.message and percent-wrapped API params", () => {
    const jsonEvent = scrubSamlTelemetryEvent({
      message:
        'Request failed for {"url":"https://alice:pw\\u0040app.invalid/v1/items"}',
    });
    expect(jsonEvent.message).toBe(
      'Request failed for {"url":"https://app.invalid/v1/items"}',
    );
    expect(jsonEvent.message).not.toContain("alice");
    expect(jsonEvent.message).not.toContain("pw");

    const usernameOnly = scrubSamlTelemetryEvent({
      message: '{"url":"https://alice\\u0040app.invalid/v1/items"}',
    });
    expect(usernameOnly.message).toBe('{"url":"https://app.invalid/v1/items"}');

    const wrappedOnce = scrubProtocolUrl(
      "https://api.invalid/v1/proxy?target=https%3A%2F%2Falice%3Apw%40app.invalid%2Fv1&mode=fast",
    );
    expect(wrappedOnce).toBe(
      "https://api.invalid/v1/proxy?target=https%3A%2F%2Fapp.invalid%2Fv1&mode=fast",
    );
    expect(wrappedOnce).not.toContain("alice");

    const wrappedTwice = scrubProtocolUrl(
      "https://api.invalid/v1/proxy?target=https%253A%252F%252Falice%2540app.invalid%252Fv1&mode=fast",
    );
    expect(wrappedTwice).toBe(
      "https://api.invalid/v1/proxy?target=https%253A%252F%252Fapp.invalid%252Fv1&mode=fast",
    );

    // Ordinary email addresses without a URL scheme remain intact.
    expect(scrubProtocolUrl("Contact alice@app.invalid")).toBe(
      "Contact alice@app.invalid",
    );
  });

  it("removes sig= and #k= leftovers in unencoded and \\u-escaped nested URLs", () => {
    const unencodedSig =
      "https://app.invalid/view?url=https://files.invalid/doc.pdf?sig=secret-sig-1&keep=1";
    const span = scrubSamlSpan({
      data: { "http.url": unencodedSig },
      attributes: {
        "url.full":
          "https://app.invalid/view?url=https://files.invalid/doc.pdf#k=secret-key-1",
      },
    });
    expect(span.data["http.url"]).not.toContain("secret-sig-1");
    expect(span.data["http.url"]).toContain("keep=1");
    expect(span.data["http.url"]).toContain("files.invalid");
    expect(span.attributes["url.full"]).not.toContain("secret-key-1");
    expect(span.attributes["url.full"]).toContain("files.invalid");

    const unicodeEscaped = scrubSamlTelemetryEvent({
      request: {
        url: "https://app.invalid/view?url=https://files.invalid/doc.pdf\\u003fsig\\u003dsecret-sig-2\\u0026page\\u003d2\\u0023k\\u003dsecret-key-2",
      },
      breadcrumbs: [
        {
          category: "navigation",
          data: {
            from: "https://app.invalid/view?url=https://files.invalid/a.pdf#k=secret-key-3",
            to: "https://app.invalid/view?url=https://files.invalid/b.pdf?sig=secret-sig-3&tab=2",
          },
        },
      ],
    });
    expect(unicodeEscaped.request.url).not.toContain("secret-sig-2");
    expect(unicodeEscaped.request.url).not.toContain("secret-key-2");
    expect(unicodeEscaped.request.url).toContain("page");
    expect(unicodeEscaped.breadcrumbs[0].data.from).not.toContain(
      "secret-key-3",
    );
    expect(unicodeEscaped.breadcrumbs[0].data.to).not.toContain("secret-sig-3");
    expect(unicodeEscaped.breadcrumbs[0].data.to).toContain("tab=2");
  });

  it("empties dataset= values in API http.url, url.full, and span description", () => {
    const apiUrl =
      "https://api.invalid/model-hub/annotations/?dataset=private-customer-ds&page=2";
    const span = scrubSamlSpan({
      description: `GET ${apiUrl}`,
      data: {
        "http.url": apiUrl,
        "http.query": "dataset=private-customer-ds&page=2",
      },
      attributes: { "url.full": apiUrl },
    });
    expect(span.description).toBe(
      "GET https://api.invalid/model-hub/annotations/?dataset=&page=2",
    );
    expect(span.data["http.url"]).toBe(
      "https://api.invalid/model-hub/annotations/?dataset=&page=2",
    );
    expect(span.data["http.query"]).toBe("dataset=&page=2");
    expect(span.attributes["url.full"]).toBe(
      "https://api.invalid/model-hub/annotations/?dataset=&page=2",
    );
  });

  it("applies full URL reduction to exception frame filename and abs_path", () => {
    const event = scrubSamlTelemetryEvent({
      exception: {
        values: [
          {
            type: "Error",
            value: "Chunk failed",
            stacktrace: {
              frames: [
                {
                  filename:
                    "https://alice:pw@app.invalid/auth/jwt/verify/uid-1/tok-1/chunk.js?sig=secret-sig&dataset=ds-secret#k=secret-key",
                  abs_path:
                    "https://app.invalid/shared/secret-share/bundle.js?search=Jane&keep=1",
                },
                {
                  filename: "https://app.invalid/assets/index.js",
                  abs_path: "app:///src/App.jsx",
                },
              ],
            },
          },
        ],
      },
    });
    const [first, second] = event.exception.values[0].stacktrace.frames;
    expect(first.filename).toBe(
      "https://app.invalid/auth/jwt/verify/[redacted]/[redacted]/chunk.js?dataset=",
    );
    expect(first.abs_path).toBe(
      "https://app.invalid/shared/[redacted]/bundle.js?search=&keep=1",
    );
    expect(second).toEqual({
      filename: "https://app.invalid/assets/index.js",
      abs_path: "app:///src/App.jsx",
    });
  });

  it("reduces Location headers on requests, response contexts, and span attributes", () => {
    const event = scrubSamlTelemetryEvent({
      request: {
        url: "https://app.invalid/dashboard",
        headers: {
          Location:
            "https://app.invalid/auth/jwt/login?sso_token=secret-sso&next=home",
        },
      },
      contexts: {
        response: {
          headers: {
            location:
              "https://files.invalid/export.csv?sig=secret-sig&page=1#k=secret-key",
          },
        },
      },
      spans: [
        {
          data: {
            "http.response.header.location":
              "https://api.invalid/model-hub/annotations/?dataset=ds-1&tab=2",
          },
        },
      ],
    });
    expect(event.request.headers.Location).toBe(
      "https://app.invalid/auth/jwt/login?next=home",
    );
    expect(event.contexts.response.headers.location).toBe(
      "https://files.invalid/export.csv?page=1",
    );
    expect(event.spans[0].data["http.response.header.location"]).toBe(
      "https://api.invalid/model-hub/annotations/?dataset=&tab=2",
    );
  });

  it("narrows encoded URL reduction in query and fragment attributes instead of dropping the whole attribute", () => {
    const span = scrubSamlSpan({
      data: {
        "http.url": "https://app.invalid/view?tab=1",
        "http.query":
          "tab=1&next=https%3A%2F%2Ffiles.invalid%2Fdoc%3Fsig%3Dsecret-sig%26page%3D2",
        "http.fragment":
          "#section=top&next=https%3A%2F%2Ffiles.invalid%2Fdoc%3Fsig%3Dsecret-sig%26page%3D2&k=secret-key",
      },
    });
    expect(span.data["http.query"]).not.toContain("secret-sig");
    expect(span.data["http.query"]).toContain("tab=1");
    expect(span.data["http.query"]).toContain("page%3D2");
    expect(span.data["http.fragment"]).not.toContain("secret-sig");
    expect(span.data["http.fragment"]).not.toContain("secret-key");
    expect(span.data["http.fragment"]).toContain("section=top");
    expect(span.data["http.fragment"]).toContain("page%3D2");
  });

  it("reduces URLs written with numeric HTML entities without a trailing semicolon", () => {
    const signedWithEntities =
      "https://files.invalid/doc.pdf&#63X-Amz-Signature&#61secret-sig&#38page=1";
    const scrubbedSigned = scrubProtocolUrl(signedWithEntities);
    expect(scrubbedSigned).not.toContain("secret-sig");
    expect(scrubbedSigned).toContain("page=1");

    const tokenPathWithEntities =
      "https://app.invalid/auth&#x2fjwt&#x2fverify&#x2fuid-99&#x2ftok-secret";
    const scrubbedPath = scrubProtocolUrl(tokenPathWithEntities);
    expect(scrubbedPath).not.toContain("uid-99");
    expect(scrubbedPath).not.toContain("tok-secret");
  });

  it("does not truncate URL matching early on a closing bracket in a path filename", () => {
    const bracketedSigned =
      "https://files.invalid/reports/q4[final].pdf?X-Amz-Signature=secret-bracket-sig&page=2";
    const scrubbed = scrubProtocolUrl(bracketedSigned);
    expect(scrubbed).not.toContain("secret-bracket-sig");
    expect(scrubbed).toContain("page=2");

    const replayConsole = filterReplayRecordingEvent({
      type: 5,
      data: {
        tag: "breadcrumb",
        payload: {
          category: "console",
          data: {
            arguments: [
              "opening https://app.invalid/prefix[1]/shared/secret-share-code",
            ],
          },
        },
      },
    });
    expect(replayConsole).toBeNull();
  });

  it("reduces data: URLs with spaced charset parameters in span descriptions", () => {
    const span = scrubSamlSpan({
      description:
        "GET data:text/html; charset=utf-8,<h1>SECRET_INLINE_PAYLOAD</h1>",
      data: {
        url: "data:text/plain; charset=utf-8;base64,U0VDUkVUX0JPRFkwMQ==",
      },
    });
    expect(span.description).toBe("GET [Filtered protocol URL]");
    expect(span.description).not.toContain("SECRET_INLINE_PAYLOAD");
    expect(span.data.url).toBe("[Filtered protocol URL]");
    expect(span.data.url).not.toContain("U0VDUkVUX0JPRFkwMQ==");
  });

  it("redacts token query parameters on the existing-user invite accept API route", () => {
    const inviteToken = "signed-invite-token-secret-999";
    const apiUrl = `https://api.owned.invalid/accounts/organization/invite/accept/?token=${inviteToken}&keep=1`;

    expect(scrubProtocolUrl(apiUrl)).toBe(
      "https://api.owned.invalid/accounts/organization/invite/accept/?keep=1",
    );
    expect(
      scrubProtocolUrl(
        `GET /accounts/organization/invite/accept/?token=${inviteToken}`,
      ),
    ).toBe("GET /accounts/organization/invite/accept/");
    expect(
      scrubProtocolUrl(
        `/backend/accounts/organization/invite/accept/?token=${inviteToken}`,
      ),
    ).toBe("/backend/accounts/organization/invite/accept/");
    expect(scrubProtocolUrl(`Request failed for ${apiUrl}`)).toBe(
      "[Filtered protocol URL]",
    );

    const crumb = scrubSamlBreadcrumb({
      category: "xhr",
      data: {
        method: "GET",
        url: `https://api.owned.invalid/accounts/organization/invite/accept/?token=${inviteToken}`,
        "http.query": `?token=${inviteToken}`,
      },
    });
    expect(crumb.data.url).toBe(
      "https://api.owned.invalid/accounts/organization/invite/accept/",
    );
    expect(crumb.data["http.query"]).toBe("");
    expect(JSON.stringify(crumb)).not.toContain(inviteToken);

    const span = scrubSamlSpan({
      description: `GET https://api.owned.invalid/accounts/organization/invite/accept/?token=${inviteToken}`,
      data: {
        "http.url": `https://api.owned.invalid/accounts/organization/invite/accept/?token=${inviteToken}`,
        "http.query": `token=${inviteToken}&keep=1`,
      },
    });
    expect(span.description).toBe(
      "GET https://api.owned.invalid/accounts/organization/invite/accept/",
    );
    expect(span.data["http.url"]).toBe(
      "https://api.owned.invalid/accounts/organization/invite/accept/",
    );
    expect(span.data["http.query"]).toBe("keep=1");
    expect(JSON.stringify(span)).not.toContain(inviteToken);

    // Unrelated routes keep ordinary ?token= parameters intact.
    expect(scrubProtocolUrl("/dashboard/settings?token=ordinary")).toBe(
      "/dashboard/settings?token=ordinary",
    );
  });
});
