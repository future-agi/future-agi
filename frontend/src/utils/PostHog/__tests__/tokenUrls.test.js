import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PostHog } from "posthog-js/lib/src/posthog-core";
import { PostHogFeatureFlags } from "posthog-js/lib/src/posthog-featureflags";
import { HistoryAutocapture } from "posthog-js/lib/src/extensions/history-autocapture";
import { redactEventUrls, redactTokenUrl } from "../tokenUrls";

vi.mock("src/config-global", () => ({
  CURRENT_ENVIRONMENT: "production",
  POSTHOG_KEY: "phc_test",
  POSTHOG_HOST: "https://analytics.example.test",
}));
vi.mock("src/utils/logger", () => ({ default: { debug: vi.fn(), error: vi.fn() } }));

const mark = "synthetic-onetime-value";
const campaign = "utm_source=mail&gclid=keep%20this";
const exitReloadKey = "posthog.tokenRouteExitReload";
const exitHistoryStateKey = `${exitReloadKey}.historyState`;
let serial = 0;
const { pushState, replaceState } = window.history;
let listeners;

const bodies = (send, path) => send.mock.calls
  .filter(([req]) => new URL(req.url).pathname === path)
  .map(([req]) => req.data);

function watchPersistence() {
  const storage = vi.spyOn(Storage.prototype, "setItem");
  const cookies = vi.spyOn(Document.prototype, "cookie", "set");
  return () => {
    expect(JSON.stringify(storage.mock.calls)).not.toContain(mark);
    expect(JSON.stringify(cookies.mock.calls)).not.toContain(mark);
  };
}

// Exercise the pinned SDK writers and event builder, not a reimplementation
// of register_once or before_send. Stop at the transport boundary.
async function start(path, referrer = "", persistenceName = `url_test_${++serial}`, state = null) {
  window.history.pushState(state, "", path);
  vi.spyOn(document, "referrer", "get").mockReturnValue(referrer);
  const ph = new PostHog();
  const send = vi.spyOn(ph, "_send_request").mockImplementation(({ url, callback }) => {
    // Let initial flag loading and subsequent reloads complete on ordinary routes.
    const json = url.includes("/array/") ? { hasFeatureFlags: true } : { featureFlags: {} };
    callback?.({ statusCode: 200, json });
  });
  vi.doMock("posthog-js", () => ({ default: ph }));
  const init = ph.init.bind(ph);
  vi.spyOn(ph, "init").mockImplementation((key, config) => init(key, {
    ...config,
    persistence_name: persistenceName,
    disable_external_dependency_loading: true,
    __extensionClasses: { featureFlags: PostHogFeatureFlags, historyAutocapture: HistoryAutocapture },
    person_profiles: "always",
    request_batching: false,
  }));
  const { initPostHog } = await import("../posthog");
  initPostHog();
  return { ph, send };
}

// jsdom doesn't navigate. Keep its live URL for SDK reads and intercept navigation.
function watchReload() {
  const live = window.location;
  const navigate = vi.fn();
  vi.stubGlobal("location", new Proxy({}, {
    get: (_, key) => {
      if (key === "replace") return navigate;
      const value = live[key];
      return typeof value === "function" ? value.bind(live) : value;
    },
  }));
  return navigate;
}

function discardPage() {
  for (const args of listeners.mock.calls) window.removeEventListener(...args);
  listeners.mockClear();
  window.history.pushState = pushState;
  window.history.replaceState = replaceState;
  vi.unstubAllGlobals();
  vi.clearAllTimers();
}

beforeEach(() => {
  vi.resetModules();
  vi.useFakeTimers();
  listeners = vi.spyOn(window, "addEventListener");
  vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
});
afterEach(() => {
  discardPage();
  window.history.replaceState(null, "", "/");
  vi.restoreAllMocks();
  sessionStorage.removeItem(exitReloadKey);
  sessionStorage.removeItem(exitHistoryStateKey);
  localStorage.removeItem("utm_params");
  vi.useRealTimers();
});

