import { describe, expect, it } from "vitest";
import {
  hasFreeTextQuery,
  hasSeparateApiOrigin,
  isCredentialUrl,
  scrubCredentialPaths,
  scrubProtocolUrl,
  scrubSamlBreadcrumb,
  scrubSamlRecordingEvent,
  scrubSamlTelemetryEvent,
  scrubSamlSpan,
  scrubSamlEnvelopeHeaders,
  samlUrlPrivacyIntegration,
  reduceTelemetryUrl,
  setTelemetryOwnOrigins,
  withoutUserinfo,
} from "../saml-telemetry-urls";
import { needsReplayBlock } from "../replay-block";

// The app and API origins of these fixtures. In the app the page origin
// counts on its own and main.jsx sets the API host; URL fields on any other
// origin keep only that origin, and API URLs keep only allowlisted query
// names.
setTelemetryOwnOrigins({
  api: "https://api.owned.invalid",
  pages: ["https://app.owned.invalid"],
});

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

  // In an event, a URL on another origin than the app's keeps only that
  // origin; the rest of the text is kept.
  const onlyOrigins = (message) =>
    message.replace(/https:\/\/docs\.invalid\S*/g, "https://docs.invalid");

  it.each([
    "Failed to navigate to https://docs.invalid/%67uide/?code=javascript",
    "Failed to navigate to https://docs.invalid/?next=%2Fsaml2_auth%2F&c=ordinary",
    "Cannot navigate to /%73aml2_authentication/complete/?c=ordinary",
    "Cannot navigate to /%53AML2_AUTH/complete/?c=ordinary",
    "Cannot navigate to /%73aml2_auth%2Fcomplete/?keep=ordinary",
  ])("preserves ordinary error diagnostics: %s", (message) => {
    expect(scrubProtocolUrl(message)).toBe(message);
    expect(scrubSamlTelemetryEvent({ message })).toEqual({
      message: onlyOrigins(message),
    });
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
    expect(scrubSamlTelemetryEvent({ message })).toEqual({
      message: onlyOrigins(message),
    });
  });

  it.each([
    [
      `https://other.invalid/auth/jwt/login?saml_code=${late}`,
      "https://other.invalid",
    ],
    [
      `https://other.invalid/auth/jwt/login?%73aml_code=${late}`,
      "https://other.invalid",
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

  it("keeps the template and other values of a parameterized logentry, and only the origin of a URL on another origin", () => {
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
    expect(scrubSamlTelemetryEvent(event)).toEqual({
      logentry: {
        message: "Cannot navigate to %s after %s attempts (%s)",
        params: ["https://docs.invalid", 3, null],
      },
    });
    const own = {
      logentry: {
        message: "Cannot navigate to %s",
        params: ["https://app.owned.invalid/guide/?code=javascript"],
      },
    };
    expect(scrubSamlTelemetryEvent(own)).toEqual(own);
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
          // An app URL in an attribute keeps its path and query.
          "custom.diagnostic":
            "https://app.owned.invalid/guide?code=javascript",
        },
      };
      expect(scrubSamlSpan(span)).toEqual(span);
    },
  );

  it.each([
    [
      "https://user:pass@assets.owned.invalid/p/app.js?token=x#frag",
      "https://assets.owned.invalid",
    ],
    [
      "https://assets.owned.invalid/app.js?build=7",
      "https://assets.owned.invalid",
    ],
    [
      "https://user:pass@app.owned.invalid/static/app.js?token=x#frag",
      "https://app.owned.invalid/static/app.js",
    ],
    ["/static/app.js?token=x#frag", "/static/app.js"],
    [
      "IMG[src=https://user:pass@cdn.owned.invalid/tok/abc/x.png?sig=1].onload",
      "IMG[src=https://cdn.owned.invalid].onload",
    ],
    [
      "IMG[src=https://app.owned.invalid/static/x.png?sig=1].onload",
      "IMG[src=https://app.owned.invalid/static/x.png].onload",
    ],
    [
      "IMG[src=https://user:pass@cdn.owned.invalid/p?token=t#f].onload",
      "IMG[src=https://cdn.owned.invalid].onload",
    ],
    [
      "SCRIPT[src=https://cdn.owned.invalid/tok/abc/app.js?sig=1].onerror",
      "SCRIPT[src=https://cdn.owned.invalid].onerror",
    ],
    [
      "handler at https://cdn.owned.invalid/tok/a.js?sig=1 for DIV#root",
      "handler at https://cdn.owned.invalid for DIV#root",
    ],
    // Text that starts with a word and a colon is text, not one URL.
    [
      "Label: IMG[src=https://cdn.owned.invalid/tok/x.png?sig=1].onload",
      "Label: IMG[src=https://cdn.owned.invalid].onload",
    ],
    [
      "Label: IMG[src=https://user:pass@cdn.owned.invalid/p?token=t#frag].onload",
      "Label: IMG[src=https://cdn.owned.invalid].onload",
    ],
    [
      "IMG[src=//user:pass@cdn.owned.invalid/tok/x.png?sig=1].onload",
      `IMG[src=${window.location.protocol}//cdn.owned.invalid].onload`,
    ],
  ])("reduces the script location %s to %s", (location, reduced) => {
    const span = {
      description: "Main UI thread blocked",
      data: {
        "browser.script.invoker": location,
        "code.filepath": location,
        "code.function": "renderApplication",
      },
    };
    const scrubbed = scrubSamlSpan(span);
    expect(scrubbed.data["browser.script.invoker"]).toBe(reduced);
    expect(scrubbed.data["code.filepath"]).toBe(reduced);
    expect(JSON.stringify(scrubbed)).not.toMatch(
      /user:pass|token=|sig=|#frag|\/tok\//,
    );
  });

  it.each(["BUTTON#save.onclick", "DIV#root.onclick", "Window.setTimeout"])(
    "keeps the script invoker %s that names no URL",
    (invoker) => {
      const span = {
        description: "Main UI thread blocked",
        data: { "browser.script.invoker": invoker },
      };
      expect(scrubSamlSpan(span).data["browser.script.invoker"]).toBe(invoker);
    },
  );

  it("replaces an absolute URL that does not parse", () => {
    expect(reduceTelemetryUrl("https://[unclosed/path?token=x")).toBe(
      "[Filtered protocol URL]",
    );
  });

  it("provides a public event processor for Replay metadata URL lists", () => {
    const integration = samlUrlPrivacyIntegration();
    expect(integration.name).toBe("SamlUrlPrivacy");
    expect(
      integration.processEvent({
        type: "replay_event",
        urls: [initialUrl, lateUrl],
      }).urls,
    ).toEqual([
      "https://app.owned.invalid/auth/jwt/login",
      "/dashboard/develop?keep=1",
    ]);
  });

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
  ])("projects URL fields in recording events given to the function (Meta: defence in depth only)", (input) => {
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

// Synthetic values shaped like an encoded user id and a one-time link value.
const uid = "TVRJek5EVTI";
const token = "c8x-5f2a1b3c4d5e6f7a8b9c0d1e2f3a4b5c";
const app = "https://app.owned.invalid";
const api = "https://api.owned.invalid";

describe("credentials carried in the URL path", () => {
  it.each([
    // Password reset page (auth/jwt/verify/:uuid/:token).
    [
      `${app}/auth/jwt/verify/${uid}/${token}`,
      `${app}/auth/jwt/verify/:uid/:token`,
    ],
    [`/auth/jwt/verify/${uid}/${token}`, "/auth/jwt/verify/:uid/:token"],
    [
      `/auth/jwt/verify/${uid}/${token}/?step=2#form`,
      "/auth/jwt/verify/:uid/:token/?step=2#form",
    ],
    [
      `${app}/AUTH/JWT/Verify/${uid}/${token}`,
      `${app}/AUTH/JWT/Verify/:uid/:token`,
    ],
    [`/auth/jwt/%76erify/${uid}/${token}`, "/auth/jwt/%76erify/:uid/:token"],
    // A route hyphen percent-encoded once or twice.
    [
      `/auth/jwt/invitation/set%2Dpassword/${uid}/${token}`,
      "/auth/jwt/invitation/set%2Dpassword/:uid/:token",
    ],
    [
      `${api}/accounts/password%252dreset-confirm/${uid}/${token}/`,
      `${api}/accounts/password%252dreset-confirm/:uid/:token/`,
    ],
    [
      `${app}/#/auth/jwt/verify/${uid}/${token}`,
      `${app}/#/auth/jwt/verify/:uid/:token`,
    ],
    // Invitation pages.
    [
      `${app}/auth/jwt/invitation/accept/${uid}/${token}?ref=mail`,
      `${app}/auth/jwt/invitation/accept/:uid/:token?ref=mail`,
    ],
    [
      `/auth/jwt/invitation/set-password/${uid}/${token}`,
      "/auth/jwt/invitation/set-password/:uid/:token",
    ],
    // Shared links.
    [`${app}/shared/${token}`, `${app}/shared/:token`],
    [`/shared/${token}/traces/t-1#span`, "/shared/:token/traces/t-1#span"],
    [
      `/auth/jwt/login?returnTo=%2Fshared%2F${token}&keep=1`,
      "/auth/jwt/login?returnTo=%2Fshared%2F:token&keep=1",
    ],
    // API calls those pages make, and the activation link.
    [
      `${api}/accounts/password-reset-confirm/${uid}/${token}/`,
      `${api}/accounts/password-reset-confirm/:uid/:token/`,
    ],
    [
      `POST ${api}/accounts/accept-invitation/${uid}/${token}/`,
      `POST ${api}/accounts/accept-invitation/:uid/:token/`,
    ],
    [
      `${api}/accounts/activate/${uid}/${token}/`,
      `${api}/accounts/activate/:uid/:token/`,
    ],
    [
      `${api}/backend/accounts/activate/${uid}/${token}/`,
      `${api}/backend/accounts/activate/:uid/:token/`,
    ],
    [
      `${api}/tracer/shared/${token}/sidebar/?page=1`,
      `${api}/tracer/shared/:token/sidebar/?page=1`,
    ],
    [
      `${api}/simulate/api/harness/ingress/${token}/v1/chat`,
      `${api}/simulate/api/harness/ingress/:token/v1/chat`,
    ],
    // Together with a removed query credential.
    [
      `/auth/jwt/verify/${uid}/${token}?saml_code=${late}&keep=1`,
      "/auth/jwt/verify/:uid/:token?keep=1",
    ],
    // A URL inside diagnostic text.
    [
      `Cannot navigate to /auth/jwt/verify/${uid}/${token} (blocked)`,
      "Cannot navigate to /auth/jwt/verify/:uid/:token (blocked)",
    ],
  ])("replaces the credential segments in %s", (input, expected) => {
    expect(scrubProtocolUrl(input)).toBe(expected);
    expect(scrubProtocolUrl(expected)).toBe(expected);
  });

  it.each([
    "/auth/jwt/verify",
    "/auth/jwt/verify/",
    "/auth/jwt/verify/one-segment-only",
    "/auth/jwt/verify-email/abc/def",
    "/auth/jwt/invitation/accepted/abc/def",
    "/dashboard/auth/jwt/verify/abc/def",
    "/shared",
    "/shared-views/abc",
    "/dashboard/shared/abc",
    `${app}/src/pages/shared/SharedView.jsx`,
    `${api}/accounts/activate/`,
    `${api}/accounts/organization/members/reactivate/`,
    `${api}/tracer/shared-links/abc/`,
    "Shared with the team: verify/abc/def",
  ])("leaves the similar route %s unchanged", (value) => {
    expect(scrubProtocolUrl(value)).toBe(value);
  });

  it.each([
    "/".repeat(50000),
    `/shared${"/".repeat(50000)}`,
    `/auth/jwt/verify/${"a".repeat(50000)}`,
    "%2F".repeat(50000),
    `${"//".repeat(25000)}x`,
  ])("returns on long input (case %#)", (value) => {
    expect(scrubCredentialPaths(value)).toBe(value);
  });

  it("covers the Sentry event fields that carry the page URL", () => {
    const page = `${app}/auth/jwt/verify/${uid}/${token}`;
    const call = `${api}/accounts/password-reset-confirm/${uid}/${token}/`;
    const event = {
      transaction: `/auth/jwt/verify/${uid}/${token}`,
      request: {
        url: page,
        headers: { Referer: page, "User-Agent": "test" },
      },
      tags: { url: page, browser: "Chrome" },
      breadcrumbs: [
        {
          category: "navigation",
          data: { from: "/auth/jwt/login", to: page },
        },
        { category: "xhr", data: { method: "POST", url: call } },
        { category: "console", message: `Loaded ${page}` },
      ],
      spans: [{ op: "http.client", description: `POST ${call}` }],
      contexts: { trace: { data: { "url.full": page } } },
    };
    const original = JSON.stringify(event);
    const safe = scrubSamlTelemetryEvent(event);
    expect(JSON.stringify(safe)).not.toContain(token);
    expect(JSON.stringify(safe)).not.toContain(uid);
    expect(safe.request.headers["User-Agent"]).toBe("test");
    expect(safe.tags).toEqual({
      url: `${app}/auth/jwt/verify/:uid/:token`,
      browser: "Chrome",
    });
    expect(safe.breadcrumbs[1].data).toEqual({
      method: "POST",
      url: `${api}/accounts/password-reset-confirm/:uid/:token/`,
    });
    expect(JSON.stringify(event)).toBe(original);
  });

  it.each([
    { type: 4, data: { href: `${app}/auth/jwt/verify/${uid}/${token}` } },
    {
      type: 5,
      data: {
        tag: "breadcrumb",
        payload: {
          category: "navigation",
          data: { to: `/auth/jwt/invitation/accept/${uid}/${token}` },
        },
      },
    },
    {
      type: 5,
      data: {
        tag: "performanceSpan",
        payload: {
          op: "resource.xhr",
          description: `${api}/accounts/accept-invitation/${uid}/${token}/`,
          data: { method: "GET" },
        },
      },
    },
  ])("replaces credential paths in recording events given to the function (Meta: defence in depth only)", (input) => {
    const result = scrubSamlRecordingEvent(input);
    expect(JSON.stringify(result)).not.toContain(token);
    expect(JSON.stringify(result)).not.toContain(uid);
    expect(result.type).toBe(input.type);
  });

  it("covers Replay metadata URL lists and sampling headers", () => {
    const page = `${app}/shared/${token}`;
    expect(
      samlUrlPrivacyIntegration().processEvent({
        type: "replay_event",
        urls: [page],
      }).urls,
    ).toEqual([`${app}/shared/:token`]);
    expect(
      scrubSamlEnvelopeHeaders({ trace: { transaction: page } }).trace
        .transaction,
    ).toBe(`${app}/shared/:token`);
  });
});

// Freezes a value and everything reachable from it, so a test fails if the
// projection writes into application objects.
const deepFreeze = (value) => {
  if (value && typeof value === "object" && !Object.isFrozen(value)) {
    Object.freeze(value);
    Object.values(value).forEach(deepFreeze);
  }
  return value;
};
const PLACEHOLDER = "[Filtered nested value]";

describe("nested breadcrumb, span and Replay values", () => {
  const page = `${app}/shared/${token}`;
  const reset = `/auth/jwt/verify/${uid}/${token}`;

  it("covers the values a console breadcrumb keeps in data.arguments", () => {
    // Shape of the SDK console breadcrumb: the message is the joined
    // arguments, and data keeps the arguments themselves.
    const breadcrumb = deepFreeze({
      timestamp: 1,
      category: "console",
      level: "warning",
      message: `Request failed [object Object] ${app}/auth/jwt/login?saml_code=${late}`,
      data: {
        arguments: [
          "Request failed",
          { request: { url: page, history: [reset, "/dashboard"] } },
          [[`${app}/auth/jwt/login?saml_code=${late}`]],
        ],
        logger: "console",
      },
    });
    const safe = scrubSamlBreadcrumb(breadcrumb);
    expect(safe).toEqual({
      timestamp: 1,
      category: "console",
      level: "warning",
      message: "[Filtered protocol URL]",
      data: {
        arguments: [
          "Request failed",
          {
            request: {
              url: `${app}/shared/:token`,
              history: ["/auth/jwt/verify/:uid/:token", "/dashboard"],
            },
          },
          [[`${app}/auth/jwt/login`]],
        ],
        logger: "console",
      },
    });
    for (const value of [token, uid, late]) {
      expect(JSON.stringify(safe)).not.toContain(value);
    }
    expect(scrubSamlBreadcrumb(safe)).toEqual(safe);
  });

  it("covers an Error logged as a console argument", () => {
    const error = new Error(`Cannot load ${page}`);
    const safe = scrubSamlBreadcrumb({
      category: "console",
      level: "error",
      message: `Load failed: Error: Cannot load ${page}`,
      data: { arguments: ["Load failed:", error], logger: "console" },
    });
    expect(safe.message).toBe(
      `Load failed: Error: Cannot load ${app}/shared/:token`,
    );
    const logged = safe.data.arguments[1];
    expect(logged.name).toBe("Error");
    expect(logged.message).toBe(`Cannot load ${app}/shared/:token`);
    expect(String(logged.stack)).not.toContain(token);
    expect(error.message).toBe(`Cannot load ${page}`);
  });

  it("keeps ordinary console arguments as they are", () => {
    const data = deepFreeze({
      arguments: ["Saved", { count: 2, list: [1, "two", null] }],
      logger: "console",
    });
    const result = scrubSamlBreadcrumb({ category: "console", data });
    expect(result.data).toEqual(data);
    expect(result.data.arguments[1]).toBe(data.arguments[1]);
  });

  it("ends on a self-referencing argument", () => {
    const loop = { url: page };
    loop.self = loop;
    const safe = scrubSamlBreadcrumb({
      category: "console",
      data: { arguments: [loop], logger: "console" },
    });
    // The result is finite: it serializes, the URL is projected, and the
    // reference chain ends in the placeholder.
    const text = JSON.stringify(safe);
    expect(text).not.toContain(token);
    expect(text).toContain(PLACEHOLDER);
    expect(loop.url).toBe(page);
  });

  it("replaces values nested past the depth limit", () => {
    let deep = page;
    for (let level = 0; level < 20; level += 1) deep = { next: deep };
    const safe = scrubSamlBreadcrumb({
      category: "console",
      data: { arguments: [deep] },
    });
    const text = JSON.stringify(safe);
    expect(text).not.toContain(token);
    expect(text).toContain(PLACEHOLDER);
  });

  it("replaces entries past the size limit", () => {
    const wide = Array.from({ length: 5000 }, (_, index) =>
      index === 4999 ? page : `entry ${index}`,
    );
    const safe = scrubSamlBreadcrumb({
      category: "console",
      data: { arguments: wide },
    });
    expect(safe.data.arguments.length).toBeLessThanOrEqual(2001);
    expect(safe.data.arguments.at(-1)).toBe(PLACEHOLDER);
    expect(JSON.stringify(safe)).not.toContain(token);
    const numbers = scrubSamlBreadcrumb({
      category: "console",
      data: { arguments: Array.from({ length: 100000 }, (_, index) => index) },
    });
    expect(numbers.data.arguments.length).toBeLessThanOrEqual(2001);
  });

  it("replaces object entries past the size limit, keys included, by one entry", () => {
    const wide = {};
    for (let index = 0; index < 2500; index += 1) {
      wide[index === 2400 ? page : `entry${index}`] = index;
    }
    const safe = scrubSamlBreadcrumb({
      category: "console",
      data: { arguments: [wide] },
    });
    const keys = Object.keys(safe.data.arguments[0]);
    expect(keys.length).toBeLessThanOrEqual(2001);
    expect(keys.at(-1)).toBe(PLACEHOLDER);
    expect(safe.data.arguments[0][PLACEHOLDER]).toBe(PLACEHOLDER);
    expect(keys.filter((key) => key === PLACEHOLDER)).toHaveLength(1);
    expect(JSON.stringify(safe)).not.toContain(token);
    expect(wide[page]).toBe(2400);
  });

  it("replaces credential paths in object keys", () => {
    const data = deepFreeze({
      arguments: [{ [page]: "visited", [reset]: { ok: true }, plain: 1 }],
    });
    const safe = scrubSamlBreadcrumb({ category: "console", data });
    expect(safe.data.arguments[0]).toEqual({
      [`${app}/shared/:token`]: "visited",
      "/auth/jwt/verify/:uid/:token": { ok: true },
      plain: 1,
    });
    expect(JSON.stringify(safe)).not.toContain(token);
    expect(JSON.stringify(safe)).not.toContain(uid);
  });

  it("replaces a value whose getter throws, under a projected key", () => {
    // Not frozen: reading the getter is what the test exercises.
    const logged = { plain: 1 };
    Object.defineProperty(logged, page, {
      enumerable: true,
      get() {
        throw new Error("unavailable");
      },
    });
    const safe = scrubSamlBreadcrumb({
      category: "console",
      data: { arguments: [logged] },
    });
    expect(safe.data.arguments[0]).toEqual({
      plain: 1,
      [`${app}/shared/:token`]: PLACEHOLDER,
    });
    expect(JSON.stringify(safe)).not.toContain(token);
  });

  it.each(["data", "attributes"])(
    "covers the standalone interaction (INP) span in %s",
    (key) => {
      // Field names of the SDK's standalone web-vital span; values synthetic.
      const span = deepFreeze({
        span_id: "a".repeat(16),
        trace_id: "1".repeat(32),
        parent_span_id: "b".repeat(16),
        op: "ui.interaction.click",
        origin: "auto.http.browser.inp",
        description: "body > div#root > button.MuiButton-root",
        start_timestamp: 1,
        timestamp: 1.12,
        exclusive_time: 120,
        measurements: { inp: { value: 120, unit: "millisecond" } },
        [key]: {
          "sentry.origin": "auto.http.browser.inp",
          "sentry.op": "ui.interaction.click",
          "sentry.exclusive_time": 120,
          "sentry.pageload.span_id": "c".repeat(16),
          transaction: reset,
          "url.path": `/shared/${token}`,
          "app.last_link": initialUrl,
          "user_agent.original": "Mozilla/5.0",
        },
      });
      const expected = {
        ...span,
        [key]: {
          ...span[key],
          transaction: "/auth/jwt/verify/:uid/:token",
          "url.path": "/shared/:token",
          "app.last_link": "https://app.owned.invalid/auth/jwt/login",
        },
      };
      expect(scrubSamlSpan(span)).toEqual(expected);
      expect(
        scrubSamlTelemetryEvent({ type: "transaction", spans: [span] }).spans,
      ).toEqual([expected]);
      expect(scrubSamlSpan(expected)).toEqual(expected);
    },
  );

  it("covers nested context values", () => {
    const event = deepFreeze({
      contexts: {
        trace: {
          op: "pageload",
          data: { transaction: reset, "sentry.op": "pageload" },
        },
        app: { links: [{ href: page }] },
      },
    });
    const safe = scrubSamlTelemetryEvent(event);
    expect(safe.contexts).toEqual({
      trace: {
        op: "pageload",
        data: {
          transaction: "/auth/jwt/verify/:uid/:token",
          "sentry.op": "pageload",
        },
      },
      app: { links: [{ href: `${app}/shared/:token` }] },
    });
  });

  it("covers exception frame file names", () => {
    const frames = [
      {
        filename: page,
        abs_path: page,
        function: "onload",
        lineno: 3,
        colno: 9,
        in_app: true,
      },
      {
        filename: `${app}/assets/index-abc.js`,
        abs_path: `${app}/assets/index-abc.js`,
        function: "render",
      },
      { function: "?" },
    ];
    const event = deepFreeze({
      exception: {
        values: [
          {
            type: "TypeError",
            value: "x is undefined",
            stacktrace: { frames },
          },
        ],
      },
    });
    const safe = scrubSamlTelemetryEvent(event);
    expect(safe.exception.values[0].stacktrace.frames).toEqual([
      {
        ...frames[0],
        filename: `${app}/shared/:token`,
        abs_path: `${app}/shared/:token`,
      },
      frames[1],
      frames[2],
    ]);
    expect(
      Object.keys(safe.exception.values[0].stacktrace.frames[2]),
    ).toEqual(["function"]);
    expect(JSON.stringify(safe)).not.toContain(token);
  });

  // The DOM and Meta cases below check defence-in-depth branches only: in
  // production the replay library passes only custom (type 5) events to
  // beforeAddRecordingEvent. Elements that show credential links are blocked
  // (replay-block.test.jsx), and replay is kept off credential pages
  // (replay-route-guard.test.jsx). rrweb records an anchor's href in
  // absolute form.
  const loginHref = `${app}/auth/jwt/login?returnTo=%2Fshared%2F${token}`;
  const loginSafe = `${app}/auth/jwt/login?returnTo=%2Fshared%2F:token`;

  it("defence in depth: projects a link href in a full snapshot given to the function", () => {
    const docs = {
      type: 2,
      tagName: "a",
      attributes: { href: `${app}/docs` },
      id: 7,
      childNodes: [],
    };
    const doctype = {
      type: 1,
      name: "html",
      publicId: "",
      systemId: "",
      id: 2,
    };
    const snapshot = deepFreeze({
      type: 2,
      timestamp: 1,
      data: {
        node: {
          type: 0,
          id: 1,
          childNodes: [
            doctype,
            {
              type: 2,
              tagName: "html",
              attributes: { lang: "en" },
              id: 3,
              childNodes: [
                {
                  type: 2,
                  tagName: "body",
                  attributes: {},
                  id: 4,
                  childNodes: [
                    {
                      type: 2,
                      tagName: "a",
                      attributes: {
                        href: loginHref,
                        class: "MuiTypography-root",
                      },
                      id: 5,
                      childNodes: [{ type: 3, textContent: "*** **", id: 6 }],
                    },
                    docs,
                  ],
                },
              ],
            },
          ],
        },
        initialOffset: { left: 0, top: 0 },
      },
    });
    const safe = scrubSamlRecordingEvent(snapshot);
    expect(JSON.stringify(safe)).not.toContain(token);
    const body = safe.data.node.childNodes[1].childNodes[0];
    expect(body.childNodes[0].attributes).toEqual({
      href: loginSafe,
      class: "MuiTypography-root",
    });
    expect(body.childNodes[0].childNodes).toEqual([
      { type: 3, textContent: "*** **", id: 6 },
    ]);
    expect(body.childNodes[1]).toBe(docs);
    expect(safe.data.node.childNodes[0]).toBe(doctype);
    expect(safe.data.initialOffset).toBe(snapshot.data.initialOffset);
    expect(scrubSamlRecordingEvent(safe)).toBe(safe);
  });

  it("defence in depth: projects link attributes in a DOM mutation given to the function", () => {
    const mutation = deepFreeze({
      type: 3,
      timestamp: 2,
      data: {
        source: 0,
        texts: [],
        removes: [],
        attributes: [
          { id: 5, attributes: { href: loginHref, style: { color: "red" } } },
        ],
        adds: [
          {
            parentId: 4,
            nextId: null,
            node: {
              type: 2,
              tagName: "a",
              attributes: { href: loginHref },
              id: 8,
              childNodes: [],
            },
          },
        ],
      },
    });
    const safe = scrubSamlRecordingEvent(mutation);
    expect(safe.data.attributes[0].attributes).toEqual({
      href: loginSafe,
      style: { color: "red" },
    });
    expect(safe.data.adds[0].node.attributes).toEqual({ href: loginSafe });
    expect(JSON.stringify(safe)).not.toContain(token);
  });

  it("defence in depth: projects the shared-link page in a Meta event given to the function", () => {
    expect(
      scrubSamlRecordingEvent({
        type: 4,
        timestamp: 0,
        data: { href: page, width: 1280, height: 720 },
      }),
    ).toEqual({
      type: 4,
      timestamp: 0,
      data: { href: `${app}/shared/:token`, width: 1280, height: 720 },
    });
  });

  it.each([
    `${app}/auth/jwt/login?returnTo=%2Fshared%2F${token}`,
    `${app}/auth/jwt/login?returnTo=https%3A%2F%2Fapp.owned.invalid%2Fshared%2F${token}&keep=1`,
    `${app}/auth/jwt/login?next=%2525252Fshared%2525252F${token}`,
    `${app}/auth/jwt/login#redirect=https%3A%2F%2Fapp.owned.invalid%2Fshared%2F${token}`,
  ])(
    "defence in depth: drops the query and fragment of a Meta href given to the function (%s)",
    (href) => {
      const meta = deepFreeze({
        type: 4,
        timestamp: 0,
        data: { href, width: 1280, height: 720 },
      });
      expect(scrubSamlRecordingEvent(meta)).toEqual({
        type: 4,
        timestamp: 0,
        data: { href: `${app}/auth/jwt/login`, width: 1280, height: 720 },
      });
    },
  );

  it("covers values the logger passes in event.extra", () => {
    // Shape of logger.error(message, data, context) without an Error.
    const event = deepFreeze({
      message: "Request failed",
      level: "error",
      tags: { level: "error", source: "logger" },
      extra: {
        data: { url: page, history: [reset, "/dashboard"] },
        returnPath: `${app}/auth/jwt/login?saml_code=${late}`,
        attempt: 2,
      },
    });
    const safe = scrubSamlTelemetryEvent(event);
    expect(safe.extra).toEqual({
      data: {
        url: `${app}/shared/:token`,
        history: ["/auth/jwt/verify/:uid/:token", "/dashboard"],
      },
      returnPath: `${app}/auth/jwt/login`,
      attempt: 2,
    });
    for (const value of [token, uid, late]) {
      expect(JSON.stringify(safe)).not.toContain(value);
    }
    const ordinary = { extra: { attempt: 2, note: "ordinary" } };
    expect(scrubSamlTelemetryEvent(ordinary).extra).toBe(ordinary.extra);
  });

  it("returns ordinary Replay DOM events as the same object", () => {
    const events = [
      {
        type: 3,
        timestamp: 3,
        data: {
          source: 0,
          texts: [{ id: 6, value: "*** **" }],
          attributes: [{ id: 5, attributes: { href: `${app}/docs` } }],
          removes: [],
          adds: [],
        },
      },
      { type: 3, timestamp: 4, data: { source: 1, positions: [] } },
    ];
    for (const event of events) {
      expect(scrubSamlRecordingEvent(event)).toBe(event);
    }
  });
});

describe("sign-in token parameters in the query or fragment", () => {
  // Synthetic value; SSO and OAuth landings carry it in the page URL.
  const signInToken = "sgn-7d41c0e9b2";
  const landings = [
    "sso_token",
    "access_token",
    "refresh_token",
    "id_token",
    "onboarding_token",
    "onboarding_gcp_token",
    // Any onboarding_* name.
    "onboarding_azure_token",
    "saml_code",
    "oauth_code",
  ].flatMap((name) => [
    [
      name,
      "query",
      `${app}/auth/jwt/login?${name}=${signInToken}&next=%2Fdashboard`,
    ],
    [
      name,
      "fragment",
      `${app}/auth/jwt/login#${name}=${signInToken}&token_type=bearer`,
    ],
  ]);

  it.each(landings)(
    "%s in the %s: no emitted event field keeps the token",
    (_name, where, url) => {
      const event = deepFreeze({
        message: `Cannot load ${url}`,
        transaction: url,
        request: { url, headers: { Referer: url, "User-Agent": "test" } },
        tags: { url },
        breadcrumbs: [
          { category: "navigation", data: { from: "/dashboard", to: url } },
          {
            category: "console",
            message: `Opened ${url}`,
            data: { arguments: ["Opened", { url }], logger: "console" },
          },
        ],
        contexts: { trace: { data: { "url.full": url } } },
        extra: { data: { url }, attempt: 1 },
        urls: [url],
      });
      const safe = scrubSamlTelemetryEvent(event);
      expect(JSON.stringify(safe)).not.toContain(signInToken);
      expect(safe.request.url).toBe(
        where === "query"
          ? `${app}/auth/jwt/login?next=%2Fdashboard`
          : `${app}/auth/jwt/login`,
      );
      expect(safe.request.headers["User-Agent"]).toBe("test");
      expect(safe.extra.attempt).toBe(1);
    },
  );

  it.each(landings)(
    "%s in the %s: no Replay recording payload keeps the token",
    (_name, _where, url) => {
      const recording = [
        {
          type: 4,
          timestamp: 0,
          data: { href: url, width: 1280, height: 720 },
        },
        {
          type: 5,
          timestamp: 1,
          data: {
            tag: "breadcrumb",
            payload: {
              category: "navigation",
              data: { from: "/dashboard", to: url },
            },
          },
        },
        {
          type: 5,
          timestamp: 2,
          data: {
            tag: "performanceSpan",
            payload: {
              op: "navigation.push",
              description: url,
              data: { previous: "/dashboard" },
            },
          },
        },
      ];
      const safe = recording.map(scrubSamlRecordingEvent);
      expect(JSON.stringify(safe)).not.toContain(signInToken);
      // The Meta href keeps only the page path.
      expect(safe[0].data.href).toBe(`${app}/auth/jwt/login`);
      const replayEvent = samlUrlPrivacyIntegration().processEvent({
        type: "replay_event",
        request: { url },
        urls: [url],
      });
      expect(JSON.stringify(replayEvent)).not.toContain(signInToken);
    },
  );

  it.each([
    [
      `/auth/jwt/login?onboarding_token=${signInToken}&keep=1`,
      "/auth/jwt/login?keep=1",
    ],
    [
      `/auth/jwt/login?keep=1#id_token=${signInToken}`,
      "/auth/jwt/login?keep=1",
    ],
    [
      `${api}/saml2_auth/complete/?token=${signInToken}&keep=1`,
      `${api}/saml2_auth/complete/?keep=1`,
    ],
    [
      `Failed to navigate to /dashboard?%6Fnboarding_token=${signInToken}`,
      "[Filtered protocol URL]",
    ],
  ])("removes the token from %s", (input, expected) => {
    expect(scrubProtocolUrl(input)).toBe(expected);
    expect(scrubProtocolUrl(expected)).toBe(expected);
  });

  it.each([
    [
      `/sos?access=${signInToken}&refresh=${signInToken}&keep=1`,
      "/sos?keep=1",
    ],
    [`${app}/SOS/#access=${signInToken}`, `${app}/SOS/`],
    [`Cannot navigate to /sos?refresh=${signInToken}`, "[Filtered protocol URL]"],
  ])("removes the support sign-in tokens from %s", (input, expected) => {
    expect(scrubProtocolUrl(input)).toBe(expected);
    expect(scrubProtocolUrl(expected)).toBe(expected);
  });

  it.each([
    // The MCP authorization page and the endpoint that redirects to it.
    [
      `${app}/mcp/authorize?request_id=${signInToken}&client_id=app&state=${signInToken}`,
      `${app}/mcp/authorize?client_id=app`,
    ],
    [`/mcp/oauth/authorize/?code=${signInToken}`, "/mcp/oauth/authorize/"],
    // The Slack and MCP connector callbacks.
    [
      `${api}/integrations/slack/callback/?code=${signInToken}&state=${signInToken}`,
      `${api}/integrations/slack/callback/`,
    ],
    [
      `${api}/falcon-ai/mcp-connectors/c-1/oauth/callback/?code=${signInToken}&keep=1`,
      `${api}/falcon-ai/mcp-connectors/c-1/oauth/callback/?keep=1`,
    ],
    // Marketplace sign-up, and any onboarding_* name.
    [
      `/auth/jwt/register?onboarding_gcp_token=${signInToken}`,
      "/auth/jwt/register",
    ],
    [
      `/auth/jwt/register?ONBOARDING_AZURE_TOKEN=${signInToken}&plan=pro`,
      "/auth/jwt/register?plan=pro",
    ],
    // OAuth sign-in landing without auth=saml.
    [
      `/dashboard/develop?sso_token=${signInToken}&is_new_user=false`,
      "/dashboard/develop",
    ],
  ])("removes the route or landing tokens from %s", (input, expected) => {
    expect(scrubProtocolUrl(input)).toBe(expected);
    expect(scrubProtocolUrl(expected)).toBe(expected);
  });

  it.each([
    [
      "the support sign-in page",
      `/sos?access=${signInToken}&refresh=${signInToken}`,
      "/sos",
    ],
    [
      "the marketplace sign-up",
      `/auth/jwt/register?onboarding_token=${signInToken}`,
      "/auth/jwt/register",
    ],
    [
      "the GCP marketplace sign-up",
      `/auth/jwt/register?onboarding_gcp_token=${signInToken}`,
      "/auth/jwt/register",
    ],
    [
      "the OAuth sign-in landing",
      `/dashboard/develop?sso_token=${signInToken}&is_new_user=true`,
      "/dashboard/develop",
    ],
    [
      "the MCP authorization page",
      `/mcp/authorize?request_id=${signInToken}`,
      "/mcp/authorize",
    ],
  ])(
    "navigation breadcrumbs leaving or entering %s keep no token",
    (_page, url, safeUrl) => {
      // Shape of the SDK's history breadcrumb: same-origin path and query.
      const leaving = scrubSamlBreadcrumb({
        category: "navigation",
        data: { from: url, to: "/dashboard/develop" },
      });
      const entering = scrubSamlBreadcrumb({
        category: "navigation",
        data: { from: "/auth/jwt/login", to: url },
      });
      expect(leaving.data).toEqual({ from: safeUrl, to: "/dashboard/develop" });
      expect(entering.data).toEqual({ from: "/auth/jwt/login", to: safeUrl });
      // The same breadcrumbs as they ride on an error event.
      const event = scrubSamlTelemetryEvent({
        breadcrumbs: [
          { category: "navigation", data: { from: url, to: "/x" } },
        ],
      });
      expect(JSON.stringify([leaving, entering, event])).not.toContain(
        signInToken,
      );
    },
  );

  it("removes the support sign-in tokens from breadcrumbs, the request URL and Replay payloads", () => {
    const url = `${app}/sos?access=${signInToken}&refresh=${signInToken}`;
    const event = deepFreeze({
      request: { url },
      breadcrumbs: [
        { category: "navigation", data: { from: "/auth/jwt/login", to: url } },
      ],
    });
    const safe = scrubSamlTelemetryEvent(event);
    expect(safe.request.url).toBe(`${app}/sos`);
    expect(safe.breadcrumbs[0].data.to).toBe(`${app}/sos`);
    const payload = scrubSamlRecordingEvent({
      type: 5,
      timestamp: 1,
      data: {
        tag: "breadcrumb",
        payload: { category: "navigation", data: { to: url } },
      },
    });
    expect(JSON.stringify([safe, payload])).not.toContain(signInToken);
  });

  it.each([
    "/dashboard/settings?access=admin&refresh=30",
    "/sos/help?access=admin",
    "/dashboard/develop?token=usage",
    "/dashboard/develop?code=python",
    "/dashboard/gateway/logs?request_id=req-1",
    "/dashboard/settings/callback?code=python&state=open",
  ])(
    "keeps the ordinary parameter in %s",
    (value) => {
      expect(scrubProtocolUrl(value)).toBe(value);
    },
  );

  it("a credential URL the path patterns do not rewrite keeps only its path, in every field and the final Replay request URL", () => {
    // A shared-link page in a return parameter encoded four times: the path
    // patterns do not rewrite it, the classifier follows it, so the field
    // scrub keeps only the path, as the page URL scrub does.
    const url = `${app}/auth/jwt/login?next=%2525252Fshared%2525252F${token}`;
    expect(scrubProtocolUrl(url)).toBe(`${app}/auth/jwt/login`);
    expect(
      scrubSamlBreadcrumb({ category: "navigation", data: { to: url } }).data,
    ).toEqual({ to: `${app}/auth/jwt/login` });
    const replayEvent = samlUrlPrivacyIntegration().processEvent({
      type: "replay_event",
      request: { url, headers: { Referer: url } },
      urls: [url, `${app}/dashboard/develop?tab=traces`],
    });
    expect(replayEvent).toEqual({
      type: "replay_event",
      request: {
        url: `${app}/auth/jwt/login`,
        headers: { Referer: `${app}/auth/jwt/login` },
      },
      urls: [`${app}/auth/jwt/login`, `${app}/dashboard/develop?tab=traces`],
    });
  });
});

describe("MCP authorization requests under an API path prefix, and return links", () => {
  // Synthetic request id and state. HOST_API can carry a path prefix; the
  // consent page (OAuthConsent.jsx) calls approve-info with ?request_id= in
  // the SDK flow and the authorize endpoint with &state= in the legacy flow.
  const requestId = "mcp-req-4be1f7a09c";
  const state = "mcp-state-0d93ab27";
  const clientRedirect = encodeURIComponent("https://client.example.test/cb");
  // An encoded URL in a kept query value keeps only its origin.
  const clientOrigin = encodeURIComponent("https://client.example.test");
  const legacyQuery = `client_id=app&redirect_uri=${clientRedirect}&response_type=code&scope=&state=${state}`;
  const hostApis = [`${api}/api`, `${api}/backend/v1`];
  // [name, API path prefix, request URL, the URL on the API host (only
  // API_QUERY_KEYS kept), the page-scoped scrub alone (a relative request,
  // whose encoded URL values keep only their origin)].
  const calls = hostApis.flatMap((hostApi) => [
    [
      "approve-info",
      hostApi,
      `${hostApi}/mcp/oauth/approve-info/?request_id=${requestId}&lang=en`,
      `${hostApi}/mcp/oauth/approve-info/?lang=en`,
      `${hostApi}/mcp/oauth/approve-info/?lang=en`,
    ],
    [
      "legacy authorize",
      hostApi,
      `${hostApi}/mcp/oauth/authorize/?${legacyQuery}`,
      `${hostApi}/mcp/oauth/authorize/`,
      `${hostApi}/mcp/oauth/authorize/?client_id=app&redirect_uri=${clientOrigin}&response_type=code&scope=`,
    ],
  ]);
  const secrets = [requestId, state];

  it.each(calls)(
    "the %s call under %s: xhr and fetch breadcrumbs keep no request value",
    (_name, _hostApi, url, safeUrl) => {
      // Shape of the SDK's xhr and fetch breadcrumbs.
      for (const category of ["xhr", "fetch"]) {
        const breadcrumb = deepFreeze({
          type: "http",
          category,
          data: { method: "GET", url, status_code: 200 },
        });
        const safe = scrubSamlBreadcrumb(breadcrumb);
        expect(safe.data).toEqual({
          method: "GET",
          url: safeUrl,
          status_code: 200,
        });
        const event = scrubSamlTelemetryEvent({ breadcrumbs: [breadcrumb] });
        for (const value of secrets) {
          expect(JSON.stringify([safe, event])).not.toContain(value);
        }
      }
    },
  );

  it.each(
    calls.flatMap((call) => [
      [...call, "data"],
      [...call, "attributes"],
    ]),
  )(
    "the %s call under %s: the http.client span keeps no request value (%s, %s, %s, in %s)",
    (_name, _hostApi, url, safeUrl, pageSafeUrl, key) => {
      const parsed = new URL(url);
      const safeQuery = new URL(safeUrl).search;
      // Attributes of the xhr span (@sentry/browser 9.28.1
      // tracing/request.js:274-283); values synthetic.
      const xhrSpan = deepFreeze({
        op: "http.client",
        description: `GET ${url.split("?")[0]}`,
        [key]: {
          url,
          type: "xhr",
          "http.method": "GET",
          "http.url": url,
          "server.address": parsed.host,
          "sentry.origin": "auto.http.browser",
          "sentry.op": "http.client",
          "http.query": parsed.search,
        },
      });
      expect(scrubSamlSpan(xhrSpan)[key]).toEqual({
        ...xhrSpan[key],
        url: safeUrl,
        "http.url": safeUrl,
        "http.query": safeQuery,
      });
      // A fetch span for a relative URL: no http.url (core fetch.js:243-253),
      // only the request path in url. A relative request goes to the page
      // origin, so only the page-scoped scrub applies.
      const relative = `${parsed.pathname}${parsed.search}`;
      const fetchSpan = deepFreeze({
        op: "http.client",
        [key]: {
          url: relative,
          type: "fetch",
          "http.method": "GET",
          "http.query": parsed.search,
        },
      });
      expect(scrubSamlSpan(fetchSpan)[key]["http.query"]).toBe(
        new URL(pageSafeUrl).search,
      );
      // OpenTelemetry-style names (core url.js:142-150).
      const otelSpan = deepFreeze({
        op: "http.client",
        [key]: {
          "url.full": url,
          "url.path": parsed.pathname,
          "url.query": parsed.search,
        },
      });
      expect(scrubSamlSpan(otelSpan)[key]).toEqual({
        "url.full": safeUrl,
        "url.path": parsed.pathname,
        "url.query": safeQuery,
      });
      // The same spans in a transaction event and a Replay recording event.
      const event = scrubSamlTelemetryEvent({
        type: "transaction",
        spans: [xhrSpan, fetchSpan, otelSpan],
        contexts: { trace: { data: xhrSpan[key] } },
      });
      const recording = scrubSamlRecordingEvent({
        type: 5,
        data: {
          tag: "performanceSpan",
          payload: {
            op: "resource.xhr",
            description: url,
            data: xhrSpan[key],
          },
        },
      });
      for (const value of secrets) {
        expect(JSON.stringify([event, recording])).not.toContain(value);
      }
    },
  );

  it("drops a page-scoped name from a query attribute without a request URL beside it", () => {
    const span = deepFreeze({
      op: "http.client",
      data: { "http.query": `?request_id=${requestId}` },
    });
    expect(scrubSamlSpan(span).data["http.query"]).toBe(
      "[Filtered protocol URL]",
    );
  });

  it("keeps the query attributes of an ordinary API request as the same object", () => {
    const data = deepFreeze({
      url: `${api}/api/tracer/gateway/logs/?page=2&page_size=20`,
      "http.url": `${api}/api/tracer/gateway/logs/?page=2&page_size=20`,
      "http.query": "?page=2&page_size=20",
      "http.fragment": "",
    });
    const span = { op: "http.client", data };
    expect(scrubSamlSpan(span).data).toBe(data);
  });

  it("keeps only allowlisted query names, and no fragment, on an API request", () => {
    const url = `${api}/api/tracer/gateway/logs/?request_id=req-1&page=2&cursor=c-77#row-3`;
    const kept = `${api}/api/tracer/gateway/logs/?page=2`;
    const span = scrubSamlSpan(
      deepFreeze({
        op: "http.client",
        description: `GET ${url}`,
        data: {
          url,
          "http.url": url,
          "http.query": "?request_id=req-1&page=2&cursor=c-77",
          "http.fragment": "#row-3",
        },
      }),
    );
    expect(span.description).toBe(`GET ${kept}`);
    expect(span.data).toEqual({
      url: kept,
      "http.url": kept,
      "http.query": "?page=2",
      "http.fragment": "",
    });
    expect(
      scrubSamlBreadcrumb({ category: "fetch", data: { url } }).data.url,
    ).toBe(kept);
  });

  // The sign-in link AuthGuard builds for a signed-out visitor of the
  // consent page (auth-guard.jsx:100-109), and the same return value encoded
  // once more.
  const consentPages = [
    ["SDK flow", `/mcp/authorize?request_id=${requestId}&client_id=app`],
    ["legacy flow", `/mcp/authorize?${legacyQuery}`],
  ];
  const loginLinks = consentPages.flatMap(([flow, page]) => [
    [
      flow,
      "encoded once",
      page,
      `/auth/jwt/login?${new URLSearchParams({ returnTo: page })}`,
    ],
    [
      flow,
      "encoded twice",
      page,
      `/auth/jwt/login?returnTo=${encodeURIComponent(encodeURIComponent(page))}`,
    ],
  ]);

  it.each(loginLinks)(
    "the AuthGuard sign-in link (%s, %s): the navigation breadcrumb keeps no request value",
    (_flow, _encoding, page, login) => {
      // Shape of the SDK's history breadcrumb (same-origin path and query).
      const breadcrumb = deepFreeze({
        category: "navigation",
        data: { from: page, to: login },
      });
      const safe = scrubSamlBreadcrumb(breadcrumb);
      expect(safe.data.to).toBe("/auth/jwt/login");
      expect(scrubSamlBreadcrumb(safe)).toEqual(safe);
      for (const value of secrets) {
        expect(JSON.stringify(safe)).not.toContain(value);
      }
    },
  );

  it.each(loginLinks)(
    "the AuthGuard sign-in link (%s, %s): no event field keeps the request value",
    (_flow, _encoding, page, login) => {
      const url = `${app}${login}`;
      const event = deepFreeze({
        message: `Cannot navigate to ${url}`,
        transaction: login,
        request: { url, headers: { Referer: url } },
        breadcrumbs: [
          { category: "navigation", data: { from: page, to: login } },
          {
            category: "console",
            message: `Redirecting to ${login}`,
            data: { arguments: ["Redirecting to", login], logger: "console" },
          },
        ],
        extra: { returnLink: url },
        urls: [url],
      });
      const safe = scrubSamlTelemetryEvent(event);
      expect(safe.request.url).toBe(`${app}/auth/jwt/login`);
      expect(safe.request.headers.Referer).toBe(`${app}/auth/jwt/login`);
      expect(safe.breadcrumbs[0].data.to).toBe("/auth/jwt/login");
      for (const value of secrets) {
        expect(JSON.stringify(safe)).not.toContain(value);
      }
    },
  );

  it.each(loginLinks)(
    "the AuthGuard sign-in link (%s, %s): no Replay payload keeps the request value",
    (_flow, _encoding, page, login) => {
      const url = `${app}${login}`;
      const recording = [
        {
          type: 5,
          timestamp: 1,
          data: {
            tag: "breadcrumb",
            payload: {
              category: "navigation",
              data: { from: page, to: login },
            },
          },
        },
        {
          type: 5,
          timestamp: 2,
          data: {
            tag: "performanceSpan",
            payload: {
              op: "navigation.push",
              description: login,
              data: { previous: page },
            },
          },
        },
        {
          type: 4,
          timestamp: 0,
          data: { href: url, width: 1280, height: 720 },
        },
      ].map((event) => scrubSamlRecordingEvent(deepFreeze(event)));
      expect(recording[0].data.payload.data.to).toBe("/auth/jwt/login");
      expect(recording[1].data.payload.description).toBe("/auth/jwt/login");
      const replayEvent = samlUrlPrivacyIntegration().processEvent({
        type: "replay_event",
        request: { url },
        urls: [url],
      });
      for (const value of secrets) {
        expect(JSON.stringify([recording, replayEvent])).not.toContain(value);
      }
    },
  );

  it.each([
    ["continue", `/mcp/authorize?request_id=${requestId}`],
    ["redirect_uri", `/mcp/authorize?${legacyQuery}`],
  ])("follows the %s return parameter as well", (name, page) => {
    const login = `/auth/jwt/login?${name}=${encodeURIComponent(page)}&keep=1`;
    expect(scrubProtocolUrl(login)).toBe("/auth/jwt/login");
    const ordinary = `/auth/jwt/login?${name}=%2Fdashboard&keep=1`;
    expect(scrubProtocolUrl(ordinary)).toBe(ordinary);
  });
});

describe("the GitHub App install return to the integrations page", () => {
  // Synthetic values. github_install_callback (integrations/views/github.py)
  // returns them in the query; IntegrationsList.jsx then replaces the address
  // with the bare path (navigate(location.pathname, { replace: true })).
  const code = "gh-code-5a7c19e3";
  const state = "gh-state-81d0b6f4";
  const path = "/dashboard/settings/integrations";
  const landing = `${path}?github=complete&state=${state}&setup_action=install&code=${code}&installation_id=42`;
  const kept = `${path}?github=complete&setup_action=install&installation_id=42`;
  const page = `${app}${landing}`;
  const secrets = [code, state];

  it("removes code and state and keeps github, setup_action and installation_id", () => {
    expect(scrubProtocolUrl(landing)).toBe(kept);
    expect(scrubProtocolUrl(page)).toBe(`${app}${kept}`);
    expect(isCredentialUrl(landing)).toBe(true);
    expect(isCredentialUrl(kept)).toBe(false);
    expect(isCredentialUrl(path)).toBe(false);
  });

  it("the request URL and the cleanup navigation breadcrumb keep neither value", () => {
    const cleanup = deepFreeze({
      category: "navigation",
      data: { from: landing, to: path },
    });
    expect(scrubSamlBreadcrumb(cleanup).data).toEqual({ from: kept, to: path });
    const event = deepFreeze({
      request: { url: page, headers: { Referer: page } },
      breadcrumbs: [cleanup],
      urls: [page],
    });
    const safe = scrubSamlTelemetryEvent(event);
    expect(safe.request.url).toBe(`${app}${kept}`);
    expect(safe.request.headers.Referer).toBe(`${app}${kept}`);
    expect(safe.breadcrumbs[0].data.from).toBe(kept);
    for (const value of secrets) {
      expect(JSON.stringify(safe)).not.toContain(value);
    }
  });

  it("no Replay payload keeps either value", () => {
    const recording = [
      {
        type: 4,
        timestamp: 0,
        data: { href: page, width: 1280, height: 720 },
      },
      {
        type: 5,
        timestamp: 1,
        data: {
          tag: "breadcrumb",
          payload: {
            category: "navigation",
            data: { from: landing, to: path },
          },
        },
      },
      {
        type: 5,
        timestamp: 2,
        data: {
          tag: "performanceSpan",
          payload: { op: "navigation.navigate", description: page },
        },
      },
    ].map((event) => scrubSamlRecordingEvent(deepFreeze(event)));
    expect(recording[0].data.href).toBe(`${app}${path}`);
    expect(recording[1].data.payload.data.from).toBe(kept);
    expect(recording[2].data.payload.description).toBe(`${app}${kept}`);
    const replayEvent = samlUrlPrivacyIntegration().processEvent({
      type: "replay_event",
      request: { url: page },
      urls: [page],
    });
    for (const value of secrets) {
      expect(JSON.stringify([recording, replayEvent])).not.toContain(value);
    }
  });

  it("keeps code and state on other settings pages", () => {
    const other = "/dashboard/settings/callback?code=python&state=open";
    expect(scrubProtocolUrl(other)).toBe(other);
    const detail = `${path}/c-1?code=python&state=open`;
    expect(scrubProtocolUrl(detail)).toBe(detail);
  });
});

describe("signed storage URLs", () => {
  // Synthetic signatures in the shape of S3 and GCS presigned URLs and of an
  // Azure SAS URL.
  const s3Signature = "5d2f0c9a7b31e8f4";
  const gcsSignature = "9e4b7a1c0d2f6e83";
  const sasSignature = "c0ffee5a5b1d2e3f";
  const s3Object = "https://bucket-a.s3.amazonaws.com/uploads/cat.png";
  const s3Url = `${s3Object}?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=key-id%2F20261206%2Fus-east-1%2Fs3%2Faws4_request&X-Amz-Date=20261206T000000Z&X-Amz-Expires=900&X-Amz-SignedHeaders=host&X-Amz-Signature=${s3Signature}`;
  const gcsObject = "https://storage.googleapis.com/bucket-b/uploads/cat.png";
  const gcsUrl = `${gcsObject}?X-Goog-Algorithm=GOOG4-RSA-SHA256&X-Goog-Credential=reader%40project.iam.gserviceaccount.com%2F20261206%2Fauto%2Fstorage%2Fgoog4_request&X-Goog-Date=20261206T000000Z&X-Goog-Expires=900&X-Goog-SignedHeaders=host&X-Goog-Signature=${gcsSignature}`;
  const sasObject = "https://account.blob.core.windows.net/media/cat.png";
  const sasUrl = `${sasObject}?sv=2022-11-02&se=2026-12-07T00%3A00%3A00Z&sp=r&sig=${sasSignature}`;
  const signatures = [s3Signature, gcsSignature, sasSignature];

  // A resource timing entry as Replay 9.28.1 records it
  // (createPerformanceSpans: description is the entry name).
  const resourceSpan = (description, op = "resource.img") =>
    deepFreeze({
      type: 5,
      timestamp: 1,
      data: {
        tag: "performanceSpan",
        payload: { op, description, startTimestamp: 1, endTimestamp: 2 },
      },
    });

  it.each([
    ["S3", s3Url, s3Object],
    ["GCS", gcsUrl, gcsObject],
    ["Azure SAS", sasUrl, sasObject],
  ])(
    "a %s image in Replay resource timing is sent as its origin only",
    (_name, url, object) => {
      const safe = scrubSamlRecordingEvent(resourceSpan(url));
      expect(safe.data.payload).toEqual({
        op: "resource.img",
        description: new URL(object).origin,
        startTimestamp: 1,
        endTimestamp: 2,
      });
      for (const value of signatures) {
        expect(JSON.stringify(safe)).not.toContain(value);
      }
    },
  );

  it("keeps only the origin of any resource from another origin", () => {
    const script = "https://cdn.example.test/lib.js?v=3#main";
    const event = resourceSpan(script, "resource.script");
    expect(scrubSamlRecordingEvent(event).data.payload.description).toBe(
      "https://cdn.example.test",
    );
  });

  it("drops the query and fragment of a same-origin asset", () => {
    const asset = `${window.location.origin}/assets/logo.png`;
    const event = resourceSpan(`${asset}?v=3#icon`, "resource.link");
    expect(scrubSamlRecordingEvent(event).data.payload.description).toBe(
      asset,
    );
    const unchanged = resourceSpan(asset, "resource.link");
    expect(scrubSamlRecordingEvent(unchanged).data.payload).toBe(
      unchanged.data.payload,
    );
  });

  it("drops the query of a same-origin resource with a signature parameter", () => {
    const media = `${window.location.origin}/media/cat.png`;
    const safe = scrubSamlRecordingEvent(
      resourceSpan(`${media}?token=${sasSignature}`),
    );
    expect(safe.data.payload.description).toBe(media);
  });

  it("leaves other performance spans to the URL scrub", () => {
    const event = resourceSpan("/dashboard/develop?tab=2", "navigation.push");
    expect(scrubSamlRecordingEvent(event).data.payload).toBe(
      event.data.payload,
    );
  });

  it("removes S3 and GCS signature parameters from every URL", () => {
    expect(scrubProtocolUrl(s3Url)).toBe(s3Object);
    expect(scrubProtocolUrl(gcsUrl)).toBe(gcsObject);
    expect(
      scrubProtocolUrl(`${s3Object}?size=2&X-Amz-Signature=${s3Signature}`),
    ).toBe(`${s3Object}?size=2`);
    // A request URL field on another origin keeps only that origin.
    const breadcrumb = deepFreeze({
      category: "xhr",
      data: { method: "GET", url: gcsUrl },
    });
    expect(scrubSamlBreadcrumb(breadcrumb).data.url).toBe(
      "https://storage.googleapis.com",
    );
    // Text holding such a URL is replaced as a whole.
    expect(scrubProtocolUrl(`Failed to load ${s3Url}`)).toBe(
      "[Filtered protocol URL]",
    );
    // A page URL with one is a credential URL (Replay off, links blocked).
    expect(isCredentialUrl(s3Url)).toBe(true);
    expect(isCredentialUrl(gcsUrl)).toBe(true);
  });

  it("keeps only the origin of an Azure SAS URL in every URL field, and blocks links to it", () => {
    const origin = "https://account.blob.core.windows.net";
    expect(reduceTelemetryUrl(sasUrl)).toBe(origin);
    expect(reduceTelemetryUrl(`GET ${sasUrl}`)).toBe(`GET ${origin}`);
    const span = scrubSamlSpan(
      deepFreeze({
        op: "resource.img",
        description: sasUrl,
        data: { "lcp.url": sasUrl },
      }),
    );
    expect(span).toEqual({
      op: "resource.img",
      description: origin,
      data: { "lcp.url": origin },
    });
    const breadcrumbs = ["fetch", "xhr"].map((category) =>
      scrubSamlBreadcrumb({ category, data: { method: "GET", url: sasUrl } }),
    );
    for (const breadcrumb of breadcrumbs) {
      expect(breadcrumb.data.url).toBe(origin);
    }
    const click = scrubSamlBreadcrumb({
      category: "ui.click",
      message: `div > a[title="${sasUrl}"]`,
    });
    expect(click.message).toBe(`div > a[title="${origin}"]`);
    expect(JSON.stringify([span, breadcrumbs, click])).not.toContain(
      sasSignature,
    );
    // A rendered link to it is blocked in Replay.
    expect(needsReplayBlock(sasUrl)).toBe(true);
  });
});

describe("user names and passwords in URLs", () => {
  // Synthetic password.
  const password = "pw-4e6a9b1c";

  it.each([
    [
      `https://reader:${password}@files.example.test/report.csv`,
      "https://files.example.test/report.csv",
    ],
    [
      `Fetch https://a@b:${password}@files.example.test/x failed`,
      "Fetch https://files.example.test/x failed",
    ],
    [
      `wss://reader:${password}@socket.example.test/live`,
      "wss://socket.example.test/live",
    ],
  ])("removes them from %s", (value, expected) => {
    expect(withoutUserinfo(value)).toBe(expected);
    expect(scrubProtocolUrl(value)).toBe(expected);
  });

  it.each([
    "mailto:team@example.com",
    "Contact https://docs.example.test/help or team@example.com",
    "https://files.example.test/report.csv?owner=team@example.com",
    "a".repeat(40000),
  ])("keeps %s", (value) => {
    expect(withoutUserinfo(value)).toBe(value);
  });

  it("removes them from the request URL, breadcrumbs and spans", () => {
    const url = `${app}/dashboard?tab=2`.replace(
      "https://",
      `https://reader:${password}@`,
    );
    const event = scrubSamlTelemetryEvent({
      request: { url, headers: { Referer: url } },
      breadcrumbs: [{ category: "fetch", data: { url } }],
      spans: [{ op: "http.client", description: `GET ${url}` }],
    });
    expect(event.request.url).toBe(`${app}/dashboard?tab=2`);
    expect(JSON.stringify(event)).not.toContain(password);
  });
});

describe("URLs that do not parse, and malformed paths", () => {
  // Synthetic MCP authorization request id, held in a return parameter.
  const requestId = "mcp-req-6c2e90d4b1";
  const mcpReturn = `returnTo=%2Fmcp%2Fauthorize%3Frequest_id%3D${requestId}`;
  const FILTERED = "[Filtered protocol URL]";

  it.each([
    // A host with a space does not parse as a URL.
    `https://app owned.invalid/auth/jwt/login?${mcpReturn}`,
    `GET https://app owned.invalid/auth/jwt/login?${mcpReturn}`,
    // A malformed percent-escape in the path cannot be decoded.
    `/auth/jwt/login%ZZ?${mcpReturn}`,
    `${app}/auth/jwt/login%E0%A4%A?${mcpReturn}`,
  ])("replaces %s, whose return parameter holds an MCP request", (value) => {
    expect(scrubProtocolUrl(value)).toBe(FILTERED);
  });

  it.each([
    "https://app owned.invalid/auth/jwt/login?returnTo=%2Fdashboard",
    "/auth/jwt/login%ZZ?returnTo=%2Fdashboard",
    "/reports/100%ZZ?tab=2",
  ])("keeps %s, which carries no credential", (value) => {
    expect(scrubProtocolUrl(value)).toBe(value);
  });

  it("replaces a value that does not parse when it carries a sign-in token", () => {
    expect(
      scrubProtocolUrl(`https://app owned.invalid/x?sso_token=${requestId}`),
    ).toBe(FILTERED);
  });

  it("replaces a malformed path that carries a page-scoped parameter", () => {
    expect(scrubProtocolUrl(`/saml2_auth%ZZ/acs/?code=${requestId}`)).toBe(
      FILTERED,
    );
    expect(scrubProtocolUrl(`/x%ZZ/page?state=${requestId}`)).toBe(FILTERED);
  });

  // Text with a bare query or fragment that holds an MCP request.
  const bareQueries = [
    `Saved state ?${mcpReturn}`,
    `Saved state #next=%2Fmcp%2Fauthorize%3Frequest_id%3D${requestId}`,
  ];
  it.each(bareQueries)("replaces the text %s", (text) => {
    expect(scrubProtocolUrl(text)).toBe(FILTERED);
  });

  const ordinaryTexts = [
    "What next? Retry",
    "Open ?tab=2 to compare",
    "Item #3",
  ];
  it.each(ordinaryTexts)("keeps the ordinary text %s", (text) => {
    expect(scrubProtocolUrl(text)).toBe(text);
  });
});

// Synthetic sentinel: a user name and password, a path, a query value and a
// fragment, none of which may leave the browser from a URL on another
// origin.
const SENTINEL = "https://user:pass@host/p?token=t#f";
const SENTINEL_RELATIVE = "//user:pass@host/p?token=t#f";
// What may not survive, written, percent-encoded once or twice, or split by a
// line break in the authority.
const LEFTOVER =
  /user:pass|user%(?:25)?3Apass|user:pa\\n|token=|token%(?:25)?3D|(?:\/\/|@|%(?:25)?2F%(?:25)?2F|%(?:25)?40)host(?:\/|%(?:25)?2F)p|#f|%(?:25)?23f/i;

describe("the sentinel URL in every form on every surface", () => {
  const scheme = window.location.protocol;
  // Forms the text reducer decodes before it reduces (r5g): JSON with its
  // quotes percent-encoded (useUrlState writes JSON.stringify into a query
  // value, so the URL follows "%22"), "%3D" before the URL, encoded free
  // text, a URL encoded twice, JSON-escaped slashes, HTML entities.
  const jsonEncoded = encodeURIComponent(JSON.stringify({ u: SENTINEL }));
  const afterEquals = encodeURIComponent(`q=${SENTINEL}`);
  const encodedText = encodeURIComponent(`see ${SENTINEL} now`);
  const twiceEncoded = encodeURIComponent(encodeURIComponent(SENTINEL));
  const jsonEscaped = SENTINEL.replaceAll("/", "\\/");
  const entities = SENTINEL.replace("://", "&#58;&#x2F;&#x2F;")
    .replace("user:pass@", "user&#58;pass&#64;")
    .replace("host/p", "host&sol;p");
  // A line break inside the authority: the URL parser drops it.
  const brokenAuthority = SENTINEL.replace("pass", "pa\nss");
  // A comma-separated list that starts with an app URL.
  const list = `${app}/a,${SENTINEL}`;
  // The URL percent-encoded once, in a query or fragment segment that is not
  // a name=value parameter.
  const percentEncoded = encodeURIComponent(SENTINEL);
  // [form, the URL as written in text, the value a URL field holds (an
  // encoded URL rides in a query value of an app URL), what the URL in text
  // becomes]. A URL found in an encoded form is reduced in the decoded text,
  // which is what is sent (neither the decoded nor the encoded secret is
  // left).
  const FORMS = [
    ["absolute", SENTINEL, SENTINEL, "https://host"],
    [
      "protocol-relative",
      SENTINEL_RELATIVE,
      SENTINEL_RELATIVE,
      `${scheme}//host`,
    ],
    [
      "percent-encoded",
      encodeURIComponent(SENTINEL),
      `${app}/dashboard?file=${encodeURIComponent(SENTINEL)}`,
      "https://host",
    ],
    [
      "percent-encoded protocol-relative",
      encodeURIComponent(SENTINEL_RELATIVE),
      `${app}/dashboard?file=${encodeURIComponent(SENTINEL_RELATIVE)}`,
      `${scheme}//host`,
    ],
    [
      "JSON, percent-encoded (%22 before the URL)",
      jsonEncoded,
      `${app}/dashboard?traceFilter=${jsonEncoded}`,
      JSON.stringify({ u: "https://host" }),
    ],
    [
      "percent-encoded after %3D",
      afterEquals,
      `${app}/dashboard?f=${afterEquals}`,
      "q=https://host",
    ],
    [
      "percent-encoded free text",
      encodedText,
      `${app}/dashboard?note=${encodedText}`,
      "see https://host now",
    ],
    [
      "percent-encoded twice",
      twiceEncoded,
      `${app}/dashboard?file=${twiceEncoded}`,
      "https://host",
    ],
    [
      "JSON-escaped slashes",
      jsonEscaped,
      `${app}/dashboard?body=${encodeURIComponent(jsonEscaped)}`,
      "https://host",
    ],
    [
      "HTML entities",
      entities,
      `${app}/dashboard?note=${encodeURIComponent(entities)}`,
      "https://host",
    ],
    [
      "line break in the authority",
      brokenAuthority,
      `${app}/dashboard?file=${encodeURIComponent(brokenAuthority)}`,
      "https://host",
    ],
    ["list starting with an app URL", list, list, `${app}/a,https://host`],
    [
      "percent-encoded, the whole query",
      percentEncoded,
      `${app}/dashboard?${percentEncoded}`,
      "https://host",
    ],
    [
      "percent-encoded, a query segment after a parameter",
      percentEncoded,
      `${app}/dashboard?tab=2&${percentEncoded}`,
      "https://host",
    ],
    [
      "percent-encoded, a fragment segment after a parameter",
      percentEncoded,
      `${app}/dashboard#tab=2&${percentEncoded}`,
      "https://host",
    ],
    [
      "percent-encoded, in a hash route with a query",
      percentEncoded,
      `${app}/dashboard#/viewer/${percentEncoded}?x=1`,
      "https://host",
    ],
    [
      "percent-encoded, in a hash route path",
      percentEncoded,
      `${app}/dashboard#/path/${percentEncoded}?tab=1`,
      "https://host",
    ],
  ];
  const text = (form) => `Download failed for ${form} (status 403)`;

  // Shapes of @sentry/browser and @sentry-internal/replay 9.28.1 events;
  // each surface gets the field value and the form as written in text.
  const SURFACES = [
    [
      "fetch and xhr breadcrumbs",
      (field) =>
        ["fetch", "xhr"].map((category) =>
          scrubSamlBreadcrumb({
            type: "http",
            category,
            data: { method: "GET", url: field, status_code: 403 },
          }),
        ),
    ],
    [
      "navigation breadcrumb",
      (field) =>
        [
          scrubSamlBreadcrumb({
            category: "navigation",
            data: { from: "/dashboard", to: field },
          }),
          scrubSamlBreadcrumb({
            category: "navigation",
            data: { from: field, to: "/dashboard" },
          }),
        ],
    ],
    [
      "click breadcrumb (title in the selector)",
      (_field, form) =>
        scrubSamlBreadcrumb({
          category: "ui.click",
          message: `body > a.link[title="${form}"]`,
        }),
    ],
    [
      "console breadcrumb",
      (_field, form) =>
        scrubSamlBreadcrumb({
          category: "console",
          message: text(form),
          data: {
            arguments: ["Download failed for", form],
            logger: "console",
          },
        }),
    ],
    [
      "http.client span (description and every URL attribute)",
      (field) => {
        const parsed = new URL(field, window.location.href);
        return scrubSamlSpan({
          op: "http.client",
          description: `GET ${field}`,
          data: {
            url: field,
            "http.url": field,
            "url.full": field,
            "url.path": parsed.pathname,
            "url.query": parsed.search,
            "url.fragment": parsed.hash,
            // The SDK takes it from the whole authority.
            "server.address": `user:pass@${parsed.host}`,
          },
        });
      },
    ],
    [
      "resource span (named without the page origin)",
      (field) =>
        scrubSamlSpan({
          op: "resource.img",
          description: field.replace(window.location.origin, ""),
        }),
    ],
    [
      "long animation frame script and span attributes",
      (field, form) =>
        scrubSamlSpan({
          op: "ui.long-animation-frame",
          description: "Main UI thread blocked",
          data: {
            "browser.script.invoker": `IMG[src=${form}].onload`,
            "code.filepath": field,
            "custom.detail": text(form),
          },
        }),
    ],
    [
      "error event (message, logentry, exception, transaction, tags, extra, contexts, request, Replay URLs)",
      (field, form) =>
        scrubSamlTelemetryEvent({
          message: text(form),
          logentry: {
            message: text(form),
            formatted: text(form),
            params: [form, 403],
          },
          exception: { values: [{ type: "Error", value: text(form) }] },
          transaction: text(form),
          tags: { note: text(form), url: field },
          extra: { detail: text(form), body: JSON.stringify({ url: form }) },
          contexts: { download: { error: text(form), list: [form] } },
          request: { url: field, headers: { Referer: field } },
          urls: [field],
        }),
    ],
    [
      "envelope header",
      (_field, form) =>
        scrubSamlEnvelopeHeaders({ trace: { transaction: text(form) } }),
    ],
    [
      "Replay breadcrumbs, resource timing and network requests",
      (field, form) => [
        scrubSamlRecordingEvent({
          type: 5,
          timestamp: 1,
          data: {
            tag: "breadcrumb",
            payload: {
              category: "ui.click",
              message: `a[title="${form}"]`,
              data: {
                node: { id: 1, tagName: "a", attributes: { title: form } },
              },
            },
          },
        }),
        scrubSamlRecordingEvent({
          type: 5,
          timestamp: 1,
          data: {
            tag: "breadcrumb",
            payload: {
              category: "console",
              message: text(form),
              data: { arguments: [form] },
            },
          },
        }),
        ...["resource.img", "resource.fetch"].map((op) =>
          scrubSamlRecordingEvent({
            type: 5,
            timestamp: 1,
            data: {
              tag: "performanceSpan",
              payload: { op, description: field },
            },
          }),
        ),
      ],
    ],
    [
      "Replay Meta (defence in depth)",
      (field) =>
        scrubSamlRecordingEvent({
          type: 4,
          timestamp: 0,
          data: { href: field, width: 1280, height: 720 },
        }),
    ],
  ];

  it.each(FORMS)(
    "%s: no surface keeps the user name, password, path, query or fragment",
    (_name, form, field) => {
      expect(form).toMatch(LEFTOVER);
      for (const [surface, send] of SURFACES) {
        expect(JSON.stringify(send(field, form)), surface).not.toMatch(
          LEFTOVER,
        );
      }
    },
  );

  it.each(FORMS)(
    "%s: error text keeps its words, and the URL in it only its origin",
    (_name, form, _field, reduced) => {
      const message = text(form);
      const expected = text(reduced);
      expect(
        scrubSamlTelemetryEvent({
          message,
          logentry: { message, formatted: message, params: [form] },
          exception: { values: [{ type: "Error", value: message }] },
        }),
      ).toEqual({
        message: expected,
        logentry: {
          message: expected,
          formatted: expected,
          params: [reduced],
        },
        exception: { values: [{ type: "Error", value: expected }] },
      });
    },
  );

  it("an Azure SAS URL quoted in a download error keeps only its origin", () => {
    // Synthetic signature.
    const sas =
      "https://account.blob.core.windows.net/media/report.pdf?sv=2022-11-02&sp=r&sig=sassig7e2c9a1b";
    const message = `Download failed: ${sas}`;
    const safe = scrubSamlTelemetryEvent({
      message,
      logentry: { message, formatted: message },
      exception: { values: [{ type: "TypeError", value: message }] },
    });
    const expected = "Download failed: https://account.blob.core.windows.net";
    expect(safe.message).toBe(expected);
    expect(safe.logentry).toEqual({ message: expected, formatted: expected });
    expect(safe.exception.values[0].value).toBe(expected);
  });
});

describe("request hosts, paths and loaded resources", () => {
  it("keeps only host[:port] of server.address", () => {
    const span = scrubSamlSpan({
      op: "http.client",
      data: {
        "server.address": "user:pass@files.example.test:8443",
        "url.full": "https://user:pass@files.example.test:8443/p?token=t#f",
      },
    });
    expect(span.data).toEqual({
      "server.address": "files.example.test:8443",
      "url.full": "https://files.example.test:8443",
    });
  });

  it("drops url.path of a request to another origin and keeps it on the app's", () => {
    const other = scrubSamlSpan({
      op: "http.client",
      attributes: { "url.full": SENTINEL, "url.path": "/p" },
    });
    expect(other.attributes).toEqual({
      "url.full": "https://host",
      "url.path": "",
    });
    const own = deepFreeze({
      "url.full": `${api}/api/logs/?page=2`,
      "url.path": "/api/logs/",
    });
    expect(
      scrubSamlSpan({ op: "http.client", attributes: own }).attributes,
    ).toBe(own);
  });

  it("rebuilds a resource span named without the page origin before reducing it", () => {
    const page = window.location.origin;
    // The page's host at another port (or a host whose name starts with the
    // page's): cutting the page origin out leaves no scheme or host.
    const elsewhere = `${page}1/tok/abc/x.png?sig=s1#f`;
    const span = scrubSamlSpan({
      op: "resource.img",
      description: elsewhere.replace(page, ""),
    });
    expect(span.description).toBe(new URL(elsewhere).origin);
    // A path on the page origin keeps its path, without the query.
    expect(
      scrubSamlSpan({ op: "resource.img", description: "/static/x.png?v=2" })
        .description,
    ).toBe("/static/x.png");
  });

  it("reduces a data: URL in a breadcrumb or span to its scheme", () => {
    const data = "data:text/plain;base64,dG9rZW49dA==";
    expect(
      scrubSamlBreadcrumb({
        category: "fetch",
        data: { method: "GET", url: data },
      }).data.url,
    ).toBe("data:");
    expect(
      scrubSamlSpan({ op: "http.client", description: `GET ${data}` })
        .description,
    ).toBe("GET data:");
  });

  it("resolves a relative request URL against the document base first", () => {
    // A dot segment that resolves to the shared-link page.
    expect(
      scrubSamlBreadcrumb({
        category: "fetch",
        data: { url: "/docs/../shared/relshare6d1f3b8a" },
      }).data.url,
    ).toBe("/shared/:token");
    // A <base href> on another origin.
    const base = document.createElement("base");
    base.setAttribute("href", "https://files.example.test/drop/");
    document.head.appendChild(base);
    try {
      expect(
        scrubSamlBreadcrumb({
          category: "fetch",
          data: { url: "report.csv?sig=basesig1c4e7a9d" },
        }).data.url,
      ).toBe("https://files.example.test");
    } finally {
      base.remove();
    }
  });

  it("drops the search parameter from page URLs; API URLs never keep it", () => {
    const typed = encodeURIComponent(SENTINEL);
    const page = `${app}/dashboard/skills?search=${typed}&tab=2`;
    const kept = `${app}/dashboard/skills?tab=2`;
    const event = scrubSamlTelemetryEvent({
      request: { url: page, headers: { Referer: page } },
      breadcrumbs: [
        {
          category: "navigation",
          data: {
            from: "/dashboard",
            to: `/dashboard/skills?search=${typed}&tab=2`,
          },
        },
      ],
      urls: [page],
    });
    expect(event.request.url).toBe(kept);
    expect(event.request.headers.Referer).toBe(kept);
    expect(event.breadcrumbs[0].data.to).toBe("/dashboard/skills?tab=2");
    expect(event.urls).toEqual([kept]);
    expect(
      scrubSamlBreadcrumb({
        category: "fetch",
        data: { url: `${api}/model-hub/skills/?search=${typed}&page=2` },
      }).data.url,
    ).toBe(`${api}/model-hub/skills/?page=2`);
  });

  it("reduces an encoded URL in an allowlisted API query value", () => {
    const url = `${api}/model-hub/develops/?dataset=${encodeURIComponent(SENTINEL)}&page=2`;
    const kept = `${api}/model-hub/develops/?dataset=${encodeURIComponent("https://host")}&page=2`;
    expect(
      scrubSamlBreadcrumb({ category: "xhr", data: { url } }).data.url,
    ).toBe(kept);
    const span = scrubSamlSpan({
      op: "http.client",
      description: `GET ${url}`,
      data: { "http.url": url, "http.query": new URL(url).search },
    });
    expect(span.description).toBe(`GET ${kept}`);
    expect(span.data).toEqual({
      "http.url": kept,
      "http.query": "[Filtered protocol URL]",
    });
  });

  // A signed URL (user name and password, ?token=, a fragment) encoded in a
  // query value, and one whose fragment looks like a route with a query
  // ("#/doc?token=..."). The query attributes are reduced as the URL fields
  // are: the value keeps only the origin, and the next parameter is kept.
  const SIGNED =
    "https://user:pass@files.example.test/report.pdf?token=t1&sig=s1#f";
  const SIGNED_ROUTE =
    "https://user:pass@files.example.test/view#/doc?token=t2&page=9";
  const SIGNED_LEFTOVER = /user|pass|token|sig[=%]|report|view|%2Fdoc|%23|#/i;
  it.each([
    [
      "an API request",
      `${api}/model-hub/develops/`,
      "dataset",
      "page=2",
      SIGNED,
    ],
    [
      "an API request, a fragment-like # in the value",
      `${api}/model-hub/develops/`,
      "dataset",
      "page=2",
      SIGNED_ROUTE,
    ],
    ["an app request", `${app}/dashboard`, "file", "tab=2", SIGNED],
    [
      "an app request, a fragment-like # in the value",
      `${app}/dashboard`,
      "file",
      "tab=2",
      SIGNED_ROUTE,
    ],
  ])(
    "http.query and url.query of %s keep only the origin of an encoded signed URL",
    (_name, path, name, next, signed) => {
      const url = `${path}?${name}=${encodeURIComponent(signed)}&${next}`;
      const kept = `${path}?${name}=${encodeURIComponent("https://files.example.test")}&${next}`;
      const search = new URL(url).search;
      const span = scrubSamlSpan({
        op: "http.client",
        description: `GET ${url}`,
        data: {
          "http.url": url,
          "http.query": search,
          "url.full": url,
          "url.query": search,
        },
      });
      expect(span.data).toEqual({
        "http.url": kept,
        "http.query": "[Filtered protocol URL]",
        "url.full": kept,
        "url.query": "[Filtered protocol URL]",
      });
      const sent = JSON.stringify(span.data);
      expect(sent).not.toMatch(SIGNED_LEFTOVER);
      expect(decodeURIComponent(sent)).not.toMatch(SIGNED_LEFTOVER);
    },
  );

  // A URL written into a query value as it is, JSON-escaped or with HTML
  // character references, followed by its own query ("?token=t1&sig=s1"):
  // the value runs to the next "#", so that query goes with the URL.
  const FILES = "files.example.test";
  const NESTED_LEFTOVER = /user|pass|token|sig|\/p\b|%2Fp|&#|&amp;/i;
  it.each([
    // An absolute URL in the request URL beside the attributes makes the
    // request one to another origin: its query attributes are emptied.
    [
      "an absolute",
      `https://${FILES}/p?token=t1&sig=s1`,
      `https://${FILES}`,
      "",
    ],
    [
      "a protocol-relative",
      `//${FILES}/p?token=t1&sig=s1`,
      `${window.location.protocol}//${FILES}`,
      `?next=${window.location.protocol}//${FILES}`,
    ],
  ])(
    "%s URL written as it is in a query value keeps only its origin, without its own query",
    (_name, nested, origin, besideQuery) => {
      const search = `?next=${nested}`;
      const reduced = `?next=${origin}`;
      // The query attributes alone, without a request URL beside them.
      const alone = scrubSamlSpan({
        op: "http.client",
        data: { "http.query": search, "url.query": search },
      });
      expect(alone.data).toEqual({
        "http.query": reduced,
        "url.query": reduced,
      });
      // With the request URL beside them: the URL fields go through the
      // same per-segment rule.
      const url = `${app}/dashboard${search}`;
      const beside = scrubSamlSpan({
        op: "http.client",
        data: {
          "http.url": url,
          "url.full": url,
          "http.query": search,
          "url.query": search,
        },
      });
      expect(beside.data).toEqual({
        "http.url": "[Filtered protocol URL]",
        "url.full": "[Filtered protocol URL]",
        "http.query": besideQuery,
        "url.query": besideQuery,
      });
      expect(JSON.stringify([alone, beside])).not.toMatch(NESTED_LEFTOVER);
    },
  );

  it("a JSON-escaped URL in a query value of an app request keeps only its origin, without its own query", () => {
    const search = `?f=https:\\/\\/${FILES}\\/p?token=t1&sig=s1`;
    const url = `${app}/dashboard${search}`;
    const span = scrubSamlSpan({
      op: "http.client",
      data: {
        "http.url": url,
        "url.full": url,
        "http.query": search,
        "url.query": search,
      },
    });
    expect(span.data).toEqual({
      "http.url": "[Filtered protocol URL]",
      "url.full": "[Filtered protocol URL]",
      "http.query": "[Filtered protocol URL]",
      "url.query": "[Filtered protocol URL]",
    });
    const sent = JSON.stringify(span.data);
    expect(sent).not.toMatch(NESTED_LEFTOVER);
    expect(decodeURIComponent(sent)).not.toMatch(NESTED_LEFTOVER);
  });

  it("decodes HTML character references before the query or fragment is split: the URL loses its user name, password and own query", () => {
    const body = `x=https:&#x2F;&#x2F;user:pass@${FILES}&#x2F;p?token=t1&amp;sig=s1`;
    const reduced = `x=https://${FILES}`;
    const alone = scrubSamlSpan({
      op: "http.client",
      data: {
        "http.query": `?${body}`,
        "url.query": `?${body}`,
        "http.fragment": `#${body}`,
        "url.fragment": `#${body}`,
      },
    });
    expect(alone.data).toEqual({
      "http.query": `?${reduced}`,
      "url.query": `?${reduced}`,
      "http.fragment": `#${reduced}`,
      "url.fragment": `#${reduced}`,
    });
    const url = `${app}/dashboard?${body}`;
    const beside = scrubSamlSpan({
      op: "http.client",
      data: {
        "http.url": url,
        "url.full": url,
        "http.query": `?${body}`,
        "url.query": `?${body}`,
      },
    });
    expect(beside.data).toEqual({
      "http.url": "[Filtered protocol URL]",
      "url.full": "[Filtered protocol URL]",
      "http.query": `?${reduced}`,
      "url.query": `?${reduced}`,
    });
    expect(JSON.stringify([alone, beside])).not.toMatch(NESTED_LEFTOVER);
  });

  it("reduces a URL in a fragment attribute with what follows a '#' of its own", () => {
    const fragment = `#a=https://${FILES}/p#x?token=t1&sig=s1`;
    const span = scrubSamlSpan({
      op: "http.client",
      data: { "http.fragment": fragment, "url.fragment": fragment },
    });
    expect(span.data).toEqual({
      "http.fragment": `#a=https://${FILES}`,
      "url.fragment": `#a=https://${FILES}`,
    });
  });
});

describe("the API origin telemetry needs", () => {
  it.each([
    ["https://api.example.test", true],
    ["https://api.example.test/backend/v1", true],
    ["http://localhost:8000", true],
    ["/api", false],
    ["api", false],
    ["//api.example.test", false],
    ["", false],
    [undefined, false],
    // An absolute API URL on the page origin (a reverse proxy), or on an
    // origin the app is served from.
    [`${window.location.origin}/api`, false],
    [`${window.location.origin.toUpperCase()}/api`, false],
    [`${app}/backend`, false],
  ])("hasSeparateApiOrigin(%s) is %s", (value, expected) => {
    expect(hasSeparateApiOrigin(value)).toBe(expected);
  });

  it("compares the parsed API origin with the page origin", () => {
    const page = "https://app.example.test";
    expect(hasSeparateApiOrigin("https://app.example.test/api", page)).toBe(
      false,
    );
    expect(hasSeparateApiOrigin("https://APP.example.test:443/api", page)).toBe(
      false,
    );
    expect(hasSeparateApiOrigin("https://api.example.test/api", page)).toBe(
      true,
    );
    expect(hasSeparateApiOrigin("https://app.example.test:8443/api", page)).toBe(
      true,
    );
  });
});

describe("r5g: encoded and adjacent URLs, Replay page URL carriers, request truncation", () => {
  // A URL encoded `times` times.
  const encoded = (value, times) =>
    Array.from({ length: times }).reduce(
      (current) => encodeURIComponent(current),
      value,
    );

  it("decodes text until it is stable, up to four layers, and replaces text still encoded after that", () => {
    const message = (form) => `Download failed for ${form} (status 403)`;
    expect(
      scrubSamlTelemetryEvent({ message: message(encoded(SENTINEL, 4)) })
        .message,
    ).toBe(message("https://host"));
    expect(
      scrubSamlTelemetryEvent({ message: message(encoded(SENTINEL, 5)) })
        .message,
    ).toBe("[Filtered protocol URL]");
    // Ordinary encoded text without a URL is kept as written.
    const plain = "Saved 100%25 of rows to report%20q3.csv";
    expect(scrubSamlTelemetryEvent({ message: plain }).message).toBe(plain);
  });

  it("re-encodes a reduced URL in a query value of an app URL: neither the decoded nor the encoded secret is left", () => {
    for (const value of [
      encodeURIComponent(JSON.stringify({ u: SENTINEL })),
      encoded(SENTINEL, 2),
      encodeURIComponent(SENTINEL.replaceAll("/", "\\/")),
    ]) {
      const url = scrubSamlBreadcrumb({
        category: "navigation",
        data: { to: `/dashboard?traceFilter=${value}&tab=2` },
      }).data.to;
      expect(url).toMatch(/^\/dashboard\?traceFilter=[^&]*&tab=2$/);
      expect(url).not.toMatch(LEFTOVER);
      expect(decodeURIComponent(url)).not.toMatch(LEFTOVER);
    }
  });

  it("reduces an IPv6-literal URL and a URL with a quote in its path with their tails", () => {
    const ipv6 = "https://user:pass@[2001:db8::1]:8443/p?token=t#f";
    const quoted = "https://host/a'b?token=t#f";
    expect(
      scrubSamlTelemetryEvent({
        message: `Download failed for ${ipv6} and ${quoted} (status 403)`,
      }).message,
    ).toBe(
      "Download failed for https://[2001:db8::1]:8443 and https://host (status 403)",
    );
    expect(
      scrubSamlBreadcrumb({
        category: "ui.click",
        message: `body > a[title='${quoted}']`,
      }).message,
    ).toBe("body > a[title='https://host']");
  });

  it("removes a user name and password with a line break in it, on the app origin too", () => {
    expect(reduceTelemetryUrl("https://user:pa\nss@host/p?token=t#f")).toBe(
      "https://host",
    );
    expect(
      reduceTelemetryUrl(`https://user:pa\nss@app.owned.invalid/x?tab=2`),
    ).toBe(`${app}/x?tab=2`);
  });

  it("scrubs a credential path behind dot segments in an absolute app URL", () => {
    // Synthetic share token.
    const share = "c8x-abs7c1e2d3";
    for (const origin of [window.location.origin, app]) {
      expect(
        scrubSamlBreadcrumb({
          category: "fetch",
          data: { url: `${origin}/docs/../shared/${share}` },
        }).data.url,
      ).toBe(`${origin}/shared/:token`);
    }
  });

  it("names a traced data: request by its scheme only", () => {
    // The SDK names the span from the data: URL's pathname, without "data:".
    expect(
      scrubSamlSpan({
        op: "http.client",
        description: "GET text/plain;base64,dG9rZW49dA==",
      }).description,
    ).toBe("GET data:");
    expect(
      scrubSamlSpan({
        op: "http.client",
        description: "POST application/json,%7B%22token%22%3A%22t%22%7D",
      }).description,
    ).toBe("POST data:");
    for (const description of [
      "GET /api/logs/?page=2",
      `GET ${api}/model-hub/skills/?page=2`,
    ]) {
      expect(
        scrubSamlSpan({ op: "http.client", description }).description,
      ).toBe(description);
    }
  });

  it("drops search from a query inside the fragment: the URL Replay lists on a reload with a fragment", () => {
    // @sentry-internal/replay 9.28.1 setInitialState: origin + pathname +
    // hash + search.
    const reload = `${app}/dashboard/skills#section?search=private%20words%20${encodeURIComponent(SENTINEL)}&tab=2`;
    expect(
      samlUrlPrivacyIntegration().processEvent({
        type: "replay_event",
        urls: [reload],
      }).urls,
    ).toEqual([`${app}/dashboard/skills#section?tab=2`]);
  });

  it("drops search inside a return parameter (the login link AuthGuard builds from a Skills search page)", () => {
    const skills = `/dashboard/skills?search=private%20words%20${encodeURIComponent(SENTINEL)}&tag=x`;
    const login = `/auth/jwt/login?${new URLSearchParams({ returnTo: skills })}`;
    const kept = `/auth/jwt/login?${new URLSearchParams({ returnTo: "/dashboard/skills?tag=x" })}`;
    const event = scrubSamlTelemetryEvent({
      request: { url: `${app}${login}` },
      breadcrumbs: [
        { category: "navigation", data: { from: skills, to: login } },
      ],
      urls: [`${app}${login}`],
    });
    expect(event.request.url).toBe(`${app}${kept}`);
    expect(event.breadcrumbs[0].data).toEqual({
      from: "/dashboard/skills?tag=x",
      to: kept,
    });
    expect(event.urls).toEqual([`${app}${kept}`]);
    expect(JSON.stringify(event)).not.toContain("private");
    expect(JSON.stringify(event)).not.toMatch(LEFTOVER);
    // Encoded once more than the app writes it: the return value still
    // holds search after the steps followed, so it is dropped whole.
    expect(
      scrubSamlBreadcrumb({
        category: "navigation",
        data: {
          to: `/auth/jwt/login?returnTo=${encoded(skills, 2)}&keep=1`,
        },
      }).data.to,
    ).toBe("/auth/jwt/login?keep=1");
  });

  it("names the pages Replay is held on: search in the query, the fragment or a return parameter", () => {
    for (const url of [
      "/dashboard/skills?search=quarterly",
      "/dashboard/skills?tab=2&SEARCH=quarterly",
      "/dashboard/skills?%73earch=quarterly",
      "/dashboard/skills#section?search=quarterly",
      `/auth/jwt/login?${new URLSearchParams({ returnTo: "/dashboard/skills?search=quarterly" })}`,
      `/auth/jwt/login?returnTo=${encoded("/dashboard/skills?search=q", 3)}`,
    ]) {
      expect(hasFreeTextQuery(url), url).toBe(true);
    }
    for (const url of [
      "/dashboard/skills",
      "/dashboard/skills?tag=search",
      "/dashboard/skills?research=1",
      "/dashboard/search?tab=2",
    ]) {
      expect(hasFreeTextQuery(url), url).toBe(false);
    }
  });

  it("blocks in Replay a same-origin link whose query the telemetry rule would change", () => {
    const page = window.location.origin;
    for (const href of [
      `${page}/dashboard/skills?search=quarterly`,
      `/dashboard?file=${encodeURIComponent(SENTINEL)}`,
      `/dashboard?file=${encoded(SENTINEL, 2)}`,
      `/dashboard?traceFilter=${encodeURIComponent(JSON.stringify({ u: SENTINEL }))}`,
      // An encoded URL in a segment that is not a name=value parameter.
      `/dashboard?${encodeURIComponent(SENTINEL)}`,
      `/dashboard?tab=2&${encodeURIComponent(SENTINEL)}`,
      `/dashboard#tab=2&${encodeURIComponent(SENTINEL)}`,
      `/dashboard#/viewer/${encodeURIComponent(SENTINEL)}?x=1`,
    ]) {
      expect(needsReplayBlock(href), href).toBe(true);
    }
    for (const href of [
      "/dashboard/develop?tab=2",
      `${page}/dashboard/skills?tag=x`,
      "#intro",
    ]) {
      expect(needsReplayBlock(href), href).toBe(false);
    }
  });

  it("reduces the request URL before the SDK truncates it, and keeps only the scheme of a URL cut inside its authority", () => {
    const integration = samlUrlPrivacyIntegration();
    // Synthetic credentials: a long, hostname-shaped user name.
    const user = `${"u".repeat(300)}.example.test`;
    const href = `https://${user}:pw-3c9e7a@app.owned.invalid/dashboard?tab=2`;
    // Shape of the event after the default HttpContext integration's
    // preprocessEvent (request.url and Referer from the page address).
    const event = { request: { url: href, headers: { Referer: href } } };
    integration.preprocessEvent(event);
    expect(event.request).toEqual({
      url: `${app}/dashboard?tab=2`,
      headers: { Referer: `${app}/dashboard?tab=2` },
    });
    // What @sentry/core 9.28.1 applyClientOptions leaves of the address when
    // nothing ran before it: 250 characters and "...".
    const truncated = `${href.slice(0, 250)}...`;
    expect(truncated).not.toContain("@");
    expect(
      integration.processEvent({ request: { url: truncated } }).request.url,
    ).toBe("https:");
    expect(reduceTelemetryUrl(`//${"u".repeat(260)}...`)).toBe(
      "[Filtered protocol URL]",
    );
  });
});

describe("query and fragment segments, decoding layers, and characters a decoder makes", () => {
  const FILTERED = "[Filtered protocol URL]";
  const encodedSentinel = encodeURIComponent(SENTINEL);
  const navigationTo = (to) =>
    scrubSamlBreadcrumb({
      category: "navigation",
      data: { from: "/dashboard", to },
    }).data.to;

  it("reduces an encoded URL in a query or fragment segment that is not a parameter, and in a parameter name", () => {
    for (const [to, expected] of [
      [`/dashboard?${encodedSentinel}`, FILTERED],
      [`/dashboard?tab=2&${encodedSentinel}`, FILTERED],
      [`/dashboard#tab=2&${encodedSentinel}`, FILTERED],
      [`/dashboard#/viewer/${encodedSentinel}?x=1`, FILTERED],
      [`/dashboard?${encodedSentinel}=1`, FILTERED],
      // Encoded only in part: a "?" written as it is after the first one is
      // data, so the URL's own query goes with the URL.
      ["/dashboard?https%3A%2F%2Fhost%2Fp?sig=s1g", FILTERED],
    ]) {
      expect(navigationTo(to), to).toBe(expected);
    }
    // Segments without a URL are kept as written.
    for (const to of [
      "/dashboard?tab=2&raw",
      "/dashboard#section?tab=2",
      "/dashboard#/viewer/report%20q3?x=1",
    ]) {
      expect(navigationTo(to), to).toBe(to);
    }
  });

  it("reduces the URL at each decoding layer, before a later layer turns an escape in its query into a space", () => {
    const inner = "https://host/p?q=a%20b&sig=s1g";
    expect(
      scrubSamlTelemetryEvent({
        message: `Download failed for ${encodeURIComponent(inner)} (status 403)`,
      }).message,
    ).toBe(FILTERED);
    expect(
      navigationTo(`/dashboard?file=${encodeURIComponent(inner)}&tab=2`),
    ).toBe(FILTERED);
  });

  it("replaces text still changing after four layers, whatever the encodings", () => {
    // HTML character references, then percent-encoded four times: after
    // four layers the references are still there.
    let value = SENTINEL.replaceAll("/", "&#x2F;");
    for (let layer = 0; layer < 4; layer += 1) {
      value = encodeURIComponent(value);
    }
    expect(
      scrubSamlTelemetryEvent({
        message: `Download failed for ${value} (status 403)`,
      }).message,
    ).toBe(FILTERED);
  });

  it("decodes a reference to half a surrogate pair as U+FFFD, and replaces a value with a lone surrogate already in it", () => {
    // A JSON escape, a hex and a decimal character reference of 0xD800,
    // percent-encoded in a query value before the encoded URL.
    for (const half of ["%5CuD800", "%26%23xD800%3B", "%26%2355296%3B"]) {
      const to = `/dashboard?n=${half}${encodedSentinel}`;
      let reduced;
      expect(() => {
        reduced = navigationTo(to);
      }, to).not.toThrow();
      expect(reduced, to).toBe(FILTERED);
    }
    // The input itself holds a lone surrogate: the value is replaced.
    const field = `${app}/dashboard?n=${String.fromCharCode(0xd800)}${encodedSentinel}`;
    let event;
    expect(() => {
      event = scrubSamlTelemetryEvent({
        request: { url: field, headers: { Referer: field } },
        breadcrumbs: [
          { category: "navigation", data: { from: "/dashboard", to: field } },
        ],
        urls: [field],
      });
    }).not.toThrow();
    expect(event.request).toEqual({
      url: FILTERED,
      headers: { Referer: FILTERED },
    });
    expect(event.breadcrumbs[0].data.to).toBe(FILTERED);
    expect(event.urls).toEqual([FILTERED]);
  });

  it("blocks a link whose query decodes to half a surrogate pair, without throwing", () => {
    const href = `/dashboard?n=%5CuD800${encodeURIComponent("https://files.example.test/p?sig=s1g")}`;
    let blocked;
    expect(() => {
      blocked = needsReplayBlock(href);
    }).not.toThrow();
    expect(blocked).toBe(true);
  });

  it("drops the event request when preprocessEvent cannot read it", () => {
    const event = {
      request: {
        get url() {
          throw new Error("unreadable");
        },
      },
    };
    expect(() =>
      samlUrlPrivacyIntegration().preprocessEvent(event),
    ).not.toThrow();
    expect(event).not.toHaveProperty("request");
  });

  it("reads a request span name with a run of ';' and no comma in bounded time", () => {
    const description = `GET audio/wav${";".repeat(5000)}`;
    const started = performance.now();
    const span = scrubSamlSpan({ op: "http.client", description });
    expect(performance.now() - started).toBeLessThan(1000);
    // No comma: not a data: body, so the name is kept.
    expect(span.description).toBe(description);
    expect(
      scrubSamlSpan({
        op: "http.client",
        description: "GET text/plain;charset=utf-8;base64,dG9rZW49dA==",
      }).description,
    ).toBe("GET data:");
  });
});

describe("a value the whole-value and per-segment reductions reduce differently is replaced", () => {
  const FILES = "files.example.test";
  const EXPORTS = "exports.example.test";
  // The parts of each nested URL that may not be sent: its user name and
  // password, its host, path and file name, and its own query and fragment
  // values (synthetic). The placeholder holds none of them.
  const SECRET_PARTS =
    /user|pass|files\.example|exports\.example|private|download|token|t0k3n|s1g|B&|nbsp/i;
  const QUERY = ["http.query", "url.query"];
  const FRAGMENT = ["http.fragment", "url.fragment"];
  const navigationTo = (to) =>
    scrubSamlBreadcrumb({
      category: "navigation",
      data: { from: "/dashboard", to },
    }).data.to;
  // What each surface sends: an event message, the URL fields (a navigation
  // breadcrumb, and http.url and url.full of a request span), or the query
  // or fragment attributes of a request span, with `beside` as its http.url
  // when given.
  const send = (surface, value, beside) => {
    if (surface === "event message") {
      return [scrubSamlTelemetryEvent({ message: value }).message];
    }
    if (surface === "URL fields") {
      const { data } = scrubSamlSpan({
        op: "http.client",
        data: { "http.url": value, "url.full": value },
      });
      return [navigationTo(value), data["http.url"], data["url.full"]];
    }
    const names = surface === "fragment attributes" ? FRAGMENT : QUERY;
    const { data } = scrubSamlSpan({
      op: "http.client",
      data: {
        ...(beside ? { "http.url": beside } : {}),
        ...Object.fromEntries(names.map((name) => [name, value])),
      },
    });
    return names.map((name) => data[name]);
  };
  const apiExport = `${api}/model-hub/develops/?view=//${EXPORTS}/download?sig=s1g&dataset=PRIVATE`;

  // [case, surface, value, request URL beside the attributes]
  it.each([
    [
      "1: an app URL in a parameter value, then a protocol-relative URL in the next parameter",
      "URL fields",
      `${app}/dashboard?first=${app}/doc&file=//${FILES}/private/report.pdf`,
    ],
    [
      "2: a URL whose slashes are JSON unicode escapes, then a parameter of its own query",
      "query attributes",
      `?f=https:\\u002F\\u002F${FILES}\\u002Fp?token=t1&sig=s1g`,
    ],
    [
      "3: a URL with JSON-escaped slashes and a '#' of its own",
      "fragment attributes",
      `#a=https:\\/\\/${FILES}\\/p#x?token=t1&sig=s1g`,
    ],
    [
      "4: an HTML space reference in the file name of a URL in a parameter value",
      "URL fields",
      `${app}/dashboard?f=https://${FILES}/A&nbsp;B&sig=s1g`,
    ],
    [
      "5: an allowlisted API parameter holding a URL with a query of its own",
      "query attributes",
      new URL(apiExport).search,
      apiExport,
    ],
    [
      "6: a percent-encoded URL whose '@' is a JSON unicode escape after one decoding",
      "URL fields",
      `${app}/dashboard?f=${encodeURIComponent(`https://user\\u0040${FILES}/p?token=t1`)}`,
    ],
    [
      "6: the same encoded URL in free text",
      "event message",
      `Request failed for ${encodeURIComponent(`https://user\\u0040${FILES}/p?token=t1`)} (status 403)`,
    ],
    [
      "7: an HTML space reference in a URL in a query attribute, no request URL beside it",
      "query attributes",
      `?f=https://${FILES}/A&nbsp;B&sig=s1g`,
    ],
    [
      "8: a URL with JSON-escaped slashes and a fragment of its own in a query attribute",
      "query attributes",
      `?f=https:\\/\\/${FILES}\\/p#k=t0k3n&sig=s1g`,
    ],
  ])("%s (%s)", (_name, surface, value, beside) => {
    expect(value).toMatch(SECRET_PARTS);
    const sent = JSON.stringify(send(surface, value, beside));
    expect(sent).not.toMatch(SECRET_PARTS);
    expect(decodeURIComponent(sent)).not.toMatch(SECRET_PARTS);
  });
});
