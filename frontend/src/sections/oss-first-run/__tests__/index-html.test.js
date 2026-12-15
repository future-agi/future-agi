import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { cwd } from "node:process";
import { runInNewContext } from "node:vm";
import { JSDOM } from "jsdom";
import { createElement } from "react";
import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import { render } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import {
  ONE_TIME_PARAM_PREFIXES,
  ONE_TIME_PARAMS,
  PAGE_PARAMS,
  pageParamEntries,
  TAG_MANAGER_PARAMS,
} from "src/utils/analytics-url";

// The page every self-hosted user loads first, before any React code runs.
const indexHtmlSource = readFileSync(resolve(cwd(), "index.html"), "utf8");

// Vite's %ENV% substitution in index.html: a key the build defines is
// replaced, any other is left as is.
const build = (env) =>
  indexHtmlSource.replace(/%(\S+?)%/g, (text, key) =>
    key in env ? env[key] : text,
  );

const GOOGLE_HOST = /google\.com|gstatic\.com|googletagmanager\.com/;

const urlsIn = (document) =>
  [...document.querySelectorAll("[src], [href]")].map(
    (el) => el.getAttribute("src") || el.getAttribute("href"),
  );

// Every URL the page asks for once its inline scripts ran, plus what a
// browser without JavaScript fetches: parsed with scripting off, <noscript>
// content is markup.
function googleUrls(env, url) {
  const html = build(env);
  const withScripts = new JSDOM(html, {
    runScripts: "dangerously",
    ...(url && { url }),
  });
  const withoutScripts = new JSDOM(html);
  const urls = new Set([
    ...urlsIn(withScripts.window.document),
    ...urlsIn(withoutScripts.window.document),
  ]);
  return [...urls].filter((url) => GOOGLE_HOST.test(url));
}

const origin = "https://app.example.test";
const taggedBuild = { VITE_GTM_ID: "GTM-TEST" };

// index.html's address check, from one document whose scripts ran.
const addressAllowed = new JSDOM(build({}), {
  runScripts: "dangerously",
  url: `${origin}/`,
}).window.__analyticsUrlAllowed;

// A literal array in index.html's address check (`var <name> = [...];`),
// evaluated on its own.
const inlineArray = (name) => {
  const match = indexHtmlSource.match(
    new RegExp(`var ${name} = (\\[[\\s\\S]*?\\]);\\s`),
  );
  if (!match) throw new Error(`index.html has no ${name} list`);
  return runInNewContext(`(${match[1]})`);
};

// Pages of each PAGE_PARAMS entry: every MCP route, the workspace page, path
// prefixes, capitals, trailing slashes, encoded slashes and double slashes.
const PAGE_PATHS = {
  "support-sign-in": ["/sos", "/sos/", "/SOS", "/sos//", "/%73os"],
  "mcp-authorization": [
    "/api/mcp/oauth/approve-info/",
    "/mcp/authorize",
    "/console/mcp/authorize/",
    "/mcp/oauth/authorize/",
    "/mcp/oauth/approve",
    "/mcp/oauth/consent/",
    "/backend/v1/mcp/oauth/token/",
    "/MCP/OAuth/Token",
    "/mcp%2Fauthorize",
    "/mcp//oauth//token/",
  ],
  "sso-callback": [
    "/backend/saml2_auth/complete/",
    "/saml2_auth/github/callback/",
    "/saml2_auth",
    "/SAML2_AUTH/complete/",
    "/%53AML2_auth/complete/",
    "/backend/saml2_auth%2Fcomplete/",
    "/backend//saml2_auth//complete/",
  ],
  "connector-callback": [
    "/falcon-ai/mcp-connectors/c-1/oauth/callback/",
    "/mcp-connectors/oauth/callback",
    "/integrations/slack/callback",
    "/Falcon-AI/MCP-Connectors/c-1/OAuth/Callback",
    "/Integrations/Slack/Callback/",
    "/integrations%2Fslack%2Fcallback",
    "/mcp-connectors%2Fc-1%2Foauth%2Fcallback",
    "/falcon-ai//mcp-connectors//c-1//oauth//callback//",
  ],
  "github-install-return": [
    "/dashboard/settings/workspace/ws-1/integrations",
    "/dashboard/settings/workspace/ws-1/integrations/",
    "/dashboard/settings/integrations",
    "/dashboard/settings/integrations/",
    "/Dashboard/Settings/Integrations",
    "/dashboard/settings/WORKSPACE/ws-1/Integrations/",
    "/dashboard%2Fsettings%2Fintegrations",
    "/dashboard//settings//workspace//ws-1//integrations",
  ],
};

