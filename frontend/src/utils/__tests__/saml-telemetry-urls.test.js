import { describe, expect, it, vi } from "vitest";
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
      urls: [`https://app.owned.invalid/dashboard/develop?aws_link_code=${late}`],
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
      expect(integration.processEvent(dashboardReplay)).toEqual(dashboardReplay);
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
      expect(integration.processEvent({ ...dashboardReplay, segment_id: id })).toBeNull();
    }
  });

  it.each([
    ["/auth/jwt/invitation/accept/id/example", true],
    ["/auth/jwt/invitation/set-password/id/example", false],
    ["/auth/jwt/verify/id/example", true],
    ["/%61uth/jwt/verify/%2f/example", false],
    ["/shared/example", false],
  ])("blocks every segment after visiting %s (at init: %s) until reload", async (path, atInit) => {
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
  });

  it("uses only segment URL checks after login", () => {
    const { href } = window.location;
    const { state } = window.history;
    try {
      window.history.replaceState(null, "", "/auth/jwt/login");
      const integration = samlUrlPrivacyIntegration();
      window.history.replaceState(null, "", "/dashboard");
      noteSentryReplayPath(window.location.pathname);
      expect(integration.processEvent(dashboardReplay)).toEqual(dashboardReplay);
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
  ])("filters console message URL %s with a truncated argument", (url, blocked) => {
    const event = consoleEvent("Redirecting to ...");
    event.data.payload.message = `Redirecting to ${url}`;
    expect(filterReplayRecordingEvent(event)).toEqual(blocked ? null : event);
  });

  it.each([
    [resetUrl, true],
    [dashboard, false],
  ])("filters console argument property name %s", (url, blocked) => {
    const event = consoleEvent({ response: { [url]: 200 } });
    expect(filterReplayRecordingEvent(event)).toEqual(blocked ? null : event);
  });

  it.each(["message", "key"])("enforces the console %s character budget before parsing", (field) => {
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
      expect(filterReplayRecordingEvent(eventFor("/auth/jwt/login".padStart(4096)))).toBeNull();
    } finally {
      vi.unstubAllGlobals();
    }
  });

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
    const event = consoleEvent({ a: { b: { c: { d: { target: resetUrl } } } } });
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
