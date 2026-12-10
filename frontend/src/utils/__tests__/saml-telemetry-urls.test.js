import { describe, expect, it } from "vitest";
import {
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
    const span = { data: { "url.query": "?search=policy&page=2" } };
    expect(scrubSamlSpan(span)).toEqual(span);
    const request = {
      url: "/model-hub/skills/contexts/",
      query_string: { tag: "ops" },
    };
    expect(scrubSamlTelemetryEvent({ request })).toEqual({ request });
  });

  it.each([
    [
      "https://api.example.invalid/model-hub/skills/?search=synthetic-private-name&page=2",
      "https://api.example.invalid/model-hub/skills/?page=2",
    ],
    ["/model-hub/skills?Search=synthetic-private-name", "/model-hub/skills"],
    [
      "https://api.example.invalid/backend/model-hub/skills/?%73earch=synthetic-private-name",
      "https://api.example.invalid/backend/model-hub/skills/",
    ],
    [
      "GET /model-hub/skills/?tag=support&search=synthetic-private-name",
      "GET /model-hub/skills/?tag=support",
    ],
    [
      "https://app.example.invalid/dashboard/skills?search=synthetic-private-name&sort=name",
      "https://app.example.invalid/dashboard/skills?sort=name",
    ],
    [
      "/dashboard/skills/?page=2#search=synthetic-private-name",
      "/dashboard/skills/?page=2",
    ],
  ])("drops the library search text from %s", (input, expected) => {
    expect(scrubProtocolUrl(input)).toBe(expected);
    expect(scrubProtocolUrl(expected)).toBe(expected);
  });

  it.each([
    "/model-hub/skills/contexts/?search=policy",
    "https://api.example.invalid/simulate/agent-definitions/?search=Reader&page=1",
    "/dashboard/skills/contexts?search=policy",
    "/dashboard/skills/skill-1?search=policy",
    "/model-hub/skillset/?search=policy",
    "/dashboard/observe?search=policy",
  ])("keeps search on a path outside the library: %s", (value) => {
    expect(scrubProtocolUrl(value)).toBe(value);
  });

  it("drops the library search text from navigation breadcrumbs", () => {
    expect(
      scrubSamlBreadcrumb({
        category: "navigation",
        data: {
          from: "/dashboard/skills?search=synthetic-private-name&tag=support",
          to: "/dashboard/skills?tag=support",
        },
      }).data,
    ).toEqual({
      from: "/dashboard/skills?tag=support",
      to: "/dashboard/skills?tag=support",
    });
  });

  it("drops a standalone search query only beside a library URL", () => {
    const marker = "synthetic-private-name";
    expect(
      scrubSamlTelemetryEvent({
        request: {
          url: "/model-hub/skills/",
          query_string: `search=${marker}&page=2`,
        },
      }).request,
    ).toEqual({ url: "/model-hub/skills/" });
    expect(
      scrubSamlSpan({
        data: {
          "url.full": `https://app.example.invalid/dashboard/skills?search=${marker}`,
          "url.query": `?search=${marker}`,
        },
      }).data,
    ).toEqual({ "url.full": "https://app.example.invalid/dashboard/skills" });
    const other = {
      request: {
        url: "/model-hub/skills/contexts/",
        query_string: [["search", "policy"]],
      },
    };
    expect(scrubSamlTelemetryEvent(other)).toEqual(other);
  });

  it("drops the library search text from every URL field of an event and of Replay", () => {
    const marker = "synthetic-private-name";
    const pageUrl = `https://app.example.invalid/dashboard/skills?search=${marker}&tag=support`;
    const keptUrl = "https://app.example.invalid/dashboard/skills?tag=support";
    const listUrl = `/model-hub/skills/?search=${marker}&page=2`;
    const event = {
      type: "transaction",
      transaction: `/dashboard/skills?search=${marker}`,
      request: { url: pageUrl, method: "GET" },
      breadcrumbs: [
        { category: "navigation", data: { from: pageUrl, to: keptUrl } },
        { category: "fetch", data: { method: "GET", url: listUrl } },
        { category: "console", message: `GET ${listUrl}` },
      ],
      spans: [
        {
          op: "browser.load",
          description: pageUrl,
          data: { "url.full": pageUrl },
        },
      ],
      contexts: { trace: { op: "pageload", description: pageUrl } },
    };
    const original = JSON.stringify(event);
    const safe = scrubSamlTelemetryEvent(event);
    expect(JSON.stringify(safe)).not.toContain(marker);
    expect(safe.request).toEqual({ url: keptUrl, method: "GET" });
    expect(safe.transaction).toBe("/dashboard/skills");
    expect(safe.breadcrumbs[1].data).toEqual({
      method: "GET",
      url: "/model-hub/skills/?page=2",
    });
    expect(safe.breadcrumbs[2].message).toBe("GET /model-hub/skills/?page=2");
    expect(JSON.stringify(event)).toBe(original);

    // Replay sends the page URLs it saw and its own page records.
    const replay = samlUrlPrivacyIntegration().processEvent({
      type: "replay_event",
      urls: [pageUrl],
    });
    expect(replay.urls).toEqual([keptUrl]);
    const meta = scrubSamlRecordingEvent({
      type: 4,
      data: { href: pageUrl, width: 1280, height: 720 },
    });
    expect(meta.data).toEqual({ href: keptUrl, width: 1280, height: 720 });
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

  // AuthGuard sends a signed-out visit to the sign-in page with the page's
  // path and query in returnTo.
  const signInUrl = (returnTo) =>
    `/auth/jwt/login?${new URLSearchParams({ returnTo })}`;

  it.each([
    [
      signInUrl("/dashboard/skills?search=acme%20merger&tag=ops"),
      "/auth/jwt/login",
    ],
    [
      `https://app.example.invalid${signInUrl("/dashboard/skills/?tag=ops&Search=acme-merger")}&utm_source=mail`,
      "https://app.example.invalid/auth/jwt/login?utm_source=mail",
    ],
    [
      "GET /auth/jwt/login?utm_source=mail&returnTo=%2Fdashboard%2Fskills%3Fsearch%3Dacme-merger",
      "GET /auth/jwt/login?utm_source=mail",
    ],
    [
      "/auth/jwt/login?next=https%3A%2F%2Fapp.example.invalid%2Fmodel-hub%2Fskills%2F%3Fsearch%3Dacme-merger#ordinary",
      "/auth/jwt/login#ordinary",
    ],
  ])("drops a return URL with library search: %s", (input, expected) => {
    expect(scrubProtocolUrl(input)).toBe(expected);
    expect(scrubProtocolUrl(expected)).toBe(expected);
  });

  it("drops a return URL with library search behind a malformed outer path", () => {
    const value = `/auth/jwt/login%ZZ?${new URLSearchParams({
      returnTo: "/dashboard/skills?search=acme-merger",
    })}`;
    expect(scrubProtocolUrl(value)).not.toContain("acme-merger");
  });

  it.each([
    signInUrl("/dashboard/observe?search=policy"),
    signInUrl("/dashboard/skills/skill-1?search=policy"),
    signInUrl("/dashboard/skills?tag=ops"),
    `Redirecting to ${signInUrl("/dashboard/observe?search=policy")}`,
    "Navigating to /dashboard/observe?search=policy",
    "Navigating to /dashboard/skills?tag=support",
  ])("keeps text and return URLs without library search: %s", (value) => {
    expect(scrubProtocolUrl(value)).toBe(value);
    const crumb = { category: "console", message: value };
    expect(scrubSamlBreadcrumb(crumb)).toEqual(crumb);
  });

  it("drops a sign-in return URL with the library search text from breadcrumbs, spans, events and Replay URLs", () => {
    const loginPath = signInUrl("/dashboard/skills?search=acme-merger&tag=ops");
    const loginUrl = `https://app.example.invalid${loginPath}`;
    const keptUrl = "https://app.example.invalid/auth/jwt/login";
    const crumb = {
      category: "navigation",
      data: { from: "/dashboard/observe", to: loginPath },
    };
    const event = scrubSamlTelemetryEvent({
      request: { url: loginUrl, method: "GET" },
      breadcrumbs: [crumb],
      spans: [
        {
          op: "navigation",
          description: loginPath,
          data: { "url.full": loginUrl },
        },
      ],
      urls: [loginUrl],
    });
    expect(event.request).toEqual({ url: keptUrl, method: "GET" });
    expect(event.breadcrumbs[0].data).toEqual({
      from: "/dashboard/observe",
      to: "/auth/jwt/login",
    });
    expect(event.spans[0]).toEqual({
      op: "navigation",
      description: "/auth/jwt/login",
      data: { "url.full": keptUrl },
    });
    expect(event.urls).toEqual([keptUrl]);
    expect(JSON.stringify(event)).not.toContain("acme-merger");
    expect(crumb.data.to).toBe(loginPath);

    // A query recorded without its URL is checked on its own.
    const returnTo = "/dashboard/skills?search=acme-merger";
    const lone = {
      "http.query": new URLSearchParams({ returnTo }).toString(),
      "http.method": "GET",
    };
    expect(scrubSamlSpan({ data: lone }).data).toEqual({
      "http.method": "GET",
    });
    const request = {
      url: "/auth/jwt/login",
      query_string: [["returnTo", returnTo]],
    };
    expect(scrubSamlTelemetryEvent({ request }).request).toEqual({
      url: "/auth/jwt/login",
    });
    const otherQuery = new URLSearchParams({
      returnTo: "/dashboard/observe?search=policy",
    }).toString();
    const kept = { data: { "http.query": otherQuery } };
    expect(scrubSamlSpan(kept)).toEqual(kept);
  });

  it.each([
    "Navigating to /dashboard/skills?search=acme-merger",
    "Request failed: https://api.example.invalid/model-hub/skills/?page=2&search=acme-merger",
    `Redirecting to ${signInUrl("/dashboard/skills?search=acme-merger")}`,
    // Fully encoded, the URL is found one decoding level deep.
    "Cannot navigate to %2Fdashboard%2Fskills%3Fsearch%3Dacme-merger",
  ])("filters text naming a library search: %s", (message) => {
    expect(scrubProtocolUrl(message)).toBe("[Filtered protocol URL]");
    const crumb = scrubSamlBreadcrumb({ category: "console", message });
    expect(crumb.message).toBe("[Filtered protocol URL]");
    const event = {
      message,
      exception: { values: [{ type: "Error", value: message }] },
    };
    expect(scrubSamlTelemetryEvent(event)).toEqual({
      message: "[Filtered protocol URL]",
      exception: {
        values: [{ type: "Error", value: "[Filtered protocol URL]" }],
      },
    });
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