// Paths close to those pages that belong to none of them.
const NEAR_MISS_PATHS = [
  "/sosx",
  "/sos/x",
  "/dashboard/sos",
  "/mcp/authorize-help",
  "/mcp/authorize/x",
  "/xmcp/authorize",
  "/mcp/approve",
  "/mcp/oauth/tokens",
  "/mcp/oauth/token/x",
  "/mcp/oauth/settings",
  "/saml2_authentication/complete/",
  "/saml2/auth",
  "/integrations/slack",
  "/integrations/slack/callback/x",
  "/mcp-connectors/c-1/oauth",
  "/mcp-connectors/c-1/oauth/callback/x",
  "/dashboard/integrations",
  "/dashboard/settings/general",
  "/dashboard/settings/integrations/conn-1",
  "/dashboard/settings/workspace/integrations",
  "/dashboard/settings/workspace/ws-1/integrations/conn-1",
  // Encoded twice, or a slash encoded inside the workspace id: both copies
  // decode a path once and split it on its slashes.
  "/mcp%252Fauthorize",
  "/saml2_auth%252Fcomplete",
  "/integrations%252Fslack%252Fcallback",
  "/dashboard/settings/workspace/ws%2F1/integrations",
];

// The path index.html's check reads a page's pattern against (`restriction`):
// the address's path, percent-decoded once, with repeated slashes as one.
const indexHtmlPath = (pathname) =>
  decodeURIComponent(pathname).replace(/\/{2,}/g, "/");
const consent = "/mcp/authorize?request_id=example";
const loginReturningTo = (path) =>
  `/auth/jwt/login?${new URLSearchParams({ returnTo: path })}`;
const googleUrlsIn = (document) =>
  urlsIn(document).filter((url) => GOOGLE_HOST.test(url));

// Run the shipped head scripts in source order, without fetching resources.
// JSDOM implements same-document history, not document navigation. A fixture
// can also supply the missing native storage-serialization step before capture.
function runHead(path, beforeTag, env = taggedBuild, beforeHead) {
  const dom = new JSDOM(build(env), { url: new URL(path, origin).href });
  const { document, history } = dom.window;
  beforeHead?.(dom.window);
  const location = {
    get href() {
      return dom.window.location.href;
    },
    assign: vi.fn(),
    replace: vi.fn(),
    reload: vi.fn(),
  };
  const window = {
    history,
    location,
    addEventListener: dom.window.addEventListener.bind(dom.window),
  };
  const context = { window, document, URL, URLSearchParams };
  for (const script of document.head.querySelectorAll("script:not([src])")) {
    if (script.id === "google-tag-manager") beforeTag?.(window, dom);
    runInNewContext(script.textContent, context);
  }
  return { window, document, dom };
}

// JSDOM retains the input reference instead of serializing History state. Use
// a real clone for fixture data at the native boundary, not in the shipped guard.
function serializeFixtureState({ history }) {
  for (const method of ["pushState", "replaceState"]) {
    const native = history[method];
    history[method] = function (state, ...rest) {
      return Reflect.apply(native, this, [structuredClone(state), ...rest]);
    };
  }
}