describe("redact one-time tokens in analytics URLs", () => {
  it.each([
    [`/auth/jwt/verify/person/${mark}`, "/auth/jwt/verify/person/:token"],
    [`/auth/jwt/register?onboarding_token=${mark}`, "/auth/jwt/register?onboarding_token=[redacted]"],
  ])("retains first-touch and outbound attribution on %s", async (path, expected) => {
    const referrer = `https://ref.example.test/shared/${mark}?ref=home`;
    const ref = "https://ref.example.test/shared/:token?ref=home";
    const suffix = `${path.includes("?") ? "&" : "?"}${campaign}`;
    const checkWrites = watchPersistence();
    const { ph, send } = await start(path + suffix, referrer);
    expect(ph.config.persistence).toBe("memory");
    expect(ph.init.mock.lastCall[1].disable_session_recording).toBe(true);
    const clean = window.location.origin + expected + suffix;
    ph.capture("page", { example: 17 });
    expect(ph.get_property("$initial_person_info")).toEqual({ u: clean, r: ref });
    expect(ph.getSessionProperty("$referrer")).toBe(ref);
    checkWrites();
    const [event] = bodies(send, "/e/");
    expect(event.properties).toMatchObject({
      $current_url: clean, $referrer: ref, example: 17, utm_source: "mail", gclid: "keep this",
    });
    expect(event.$set_once).toMatchObject({ $initial_current_url: clean, $initial_referrer: ref });
    expect(JSON.stringify(event)).not.toContain(mark);
    expect(window.location.href).toContain(mark);

    window.history.pushState(null, "", `/shared/${mark}?view=grid`);
    ph.identify("synthetic-visitor", { role: "reviewer" });
    expect(send.mock.lastCall[0].data.properties).toMatchObject({
      $pathname: "/shared/:token",
      $current_url: `${location.origin}/shared/:token?view=grid`,
    });
    const replace = watchReload();
    window.history.pushState(null, "", "/dashboard");
    expect(replace).toHaveBeenCalledWith(`${location.origin}/dashboard`);
    ph.reloadFeatureFlags();
    vi.advanceTimersByTime(10);
    ph.featureFlags._callFlagsEndpoint(); // Exercise the body builder's guard, not just the debounce.
    expect(bodies(send, "/flags/")).toEqual([]);
    expect(JSON.stringify(bodies(send, "/e/"))).not.toContain(mark);
    checkWrites();
  });

  it.each(["/shared/landing-token", "/dashboard"])("redacts nested campaign links in the entire event on %s", async (path) => {
    const link = encodeURIComponent(`/shared/${mark}`);
    const { ph, send } = await start(`${path}?utm_source=${link}&gclid=${link}&utm_medium=weekly%20mail`);
    ph.capture("page");
    const events = bodies(send, "/e/");
    expect(events[0].properties).toMatchObject({
      utm_source: "/shared/:token", gclid: "/shared/:token", utm_medium: "weekly mail",
      $session_entry_utm_source: "/shared/:token", $session_entry_utm_medium: "weekly mail",
    });
    expect(events[0].$set_once).toMatchObject({
      utm_source: "/shared/:token", $initial_utm_source: "/shared/:token", $initial_utm_medium: "weekly mail",
    });
    expect(JSON.stringify(events)).not.toContain(mark);
  });

  it.each(["/auth/jwt/%6Cogin", "/auth/%6Awt/%72egister"])("protects storage and transport on %s", async (path) => {
    const checkWrites = watchPersistence();
    const { ph, send } = await start(`${path}?code=${mark}&view=a%20b`);
    const clean = `${location.origin}${path}?code=[redacted]&view=a%20b`;
    ph.capture("page");
    expect(ph.config.persistence).toBe("memory");
    const events = bodies(send, "/e/");
    expect(events[0].properties).toMatchObject({ $current_url: clean, $session_entry_url: clean });
    expect(JSON.stringify(events)).not.toContain(mark);
    checkWrites();
  });

  it("redacts identify properties and stored campaign links before the flags cache", async () => {
    localStorage.setItem("utm_params", `utm_source=%2Fshared%2F${mark}&utm_medium=weekly%20mail`);
    const checkWrites = watchPersistence();
    const { ph, send } = await start("/dashboard");
    const { identifyPostHogUser } = await import("../posthog");
    identifyPostHogUser({ id: "synthetic-visitor", name: `/shared/${mark}?view=profile` });

    const set = { name: "/shared/:token?view=profile" };
    const setOnce = { $initial_utm_source: "/shared/:token", $initial_utm_medium: "weekly mail" };
    const event = bodies(send, "/e/").find((body) => body.event === "$identify");
    expect(event).toMatchObject({ $set: set, $set_once: setOnce });
    expect(JSON.stringify(event)).not.toContain(mark);
    expect(ph.get_property("$stored_person_properties")).toMatchObject({ ...set, ...setOnce });
    vi.advanceTimersByTime(10);
    const flags = bodies(send, "/flags/");
    expect(flags.at(-1)?.person_properties).toMatchObject({ ...set, ...setOnce });
    expect(JSON.stringify(flags)).not.toContain(mark);
    checkWrites();
  });

  it("re-encodes a percent-encoded campaign link only when redaction changes it", () => {
    const tokenLink = encodeURIComponent(`/shared/${mark}?view=grid`);
    const plainLink = encodeURIComponent("/dashboard?view=grid");
    const text = "50%25 off";
    expect(redactEventUrls({ utm_source: tokenLink, utm_medium: plainLink, utm_term: text }, true)).toEqual({
      utm_source: encodeURIComponent("/shared/:token?view=grid"),
      utm_medium: plainLink,
      utm_term: text,
    });
  });

  it("redacts tracked $set URLs before capture caches them for flags", async () => {
    const checkWrites = watchPersistence();
    const { send } = await start("/dashboard");
    const { trackPostHogEvent } = await import("../posthog");
    trackPostHogEvent("example", { $set: { last_url: `/shared/${mark}`, plan: "trial" } });

    const clean = { last_url: "/shared/:token", plan: "trial" };
    const event = bodies(send, "/e/").find((body) => body.event === "example");
    expect(event.properties.$set).toEqual(clean);
    vi.advanceTimersByTime(10);
    expect(bodies(send, "/flags/").at(-1)?.person_properties).toMatchObject(clean);
    checkWrites();
  });

  it("keeps ordinary URLs and properties unchanged", async () => {
    const { ph, send } = await start(`/dashboard?state=open&request_id=req&access=read&${campaign}`);
    expect(ph.config.persistence).toBe("localStorage+cookie");
    const event = ph.capture("example", { label: "shared/platform" });
    vi.advanceTimersByTime(10);
    expect(bodies(send, "/flags/")[0].person_properties.$initial_current_url).toBe(location.href);
    expect(event.properties).toMatchObject({ $current_url: location.href, label: "shared/platform" });
    expect(event.$set_once.$initial_current_url).toBe(location.href);
  });

  it.each(["/dashboard", `/shared/${mark}`])("never loads the support widget on %s", async (path) => {
    const { ph } = await start(path);
    expect(ph.init.mock.lastCall[1].disable_conversations).toBe(true);
    expect(ph.config.disable_conversations).toBe(true);
  });

  it("masks token API URLs in replay without changing ordinary requests", async () => {
    const { ph } = await start("/dashboard");
    const mask = ph.config.session_recording.maskCapturedNetworkRequestFn;
    for (const path of [
      `/accounts/accept-invitation/uuid/${mark}/`,
      `/accounts/password-reset-confirm/uid/${mark}/`,
      `/tracer/shared/${mark}/sidebar/`,
    ]) {
      const clean = path.replace(mark, ":token");
      expect(mask({ name: location.origin + path, url: path, status: 200 })).toEqual({
        name: location.origin + clean, url: clean, status: 200,
      });
    }
    const consent = `/mcp/oauth/approve-info/?request_id=${mark}`;
    expect(mask({ name: location.origin + consent, url: consent, status: 200 })).toEqual({
      name: `${location.origin}/mcp/oauth/approve-info/?request_id=[redacted]`,
      url: "/mcp/oauth/approve-info/?request_id=[redacted]",
      status: 200,
    });
    const ordinary = { name: `${location.origin}/tracer/shared-links/?view=list`, status: 200 };
    expect(mask(ordinary)).toStrictEqual(ordinary);
    const gatewayFilter = { name: `${location.origin}/gateway/logs/?request_id=keep`, status: 200 };
    expect(mask(gatewayFilter)).toStrictEqual(gatewayFilter);
    // The SDK's normal body scrubbing still applies with a custom URL mask.
    expect(mask({ ...ordinary, responseBody: `{"token":"${mark}"}` }).responseBody).not.toContain(mark);
  });

  it("drops the event when URL redaction throws", async () => {
    const { ph } = await start("/dashboard");
    const event = { get properties() { throw new Error("unreadable properties"); } };
    expect(() => redactEventUrls(event)).toThrow("unreadable properties");
    expect(ph.config.before_send(event)).toBeNull();
  });

  it.each(["landing", "SPA entry"])("reloads once on exit after %s and sends clean flags from the new page", async (entry) => {
    const path = `/sos?access=${mark}`;
    const { ph } = await start(entry === "landing" ? path : "/home");
    if (entry !== "landing") window.history.pushState(null, "", path);
    ph.capture("page");
    expect(ph.config.persistence).toBe("memory");
    const replace = watchReload();
    const destination = `${location.origin}/dashboard`;
    window.history.pushState(null, "", destination);
    window.history.pushState(null, "", "/settings");
    expect(replace.mock.calls).toEqual([[destination]]);
    expect(ph.config.disable_session_recording).toBe(true);
    expect(ph.config.advanced_disable_flags).toBe(true);

    // Model a fresh document, retaining both browser stores and the SDK storage key.
    discardPage();
    vi.resetModules();
    expect(sessionStorage.getItem(exitReloadKey)).toBe("1");
    const { ph: fresh, send } = await start(destination, destination, ph.config.persistence_name);
    expect(fresh.config.persistence).toBe("localStorage+cookie");
    expect(fresh.config.disable_session_recording).toBe(false);
    expect(sessionStorage.getItem(exitReloadKey)).toBeNull();
    fresh.capture("page");
    fresh.reloadFeatureFlags();
    vi.advanceTimersByTime(10);
    const flags = bodies(send, "/flags/");
    expect(flags.at(-1)?.person_properties.$initial_current_url).toBeTruthy();
    expect(JSON.stringify(flags)).not.toContain(mark);
  });

  it("restores router state after a Navigation API exit from login to two-factor", async () => {
    const navigation = new EventTarget();
    vi.stubGlobal("navigation", navigation);
    await start(`/auth/jwt/login?token=${mark}`);
    const replace = watchReload();
    const destination = `${location.origin}/auth/jwt/two-factor`;
    const state = { usr: { challenge: "x" }, key: "k" };
    pushState.call(window.history, state, "", destination);
    expect(replace).not.toHaveBeenCalled();
    navigation.dispatchEvent(new Event("currententrychange"));
    expect(replace.mock.calls).toEqual([[destination]]);

    discardPage();
    vi.resetModules();
    await start(destination);
    expect(window.history.state).toEqual(state);
    expect(sessionStorage.getItem(exitHistoryStateKey)).toBeNull();
  });

  it("discards saved router state when another document supersedes the exit", async () => {
    await start(`/shared/${mark}`);
    const replace = watchReload();
    window.history.pushState({ key: "old" }, "", "/dashboard?view=list#one");
    const destination = `${location.origin}/dashboard?view=list&#one`;
    expect(replace.mock.calls).toEqual([[destination]]);
    expect(JSON.parse(sessionStorage.getItem(exitHistoryStateKey))).toEqual({
      url: destination, state: { key: "old" },
    });

    discardPage();
    vi.resetModules();
    const state = { key: "new" };
    await start("/dashboard?view=list&#two", "", undefined, state);
    expect(window.history.state).toEqual(state);
    expect(sessionStorage.getItem(exitHistoryStateKey)).toBeNull();
  });

  it("lets a token landing that supersedes an exit make its own exit once", async () => {
    await start(`/shared/${mark}`);
    const first = watchReload();
    window.history.pushState({ key: "old" }, "", "/dashboard");
    expect(first).toHaveBeenCalledTimes(1);
    expect(sessionStorage.getItem(exitReloadKey)).toBe("1");

    // A different token page loads instead of the exit destination.
    discardPage();
    vi.resetModules();
    await start(`/auth/jwt/login?token=${mark}`);
    expect(sessionStorage.getItem(exitReloadKey)).toBeNull();
    const second = watchReload();
    window.history.pushState(null, "", "/settings");
    window.history.pushState(null, "", "/profile");
    expect(second.mock.calls).toEqual([[`${location.origin}/settings`]]);
  });

  it("still reloads when the destination history state cannot be serialized", async () => {
    await start(`/auth/jwt/login?token=${mark}`);
    const replace = watchReload();
    const state = {};
    state.self = state;
    window.history.pushState(state, "", "/dashboard");
    expect(replace.mock.calls).toEqual([[`${location.origin}/dashboard`]]);
    expect(JSON.parse(sessionStorage.getItem(exitHistoryStateKey))).toEqual({
      url: `${location.origin}/dashboard`,
    });
  });

  it("lets a different landing exit once after an exit whose state could not be serialized", async () => {
    await start(`/shared/${mark}`);
    const first = watchReload();
    const state = {};
    state.self = state;
    window.history.pushState(state, "", "/dashboard");
    expect(first).toHaveBeenCalledTimes(1);

    discardPage();
    vi.resetModules();
    await start(`/auth/jwt/login?token=${mark}`);
    expect(sessionStorage.getItem(exitReloadKey)).toBeNull();
    expect(sessionStorage.getItem(exitHistoryStateKey)).toBeNull();
    const second = watchReload();
    window.history.pushState(null, "", "/settings");
    window.history.pushState(null, "", "/profile");
    expect(second.mock.calls).toEqual([[`${location.origin}/settings`]]);
  });

  it("recovers once on a fragment exit even with an inherited token referrer", async () => {
    const referrer = `${location.origin}/shared/${mark}`;
    const checkWrites = watchPersistence();
    const { ph } = await start("/home", referrer);
    expect(ph.config.persistence).toBe("memory");
    const replace = watchReload();
    window.history.pushState(null, "", "/dashboard?view=a%20b#reports");
    window.history.replaceState(null, "", "/dashboard#settings");
    const destination = `${location.origin}/dashboard?view=a%20b&#reports`;
    expect(replace.mock.calls).toEqual([[destination]]);

    discardPage();
    vi.resetModules();
    const { ph: fresh, send } = await start(destination, referrer, ph.config.persistence_name);
    expect(fresh.config.persistence).toBe("localStorage+cookie");
    expect(sessionStorage.getItem(exitReloadKey)).toBeNull();
    fresh.capture("page");
    window.history.pushState(null, "", "/settings");
    expect(fresh.config.persistence).toBe("localStorage+cookie");
    fresh.reloadFeatureFlags();
    vi.advanceTimersByTime(10);
    const flags = bodies(send, "/flags/");
    expect(flags.at(-1)?.person_properties.$initial_current_url).toBe(destination);
    expect(JSON.stringify(flags)).not.toContain(mark);
    checkWrites();
  });

  it("protects an ordinary path after the inline SAML guard scrubs the URL", async () => {
    const guard = readFileSync("index.html", "utf8").match(
      /<script id="saml-initial-marker-guard">([\s\S]*?)<\/script>/,
    )[1];
    vi.stubGlobal("__FAGI_TOKEN_LANDING__", undefined);
    vi.stubGlobal("__takeSamlUrlSanitizer", undefined);
    window.history.replaceState(null, "", `/dashboard?view=list&saml_code=${mark}`);
    runInNewContext(guard, { window, URL });
    expect(window.location.search).toBe("?view=list");
    expect(window.__FAGI_TOKEN_LANDING__).toBe(true);

    const { ph, send } = await start(window.location.href);
    expect(ph.config).toMatchObject({
      persistence: "memory", advanced_disable_flags: true, disable_session_recording: true,
    });
    ph.featureFlags._callFlagsEndpoint();
    expect(bodies(send, "/flags/")).toEqual([]);
  });

  it.each([exitReloadKey, exitHistoryStateKey])("stays in memory if storing %s fails and a fresh landing can exit once", async (key) => {
    const { ph, send } = await start(`/shared/${mark}`);
    const replace = watchReload();
    const store = window.sessionStorage;
    const setItem = vi.fn((name, value) => {
      if (name === key) throw new Error("storage unavailable");
      store.setItem(name, value);
    });
    vi.stubGlobal("sessionStorage", {
      getItem: (name) => store.getItem(name), removeItem: (name) => store.removeItem(name), setItem,
    });
    window.history.pushState({ key: "k" }, "", "/dashboard");
    expect(setItem).toHaveBeenCalledWith(key, expect.any(String));
    expect(replace).not.toHaveBeenCalled();
    expect(ph.config.persistence).toBe("memory");
    expect(ph.config.disable_session_recording).toBe(true);
    ph.featureFlags._callFlagsEndpoint();
    expect(bodies(send, "/flags/")).toEqual([]);
    expect(store.getItem(exitReloadKey)).toBeNull();
    expect(store.getItem(exitHistoryStateKey)).toBeNull();

    discardPage(); // Storage works again in the next document.
    vi.resetModules();
    await start("/shared/another-synthetic-value");
    const freshReplace = watchReload();
    window.history.pushState(null, "", "/dashboard");
    window.history.pushState(null, "", "/settings");
    expect(freshReplace.mock.calls).toEqual([[`${location.origin}/dashboard`]]);
  });

  it("re-registers redacted first touch and keeps flags disabled after reset on a token page", async () => {
    const checkWrites = watchPersistence();
    const { ph, send } = await start(`/shared/${mark}`);
    const previousId = ph.get_distinct_id();
    const { resetPostHogUser } = await import("../posthog");
    resetPostHogUser();
    expect(ph.get_distinct_id()).not.toBe(previousId);
    const clean = `${location.origin}/shared/:token`;
    expect(ph.get_property("$initial_person_info")).toEqual({ u: clean, r: "$direct" });
    expect(ph.config.persistence).toBe("memory");
    ph.capture("page");
    expect(bodies(send, "/e/").at(-1).properties.$current_url).toBe(clean);
    expect(JSON.stringify(bodies(send, "/e/"))).not.toContain(mark);
    vi.advanceTimersByTime(10);
    ph.featureFlags._callFlagsEndpoint();
    expect(bodies(send, "/flags/")).toEqual([]);
    checkWrites();
  });

  it("does not import a returning visitor's durable first touch on a token landing", async () => {
    const key = `ph_url_test_${serial + 1}`;
    const earlier = JSON.stringify({ $initial_person_info: { u: `https://app.example.test/shared/${mark}`, r: "$direct" } });
    localStorage.setItem(key, earlier);
    const { ph, send } = await start("/shared/another-synthetic-value");
    ph.capture("page");
    ph.reloadFeatureFlags();
    vi.advanceTimersByTime(10);
    expect(localStorage.getItem(key)).toBe(earlier);
    expect(ph.get_property("$initial_person_info").u).toBe(`${location.origin}/shared/:token`);
    expect(bodies(send, "/flags/")).toEqual([]);
    expect(JSON.stringify(bodies(send, "/e/"))).not.toContain(mark);
  });

  it.each([
    [`/%73hared/${mark}/?ref=email`, "/%73hared/:token/?ref=email"],
    ["/auth%2Fjwt/login?code=keep", "/auth%2Fjwt/login?code=keep"],
    [`/auth/jwt/login?token=${mark}&lang=en`, "/auth/jwt/login?token=[redacted]&lang=en"],
    [`wss://ws.example.test/ws/simulation-updates/?token=${mark}&test_id=1`, "wss://ws.example.test/ws/simulation-updates/?token=[redacted]&test_id=1"],
    [`/mcp/oauth/authorize/?code=${mark}&state=${mark}&client_id=keep`, "/mcp/oauth/authorize/?code=[redacted]&state=[redacted]&client_id=keep"],
    [`/saml2_auth/auth/callback/?code=${mark}&lang=en`, "/saml2_auth/auth/callback/?code=[redacted]&lang=en"],
    [`/integrations/slack/callback/?code=${mark}&lang=en`, "/integrations/slack/callback/?code=[redacted]&lang=en"],
    [`/auth/jwt/invitation/accept/id/${mark}`, "/auth/jwt/invitation/accept/id/:token"],
    [`/auth/jwt/invitation/set-password/id/${mark}`, "/auth/jwt/invitation/set-password/id/:token"],
    [`/sos?access=${mark}&refresh=${mark}`, "/sos?access=[redacted]&refresh=[redacted]"],
    [`/mcp/authorize?request_id=${mark}&client_id=keep`, "/mcp/authorize?request_id=[redacted]&client_id=keep"],
    [`/login?returnTo=%2Fshared%2F${mark}`, "/login?returnTo=%2Fshared%2F%3Atoken"],
    [`/?%73so_token=${mark}&sso_token=${mark}#oauth_code=${mark}`, "/?%73so_token=[redacted]&sso_token=[redacted]#oauth_code=[redacted]"],
  ])("replaces just the token values in %s", (url, expected) => {
    expect(redactTokenUrl(url)).toBe(expected);
  });

  it("keeps nested event fields and heatmap points when URLs coincide", () => {
    const url = `/shared/${mark}`;
    expect(redactEventUrls({
      $set: { $current_url: url, name: "/shared/team" },
      $elements_chain: `a:href="${url}"nth-child="1"`,
      $heatmap_data: { [url]: [{ x: 1 }], [`${url}2`]: [{ x: 2 }] },
    })).toEqual({
      $set: { $current_url: "/shared/:token", name: "/shared/team" },
      $elements_chain: 'a:href="/shared/:token"nth-child="1"',
      $heatmap_data: { "/shared/:token": [{ x: 1 }, { x: 2 }] },
    });
  });

  it("redacts links shown in autocaptured element text and attributes", () => {
    const shown = `Share link: https://app.example.test/shared/${mark}?view=grid copied`;
    const title = `Open app.example.test/tracer/shared/${mark}`;
    const label = `Copy /shared/${mark}`;
    const chain = `button.copy-link:attr__aria-label="${label}"attr__class="copy-link"attr__title="${title}"`
      + `nth-child="1"nth-of-type="1"text="${shown}";div.dialog:attr__data-note="say \\"hi\\" /dashboard"nth-child="2"`;
    const element = { tag_name: "button", attr__class: "copy-link" };
    const event = redactEventUrls({
      event: "$autocapture",
      properties: {
        $el_text: shown,
        $elements: [{ ...element, $el_text: shown, "attr__aria-label": label, attr__title: title }],
        $elements_chain: chain,
      },
    });
    const cleanShown = "Share link: https://app.example.test/shared/:token?view=grid copied";
    const cleanTitle = "Open app.example.test/tracer/shared/:token";
    const cleanLabel = "Copy /shared/:token";
    expect(event.properties.$el_text).toBe(cleanShown);
    expect(event.properties.$elements).toEqual([
      { ...element, $el_text: cleanShown, "attr__aria-label": cleanLabel, attr__title: cleanTitle },
    ]);
    expect(event.properties.$elements_chain).toBe(
      chain.replace(shown, cleanShown).replace(title, cleanTitle).replace(label, cleanLabel),
    );
    expect(JSON.stringify(event)).not.toContain(mark);
  });

  it.each([1, 2, 3])("redacts a chain built by the SDK after a value ending in %i backslashes", async (count) => {
    const { getElementsChainString } = await import("posthog-js/lib/src/autocapture-utils");
    const tail = "\\".repeat(count);
    const chain = getElementsChainString([
      {
        tag_name: "a", nth_child: 1, nth_of_type: 1, $el_text: `copy ${tail}`,
        "attr__aria-label": `x${tail}`, attr__href: `/shared/${mark}`,
      },
      {
        tag_name: "div", nth_child: 2, nth_of_type: 1, $el_text: `see /shared/${mark}`,
        attr__title: `y${tail}`, "attr__data-link": `app.example.test/shared/${mark}?view=grid`,
      },
    ]);
    expect(chain).toContain(`attr__aria-label="x${tail}"attr__href="/shared/${mark}"`);
    expect(redactEventUrls({ $elements_chain: chain })).toEqual({
      $elements_chain: chain.replaceAll(mark, ":token"),
    });
  });

  it("redacts whole and percent-encoded links in element text and copied content", () => {
    const login = `https://app.example.test/auth/jwt/login?next=a b&token=${mark}`;
    expect(redactEventUrls({
      properties: {
        $el_text: encodeURIComponent(`/shared/${mark}`),
        $selected_content: login,
        attr__title: `Copied "/shared/${mark}" and app.example.test/shared/${mark}`,
      },
    })).toEqual({
      properties: {
        $el_text: encodeURIComponent("/shared/:token"),
        $selected_content: "https://app.example.test/auth/jwt/login?next=a b&token=[redacted]",
        attr__title: 'Copied "/shared/:token" and app.example.test/shared/:token',
      },
    });
  });

  it("leaves ordinary element text and attributes unchanged", () => {
    const text = "Use and/or 1/2 cup, see https://docs.example.test/guide?step=2, docs.example.test/start or /dashboard";
    const event = {
      event: "$autocapture",
      properties: {
        $el_text: text,
        $elements: [{ tag_name: "a", $el_text: text, attr__href: "/dashboard", attr__title: text }],
        $elements_chain: `a:attr__href="/dashboard"attr__title="${text}"href="/dashboard"nth-child="1"text="${text}"`,
      },
    };
    expect(redactEventUrls(event)).toBe(event);
  });

  it("redacts a share link in autocapture text before it is sent", async () => {
    const { ph, send } = await start("/dashboard");
    const shown = `Copied https://app.example.test/shared/${mark}`;
    ph.capture("$autocapture", { $el_text: shown, $elements_chain: `span:nth-child="1"text="${shown}"` });
    const event = bodies(send, "/e/").find((body) => body.event === "$autocapture");
    expect(event.properties).toMatchObject({
      $el_text: "Copied https://app.example.test/shared/:token",
      $elements_chain: 'span:nth-child="1"text="Copied https://app.example.test/shared/:token"',
    });
    expect(JSON.stringify(bodies(send, "/e/"))).not.toContain(mark);
  });

  it("keeps the session-entry record off disk and off the wire on start and rotation", async () => {
    const checkWrites = watchPersistence();
    const { ph, send } = await start(`/shared/${mark}?view=grid`);
    function captureSession() {
      ph.capture("page", { example: 17 });
      const event = bodies(send, "/e/").at(-1);
      const record = ph.get_property("$client_session_props");
      expect(record.sessionId).toBeTruthy();
      expect(event.properties).toMatchObject({
        $session_id: record.sessionId,
        $session_entry_url: `${location.origin}/shared/:token?view=grid`,
        $pathname: "/shared/:token",
        example: 17,
      });
      expect(event.properties).not.toHaveProperty("$client_session_props");
      expect(JSON.stringify(bodies(send, "/e/"))).not.toContain(mark);
      checkWrites();
      return record.sessionId;
    }
    const first = captureSession();
    vi.setSystemTime(Date.now() + ph.sessionManager.sessionTimeoutMs + 1);
    expect(captureSession()).not.toBe(first);
  });

  it("protects a synchronous capture before hashchange is delivered", async () => {
    vi.stubGlobal("navigation", undefined);
    const checkWrites = watchPersistence();
    const { ph, send } = await start("/dashboard");
    location.hash = `#/shared/${mark}`;
    ph.capture("page");
    expect(bodies(send, "/e/")[0].properties.$current_url).toBe(`${location.origin}/dashboard#/shared/:token`);
    expect(ph.config.persistence).toBe("memory");
    checkWrites();
  });

  it.each(["currententrychange", "replaceState"])("switches on query-only %s without waiting for a pageview", async (method) => {
    const navigation = method === "currententrychange" ? new EventTarget() : undefined;
    vi.stubGlobal("navigation", navigation);
    const checkWrites = watchPersistence();
    const { ph, send } = await start("/dashboard");
    const stop = vi.spyOn(ph, "stopSessionRecording");
    expect(ph.config.disable_session_recording).toBe(false);
    const query = `?sso_token=${mark}&view=grid`;
    if (navigation) {
      // jsdom has no Navigation API. Model its synchronous entry-commit event.
      replaceState.call(window.history, null, "", query);
      navigation.dispatchEvent(new Event("currententrychange"));
    } else {
      window.history.replaceState(null, "", query);
    }
    expect(bodies(send, "/e/")).toEqual([]);
    expect(stop).toHaveBeenCalledTimes(1);
    expect(ph.config.disable_session_recording).toBe(true);
    expect(ph.config.persistence).toBe("memory");
    ph.capture("page");
    expect(bodies(send, "/e/")[0].properties.$current_url).toBe(
      `${location.origin}/dashboard?sso_token=[redacted]&view=grid`,
    );
    checkWrites();
  });

  it.each(["exit", "timeout"])("stops a late recorder and cancels replay checks on %s", async (end) => {
    const { ph, send } = await start("/dashboard");
    const started = vi.spyOn(ph, "sessionRecordingStarted").mockReturnValue(false);
    const stop = vi.spyOn(ph, "stopSessionRecording");
    window.history.pushState(null, "", `/shared/${mark}`);
    vi.advanceTimersByTime(500);
    expect(stop).toHaveBeenCalledTimes(1);

    // The pending recorder starts after the first check and buffers a snapshot.
    started.mockReturnValueOnce(true);
    ph.capture("$snapshot", { $snapshot_data: [{ href: location.href }] });
    expect(send.mock.calls.some(([req]) => req.data?.event === "$snapshot")).toBe(false);
    vi.advanceTimersByTime(500);
    expect(stop).toHaveBeenCalledTimes(2);

    if (end === "exit") {
      watchReload();
      window.history.pushState(null, "", "/dashboard");
    } else {
      vi.advanceTimersByTime(9000);
    }
    started.mockClear();
    vi.advanceTimersByTime(1500);
    expect(started).not.toHaveBeenCalled();
    expect(stop).toHaveBeenCalledTimes(2);
  });

  it("applies the protected config before stopping a recorder that flushes on stop", async () => {
    const { ph, send } = await start("/dashboard");
    const setConfig = vi.spyOn(ph, "set_config");
    const stop = vi.spyOn(ph, "stopSessionRecording").mockImplementation(() => {
      // Stopping can flush snapshots the recorder buffered for the new URL.
      ph.capture("$snapshot", { $snapshot_data: [{ href: location.href }] });
    });
    window.history.pushState(null, "", `/shared/${mark}`);
    expect(stop).toHaveBeenCalledTimes(1);
    expect(setConfig).toHaveBeenCalled();
    expect(setConfig.mock.invocationCallOrder[0]).toBeLessThan(stop.mock.invocationCallOrder[0]);
    expect(send.mock.calls.some(([req]) => req.data?.event === "$snapshot")).toBe(false);
    expect(JSON.stringify(send.mock.calls.map(([req]) => req.data))).not.toContain(mark);
  });

  it.each(["pushState", "replaceState", "popstate"])("protects %s before the first capture", async (method) => {
    const checkWrites = watchPersistence();
    const { ph, send } = await start("/dashboard");
    expect(ph.config.persistence).toBe("localStorage+cookie");
    expect(ph.get_property("$initial_person_info")).toBeUndefined();
    const path = `/shared/${mark}?view=grid`;
    if (method === "popstate") {
      // jsdom traversal: commit the entry without notifying the push/replace wrappers.
      replaceState.call(window.history, null, "", path);
      window.dispatchEvent(new PopStateEvent("popstate"));
    } else {
      window.history[method](null, "", path);
    }
    const [page] = bodies(send, "/e/");
    expect(page.event).toBe("$pageview");
    expect(page.properties).toMatchObject({ $pathname: "/shared/:token", navigation_type: method });
    expect(ph.config.persistence).toBe("memory");
    expect(ph.get_property("$initial_person_info").u).toBe(`${location.origin}/shared/:token?view=grid`);
    ph.reloadFeatureFlags();
    vi.advanceTimersByTime(10);
    expect(bodies(send, "/flags/")).toEqual([]);
    expect(JSON.stringify(bodies(send, "/e/"))).not.toContain(mark);
    checkWrites();
  });
});