describe("index.html third-party requests", () => {
  it("contacts no Google host when the build sets no key", () => {
    expect(googleUrls({})).toEqual([]);
  });

  it("contacts no Google host when the keys are set but empty", () => {
    expect(googleUrls({ VITE_GTM_ID: "", VITE_GOOGLE_SITE_KEY: "" })).toEqual(
      [],
    );
  });

  it("loads Tag Manager when the build sets VITE_GTM_ID", () => {
    expect(googleUrls({ VITE_GTM_ID: "GTM-TEST" })).toEqual([
      "https://www.googletagmanager.com/gtm.js?id=GTM-TEST",
    ]);
  });

  it.each([
    "https://app.example.test/auth/jwt/verify/uuid-1/token-1",
    "https://app.example.test/AUTH/JWT/VERIFY/uuid-1/token-1",
    "https://app.example.test/auth/jwt/invitation/accept/uuid-1/token-1",
    "https://app.example.test/auth/jwt/invitation/set-password/uuid-1/token-1",
    "https://app.example.test/shared/token-1",
    "https://app.example.test/sos",
    "https://app.example.test/sos/",
    "https://app.example.test/dashboard?sso_token=a&refresh_token=b",
    "https://app.example.test/dashboard?access_token=a",
    "https://app.example.test/auth/jwt/login#access_token=a",
    "https://app.example.test/mcp/consent?code=a",
    "https://app.example.test/%73hared/token-1",
    "https://app.example.test//shared/token-1",
    "https://app.example.test/auth/jwt/%76erify/uuid-1/token-1",
    // The OpenID token, and any marketplace sign-up name (onboarding_*), in
    // the query or the fragment.
    "https://app.example.test/dashboard?id_token=a",
    "https://app.example.test/auth/jwt/login#id_token=a",
    "https://app.example.test/auth/jwt/register?onboarding_partner_token=a",
    "https://app.example.test/auth/jwt/register#ONBOARDING_PARTNER_TOKEN=a",
    // Authorization values on the MCP OAuth routes, also under a path prefix,
    // and the GitHub install return's state.
    "https://app.example.test/mcp/oauth/consent/?state=a",
    "https://app.example.test/api/mcp/oauth/approve-info/?request_id=a",
    "https://app.example.test/console/mcp/authorize?request_id=a",
    "https://app.example.test/dashboard/settings/integrations?github=complete&state=a&installation_id=1",
    "https://app.example.test/dashboard/settings/workspace/ws-1/integrations?github=complete&state=a",
  ])("does not load Tag Manager on %s", (url) => {
    expect(googleUrls({ VITE_GTM_ID: "GTM-TEST" }, url)).toEqual([]);
  });

  it.each([
    "https://app.example.test/auth/jwt/login",
    "https://app.example.test/auth/jwt/verify",
    "https://app.example.test/dashboard/develop?utm_source=x",
    "https://app.example.test/sosx",
    "https://app.example.test/auth/jwt/register?onboarding=1",
    "https://app.example.test/dashboard/settings/integrations?github=complete&installation_id=1",
  ])("loads Tag Manager on %s", (url) => {
    expect(googleUrls({ VITE_GTM_ID: "GTM-TEST" }, url)).toEqual([
      "https://www.googletagmanager.com/gtm.js?id=GTM-TEST",
    ]);
  });

  it.each([
    ["registration", "/auth/jwt/register?onboarding_token=example"],
    [
      "alternate registration",
      "/auth/jwt/register?onboarding_gcp_token=example",
    ],
    ["forwarded sign-in", "/auth/jwt/login?onboarding_token="],
    ["fragment parameter", "/auth/jwt/register#onboarding_gcp_token=example"],
    [
      "registration return",
      "/auth/jwt/login?returnTo=%2Fauth%2Fjwt%2Fregister%3Fonboarding_token%3Dexample",
    ],
    ["authorization consent", consent],
    ["legacy authorization consent", "/mcp/authorize?client_id=example"],
    ["consent return", loginReturningTo(consent)],
    ["encoded consent return", loginReturningTo(encodeURIComponent(consent))],
  ])("leaves tags off for %s", (_name, path) => {
    const { window, document } = runHead(path);
    expect(window.__analyticsAllowedAtLoad).toBe(false);
    expect(window.__analyticsUrlAllowed(window.location.href)).toBe(false);
    expect(window.dataLayer).toBeUndefined();
    expect(googleUrlsIn(document)).toEqual([]);
  });

  it("loads Tag Manager for ordinary registration and safe return destinations", () => {
    expect(
      googleUrls(
        taggedBuild,
        `${origin}/auth/jwt/register?returnTo=%2Fdashboard`,
      ),
    ).toEqual(["https://www.googletagmanager.com/gtm.js?id=GTM-TEST"]);
  });

  it("does not enable tags when callback cleanup makes the address eligible", () => {
    const { window, document } = runHead("/auth/jwt/login?saml_code=example");
    expect(window.location.href).toBe(`${origin}/auth/jwt/login`);
    expect(window.__analyticsUrlAllowed(window.location.href)).toBe(true);
    expect(window.__analyticsAllowedAtLoad).toBe(false);
    expect(googleUrlsIn(document)).toEqual([]);
  });

  it("rechecks the current address before Tag Manager starts", () => {
    const { window, document } = runHead("/dashboard", (_window, dom) => {
      dom.reconfigure({
        url: `${origin}/auth/jwt/register?onboarding_gcp_token=example`,
      });
    });
    expect(window.__analyticsAllowedAtLoad).toBe(true);
    expect(window.__analyticsUrlAllowed(window.location.href)).toBe(false);
    expect(googleUrlsIn(document)).toEqual([]);
  });

  it.each(["__authHandoffScrubFailed", "__authLateMarkerScrubFailed"])(
    "keeps tags off when address cleanup reports %s",
    (flag) => {
      const { window, document } = runHead("/dashboard", (page) => {
        page[flag] = true;
      });
      expect(window.__analyticsUrlAllowed(window.location.href)).toBe(false);
      expect(googleUrlsIn(document)).toEqual([]);
    },
  );

  it.each(["pushState", "replaceState"])(
    "uses a new document for registration via %s",
    (method) => {
      const { window } = runHead("/auth/jwt/login");
      const target = "/auth/jwt/register?onboarding_token=example";
      window.history[method](null, "", target);
      expect(window.location.replace).toHaveBeenCalledWith(origin + target);
      expect(window.location.href).toBe(`${origin}/auth/jwt/login`);
    },
  );

  it("opens the root router's stored post-login destination in a fresh document", () => {
    const { dom, window } = runHead("/");
    dom.window.localStorage.setItem("redirectUrl", consent);
    const view = render(
      createElement(
        BrowserRouter,
        { window: dom.window },
        createElement(
          Routes,
          null,
          createElement(Route, {
            path: "/",
            element: createElement(Navigate, {
              to: dom.window.localStorage.getItem("redirectUrl"),
              replace: true,
            }),
          }),
          createElement(Route, {
            path: "/mcp/authorize",
            element: "Consent fixture",
          }),
        ),
      ),
    );
    expect(window.location.replace).toHaveBeenCalledWith(origin + consent);
    expect(window.location.href).toBe(`${origin}/`);
    expect(view.queryByText("Consent fixture")).toBeNull();
  });

  it.each([
    ["pushState", consent],
    ["pushState", loginReturningTo(consent)],
    ["replaceState", loginReturningTo(encodeURIComponent(consent))],
    ["replaceState", loginReturningTo("%2Fexample%")],
  ])("keeps %s tag-free for %s", (method, target) => {
    const { window } = runHead("/dashboard");
    window.history[method]({ step: 1 }, "", target);
    expect(window.location.replace).toHaveBeenCalledWith(origin + target);
    expect(window.location.href).toBe(`${origin}/dashboard`);
    const arrival = runHead(window.location.replace.mock.calls[0][0]);
    expect(arrival.window.__analyticsAllowedAtLoad).toBe(false);
    expect(googleUrlsIn(arrival.document)).toEqual([]);
  });

  it("restores the previous replace state if navigation throws", () => {
    const { window } = runHead("/");
    window.history.replaceState({ previous: true }, "", "/");
    window.location.replace.mockImplementationOnce(() => {
      throw new Error("Navigation unavailable");
    });
    expect(() =>
      window.history.replaceState({ next: true }, "", consent),
    ).toThrow("Navigation unavailable");
    expect(window.history.state).toEqual({ previous: true });
    expect(window.location.href).toBe(`${origin}/`);
  });

  it.each(["pushState", "replaceState"])(
    "guards URL objects from another realm via %s",
    (method) => {
      const { dom, window } = runHead("/dashboard");
      const { history } = window;
      // The ordinary call still goes through; only the guarded one gets a document.
      history[method]({ old: true }, "", new dom.window.URL("/before", origin));
      expect(window.location.href).toBe(`${origin}/before`);
      expect(window.location.replace).not.toHaveBeenCalled();
      const previousLength = history.length;
      expect(
        history[method](
          { next: true },
          "",
          new dom.window.URL(consent, origin),
        ),
      ).toBeUndefined();
      expect(history.length).toBe(
        previousLength + (method === "pushState" ? 1 : 0),
      );
      expect(window.location.href).toBe(`${origin}/before`);
      expect(window.location.replace).toHaveBeenCalledWith(origin + consent);
    },
  );

  it.each(["pushState", "replaceState"])(
    "validates storage state before a fresh document via %s",
    async (method) => {
      const { window } = runHead(
        "/before",
        undefined,
        taggedBuild,
        serializeFixtureState,
      );
      const { history } = window;
      history.replaceState({ old: true }, "", "/before");
      history.pushState({ forward: true }, "", "/forward");
      history.back();
      await vi.waitFor(() => expect(history.state).toEqual({ old: true }));
      expect(() =>
        history[method]({ nested: [() => {}] }, "", new URL(consent, origin)),
      ).toThrow(expect.objectContaining({ name: "DataCloneError" }));
      expect(window.location.replace).not.toHaveBeenCalled();
      expect(window.location.assign).not.toHaveBeenCalled();
      expect(window.location.href).toBe(`${origin}/before`);
      expect(history.state).toEqual({ old: true });
      expect(history.length).toBe(2);
      history.forward();
      await vi.waitFor(() => expect(history.state).toEqual({ forward: true }));
    },
  );

  it.each(["pushState", "replaceState"])(
    "performs caller conversions once and in order via %s",
    (method) => {
      const { window } = runHead(
        "/dashboard",
        undefined,
        taggedBuild,
        serializeFixtureState,
      );
      const calls = [];
      const text = (name, value) => ({
        [Symbol.toPrimitive](hint) {
          calls.push(`${name}:${hint}`);
          return value;
        },
      });
      const state = {
        get step() {
          calls.push("state");
          return 1;
        },
      };
      window.location.replace.mockImplementation(() => {
        calls.push("navigate");
      });
      window.history[method](state, text("title", ""), text("url", consent));
      expect(calls).toEqual([
        "title:string",
        "url:string",
        "state",
        "navigate",
      ]);
      expect(window.location.href).toBe(`${origin}/dashboard`);
    },
  );

  it.each(["pushState", "replaceState"])(
    "preserves receiver, title and nullable URL semantics via %s",
    (method) => {
      const { window } = runHead("/before");
      const toString = vi.fn(() => consent);
      const value = { toString };
      const update = window.history[method];
      expect(() => update.call({}, null, value, value)).toThrow();
      expect(() =>
        update.call(window.history, null, Symbol("title"), value),
      ).toThrow();
      expect(() =>
        update.call(window.history, null, "", Symbol("url")),
      ).toThrow();
      expect(toString).not.toHaveBeenCalled();
      for (const url of [null, undefined]) {
        window.history[method]({ updated: true }, "", url);
        expect(window.location.href).toBe(`${origin}/before`);
        expect(window.history.state).toEqual({ updated: true });
      }
      expect(window.location.replace).not.toHaveBeenCalled();
    },
  );

  it("keeps the pre-push entry and its state when staging a guarded slot", async () => {
    const { window } = runHead("/before");
    const { history } = window;
    history.replaceState({ before: true }, "", "/before");
    history.pushState({ slot: true }, "", consent);
    expect(window.location.replace).toHaveBeenCalledWith(origin + consent);
    history.back();
    await vi.waitFor(() => expect(history.state).toEqual({ before: true }));
    expect(window.location.href).toBe(`${origin}/before`);
    history.forward();
    await vi.waitFor(() => expect(history.state).toEqual({ slot: true }));
    // The stub never commits the replacement document, so the safe slot is visible.
    expect(window.location.href).toBe(`${origin}/before`);
  });

  it("does not turn a guarded fragment-only replacement into an in-place hash change", () => {
    const { window } = runHead("/auth/jwt/register");
    window.history.replaceState(null, "", "#onboarding_token=fixture");
    const [target] = window.location.replace.mock.calls[0];
    expect(target).toBe(`${origin}/auth/jwt/register#onboarding_token=fixture`);
    expect(window.location.href.split("#")[0]).not.toBe(target.split("#")[0]);
    expect(window.location.href).not.toContain("onboarding_token");
  });

  it("starts a fresh document on traversal into guarded registration", () => {
    const { window, dom } = runHead("/dashboard");
    dom.reconfigure({
      url: `${origin}/auth/jwt/register?onboarding_token=example`,
    });
    dom.window.dispatchEvent(new dom.window.PopStateEvent("popstate"));
    expect(window.location.reload).toHaveBeenCalledOnce();
  });

  it.each([consent, loginReturningTo(encodeURIComponent(consent))])(
    "starts fresh before routing back or forward to %s",
    async (target) => {
      // Create the entries before tags start, then traverse with tags active.
      const { window, dom } = runHead("/first", ({ history }) => {
        history.pushState({ step: 1 }, "", target);
        history.pushState({ step: 2 }, "", "/last");
      });
      const laterListener = vi.fn();
      dom.window.addEventListener("popstate", laterListener);
      window.history.back();
      await vi.waitFor(() =>
        expect(window.location.reload).toHaveBeenCalledTimes(1),
      );
      expect(window.location.href).toBe(origin + target);
      expect(laterListener).not.toHaveBeenCalled();

      window.history.back();
      await vi.waitFor(() => expect(laterListener).toHaveBeenCalledTimes(1));
      expect(window.location.href).toBe(`${origin}/first`);

      window.history.forward();
      await vi.waitFor(() =>
        expect(window.location.reload).toHaveBeenCalledTimes(2),
      );
      expect(window.location.href).toBe(origin + target);
      expect(laterListener).toHaveBeenCalledTimes(1);
    },
  );

  it.each([
    ["/", {}],
    [loginReturningTo(consent), taggedBuild],
  ])("keeps consent in-app when no tag started on %s", (start, env) => {
    const { window } = runHead(start, undefined, env);
    window.history.replaceState({ step: 1 }, "", consent);
    expect(window.location.href).toBe(origin + consent);
    expect(window.history.state).toEqual({ step: 1 });
    expect(window.location.replace).not.toHaveBeenCalled();
  });

  it.each([
    ["pushState", "/auth/jwt/register"],
    ["replaceState", loginReturningTo("/mcp/authorize-help")],
  ])("preserves ordinary %s navigation to %s", (method, target) => {
    const { window } = runHead("/auth/jwt/login");
    window.history[method]({ step: 1 }, "", target);
    expect(window.location.href).toBe(origin + target);
    expect(window.history.state).toEqual({ step: 1 });
    expect(window.location.assign).not.toHaveBeenCalled();
    expect(window.location.replace).not.toHaveBeenCalled();
  });

  it("keeps marketplace routing in-app in a document that never started tags", () => {
    const { window } = runHead("/auth/jwt/login?onboarding_gcp_token=example");
    const target = "/auth/jwt/register?onboarding_gcp_token=example";
    window.history.replaceState(null, "", target);
    expect(window.location.href).toBe(origin + target);
    expect(window.location.replace).not.toHaveBeenCalled();
  });

  it("keeps ordinary OSS history behavior when analytics is unconfigured", () => {
    const { window } = runHead("/auth/jwt/login", undefined, {});
    const target = "/auth/jwt/register?onboarding_token=example";
    window.history.pushState({ step: 1 }, "", target);
    expect(window.location.href).toBe(origin + target);
    expect(window.history.state).toEqual({ step: 1 });
    expect(window.location.assign).not.toHaveBeenCalled();
  });

  it("leaves reCAPTCHA to the app when the build sets a site key", () => {
    expect(googleUrls({ VITE_GOOGLE_SITE_KEY: "site-key" })).toEqual([]);
  });
});

describe("index.html one-time sign-in names", () => {
  it("copies the one-time names and prefixes from analytics-url.js", () => {
    expect([...inlineArray("oneTimeParams")].sort()).toEqual(
      [...ONE_TIME_PARAMS].sort(),
    );
    expect([...inlineArray("oneTimePrefixes")]).toEqual([
      ...ONE_TIME_PARAM_PREFIXES,
    ]);
  });

  it("copies the names that keep Tag Manager off from analytics-url.js", () => {
    expect([...inlineArray("tagParams")].sort()).toEqual(
      [...TAG_MANAGER_PARAMS].sort(),
    );
  });

  it.each(TAG_MANAGER_PARAMS)(
    "does not load Tag Manager for %s on any page",
    (name) => {
      for (const url of [
        `${origin}/dashboard/develop?${name}=a`,
        `${origin}/dashboard/develop#${name}=a`,
        `${origin}/dashboard/develop?${name.toUpperCase()}=a`,
      ]) {
        expect(googleUrls(taggedBuild, url)).toEqual([]);
      }
    },
  );

  it("copies each page's own parameters from analytics-url.js", () => {
    const byId = (entries) =>
      Object.fromEntries(entries.map(({ id, params }) => [id, [...params]]));
    expect(byId(inlineArray("pageParams"))).toEqual(byId(PAGE_PARAMS));
  });

  // Each copy reads the path of the address: analytics-url.js as the URL
  // parser gives it, index.html as indexHtmlPath reads it.
  const pathnameOf = (path) => new URL(path, origin).pathname;
  const idsOf = (path) =>
    pageParamEntries(pathnameOf(path)).map(({ id }) => id);
  const pagePatterns = () =>
    Object.fromEntries(
      inlineArray("pageParams").map(({ id, path }) => [id, path]),
    );

  it("matches the same pages with each path pattern as analytics-url.js", () => {
    const patterns = pagePatterns();
    const samples = [...Object.values(PAGE_PATHS).flat(), ...NEAR_MISS_PATHS];

    expect(Object.keys(PAGE_PATHS).sort()).toEqual(
      PAGE_PARAMS.map(({ id }) => id).sort(),
    );
    expect(NEAR_MISS_PATHS.filter((path) => idsOf(path).length)).toEqual([]);
    for (const [id, paths] of Object.entries(PAGE_PATHS)) {
      for (const path of paths) {
        expect([path, idsOf(path)]).toEqual([path, [id]]);
      }
    }
    for (const { id } of PAGE_PARAMS) {
      for (const path of samples) {
        const indexPath = indexHtmlPath(pathnameOf(path));
        expect([id, path, patterns[id].test(indexPath)]).toEqual([
          id,
          path,
          idsOf(path).includes(id),
        ]);
      }
    }
  });

  it("reads a path that repeats the connector segment many times", () => {
    const pattern = pagePatterns()["connector-callback"];
    const repeated = "/mcp-connectors".repeat(100000);
    for (const [path, matches] of [
      [`${repeated}/oauth/callback`, true],
      [`${repeated}/oauth/x`, false],
      [`${repeated}/`, false],
    ]) {
      expect(pattern.test(path)).toBe(matches);
      expect(idsOf(path)).toEqual(matches ? ["connector-callback"] : []);
      expect(addressAllowed(`${origin}${path}?state=a`)).toBe(!matches);
    }
  });

  it.each([
    ...ONE_TIME_PARAMS,
    ...ONE_TIME_PARAM_PREFIXES.map((prefix) => `${prefix}partner_token`),
  ])(
    "keeps tags off for %s in the query, the fragment, capitals and encoded",
    (name) => {
      for (const url of [
        `${origin}/dashboard?${name}=a`,
        `${origin}/dashboard#${name}=a`,
        `${origin}/dashboard?${name.toUpperCase()}=a`,
        `${origin}/dashboard?${name.replace("_", "%5F")}=a`,
      ]) {
        expect(addressAllowed(url)).toBe(false);
      }
    },
  );

  it.each(PAGE_PARAMS.map(({ id, params }) => [id, params]))(
    "keeps tags off for each of the %s page's own parameters",
    (id, params) => {
      expect(PAGE_PATHS[id]).toBeDefined();
      for (const path of PAGE_PATHS[id]) {
        for (const name of params) {
          const url = `${origin}${path}?${name}=a`;
          expect([url, addressAllowed(url)]).toEqual([url, false]);
        }
      }
    },
  );

  it.each([
    "/mcp/oauth/token/?state=a",
    "/backend/v1/mcp/authorize/?state=a",
    "/integrations/slack/callback/?state=a",
    "/saml2_auth/github/callback/?c=a",
    "/dashboard/settings/integrations/?state=a",
    "/dashboard/settings/workspace/ws-1/integrations?state=a",
  ])("keeps tags off for %s", (path) => {
    expect(addressAllowed(`${origin}${path}`)).toBe(false);
  });

  it.each([
    "/mcp/oauth/consent/?state=S",
    "/api/mcp/oauth/approve-info/?request_id=S",
    "/saml2_auth/complete/?token=S",
    "/dashboard/settings/workspace/ws-1/integrations?state=S",
  ])("classes a sign-in return to %s as a new document", (page) => {
    const { window } = runHead("/auth/jwt/login");
    const target = loginReturningTo(page);
    // The page itself only keeps tags off; a return to it needs a new
    // document, as a return to registration or consent does.
    expect(window.__analyticsUrlAllowed(origin + page)).toBe(false);
    expect(window.__analyticsNeedsFreshDocument(origin + page)).toBe(false);
    expect(window.__analyticsNeedsFreshDocument(origin + target)).toBe(true);
    window.history.pushState(null, "", target);
    expect(window.location.replace).toHaveBeenCalledWith(origin + target);
    expect(window.location.href).toBe(`${origin}/auth/jwt/login`);
  });

  it.each([
    "/dashboard/gateway/logs?request_id=req-1",
    "/dashboard/develop?state=open&c=3",
    "/dashboard/settings/integrations/conn-1?state=open",
    "/dashboard/settings/workspace/ws-1/integrations/conn-1?state=open",
    "/dashboard/settings/general?state=open",
    "/mcp/authorize-help?state=open",
    "/mcp/oauth/tokens?state=open",
    "/auth/jwt/register?onboarding=1",
    "/auth/jwt/register?onboardingtoken=1",
  ])("leaves tags on for the ordinary address %s", (path) => {
    expect(addressAllowed(`${origin}${path}`)).toBe(true);
  });

  it("uses a new document for any marketplace sign-up name", () => {
    const { window } = runHead("/auth/jwt/login");
    const target = "/auth/jwt/register?onboarding_partner_token=example";
    window.history.pushState(null, "", target);
    expect(window.location.replace).toHaveBeenCalledWith(origin + target);
    expect(window.location.href).toBe(`${origin}/auth/jwt/login`);
  });
});

describe("index.html hash routes, anchor queries, and forwarding variants", () => {
  const origin = "https://app.example.test";
  it.each([
    "/dashboard#tab?id_token=example-token",
    "/dashboard#tab?onboarding_partner_token=example-token",
    "/#/mcp/authorize?request_id=req-1",
    "/#!/mcp/authorize?request_id=req-1",
    "/auth/jwt/login?ReturnTo=%2Fmcp%2Fauthorize%3Frequest_id%3Dreq-1",
    "/auth/jwt/login?next=%2Fmcp%2Fauthorize%3Frequest_id%3Dreq-1",
    "/auth/jwt/login#returnTo=%2Fmcp%2Fauthorize%3Frequest_id%3Dreq-1",
    "/auth/jwt/login?returnTo=/dashboard&returnTo=%2Fmcp%2Fauthorize%3Frequest_id%3Dreq-1",
  ])("keeps tags off for %s", (path) => {
    expect(addressAllowed(`${origin}${path}`)).toBe(false);
  });
});

// Google, GitHub, Microsoft and SAML sign-in land with a one-time code in the
// fragment; src/auth/handoff-redeem.js exchanges it for the session.
const HANDOFF_CODE = "C".repeat(43);

describe("index.html sign-in handoff intake", () => {
  it("runs before the analytics policy, the URL guards, Tag Manager and the app", () => {
    const at = (marker) => indexHtmlSource.indexOf(marker);
    const intake = at('<script id="auth-handoff-intake">');
    expect(intake).toBeGreaterThan(at("<script data-omega-connect-intake>"));
    expect(intake).toBeLessThan(at('<script id="analytics-url-policy">'));
    expect(intake).toBeLessThan(at('<script id="saml-initial-marker-guard">'));
    expect(intake).toBeLessThan(at('<script id="google-tag-manager">'));
    expect(intake).toBeLessThan(at('src="/src/entry.js"'));
  });

  it.each([
    ["sso", "next=%2Fdashboard%2Fruns&is_new_user=true", "/dashboard/runs"],
    ["saml", "next=%2Fdashboard%2Fobserve&auth=saml", "/dashboard/observe"],
  ])(
    "removes a %s handoff before the analytics policy reads the address",
    (kind, rest, next) => {
      const { window } = runHead(
        `/dashboard/develop#handoff=${HANDOFF_CODE}&kind=${kind}&${rest}`,
      );
      expect(window.location.href).toBe(`${origin}/dashboard/develop`);
      // The arrival decision saw the address without the code.
      expect(window.__analyticsAllowedAtLoad).toBe(true);
      expect(Object.keys(window)).not.toContain("__authHandoff");
      expect(window.__authHandoff).toMatchObject({
        code: HANDOFF_CODE,
        kind,
        next,
      });
      expect(window.__authHandoff).toBeNull();
      expect(window.location.replace).not.toHaveBeenCalled();
    },
  );

  it.each([
    `${origin}/dashboard#handoff=${HANDOFF_CODE}&kind=sso`,
    `${origin}/dashboard?handoff=${HANDOFF_CODE}`,
  ])("treats %s as a sign-in address for analytics", (url) => {
    const { window } = runHead("/dashboard");
    expect(window.__analyticsUrlAllowed(url)).toBe(false);
  });

  it("holds no code and keeps tags off when the address cannot be replaced", () => {
    const { window, document } = runHead(
      `/dashboard/develop?tab=1#handoff=${HANDOFF_CODE}&kind=saml&auth=saml`,
      undefined,
      taggedBuild,
      ({ history }) => {
        history.replaceState = () => {
          throw new Error("History unavailable");
        };
      },
    );
    expect(window.__authHandoffScrubFailed).toBe(true);
    expect(window.location.replace).toHaveBeenCalledWith(
      `${origin}/dashboard/develop?tab=1`,
    );
    expect(window.__authHandoff).toBeUndefined();
    expect(window.__analyticsAllowedAtLoad).toBe(false);
    expect(window.dataLayer).toBeUndefined();
    expect(googleUrlsIn(document)).toEqual([]);
  });

  // A path that starts with // must stay on this origin: as a relative
  // address it would name another host.
  const doubleSlashPath = `${origin}//other.example.test/x`;

  it("keeps a //host path on this origin when it removes the code", () => {
    const { window } = runHead(
      `${doubleSlashPath}?tab=1#handoff=${HANDOFF_CODE}&kind=sso&keep=1`,
    );
    expect(window.location.href).toBe(`${doubleSlashPath}?tab=1#keep=1`);
    expect(window.__authHandoff).toMatchObject({ code: HANDOFF_CODE });
    expect(window.location.replace).not.toHaveBeenCalled();
  });

  it("reloads a //host path on this origin when the address cannot be replaced", () => {
    const { window } = runHead(
      `${doubleSlashPath}?tab=1#handoff=${HANDOFF_CODE}&kind=sso`,
      undefined,
      taggedBuild,
      ({ history }) => {
        history.replaceState = () => {
          throw new Error("History unavailable");
        };
      },
    );
    expect(window.__authHandoffScrubFailed).toBe(true);
    expect(window.location.replace).toHaveBeenCalledWith(
      `${doubleSlashPath}?tab=1`,
    );
  });

  it("holds new_org with the handoff instead of leaving it in the address", () => {
    const { window } = runHead(
      `/dashboard/develop#handoff=${HANDOFF_CODE}&kind=sso&new_org=true`,
    );
    expect(window.location.href).toBe(`${origin}/dashboard/develop`);
  });
});
