import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  cleanSelfHostedEvent,
  maskReplayRequest,
  replayPathGuard,
  resolveSelfHostedPostHog,
  selfHostedPostHogOptions,
} from "../selfHosted";

const mocks = vi.hoisted(() => ({
  posthog: {
    init: vi.fn(),
    identify: vi.fn(),
    group: vi.fn(),
    register: vi.fn(),
    on: vi.fn(),
    startSessionRecording: vi.fn(),
    stopSessionRecording: vi.fn(),
    sessionRecordingStarted: vi.fn(),
  },
  get: vi.fn(),
  logger: { debug: vi.fn(), error: vi.fn() },
}));

vi.mock("posthog-js", () => ({ default: mocks.posthog }));
// A self-hosted image: built without VITE_POSTHOG_KEY.
vi.mock("src/config-global", () => ({
  CURRENT_ENVIRONMENT: "production",
  POSTHOG_KEY: undefined,
  POSTHOG_HOST: undefined,
}));
vi.mock("src/utils/sessionReplayPolicy", () => ({
  SESSION_REPLAY_URL_BLOCKLIST: [],
  isSessionReplayBlockedPath: (pathname) =>
    pathname.startsWith("/dashboard/observe"),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get },
  endpoints: { settings: { v2: { deploymentInfo: "/api/deployment-info/" } } },
}));
vi.mock("src/utils/logger", () => ({ default: mocks.logger }));

const KEY = "phc_project_synthetic";
const HOST = "https://us.i.posthog.com";
const ON = { enabled: true, key: KEY, host: HOST };
const answer = (analytics) => ({ data: { result: { mode: "oss", analytics } } });

describe("resolveSelfHostedPostHog", () => {
  it("sends to the project the server names", () => {
    expect(resolveSelfHostedPostHog(ON)).toEqual({ key: KEY, host: HOST });
  });

  it.each([
    ["switched off", { enabled: false, key: KEY, host: HOST }],
    ["no project key", { enabled: true, key: "", host: HOST }],
    ["not a project key", { enabled: true, key: "phx_personal", host: HOST }],
    ["no host", { enabled: true, key: KEY, host: "" }],
    ["enabled as text", { enabled: "true", key: KEY, host: HOST }],
    ["no answer", undefined],
    ["an empty answer", {}],
  ])("sends nothing when %s", (_, analytics) => {
    expect(resolveSelfHostedPostHog(analytics).key).toBeNull();
  });
});

describe("selfHostedPostHogOptions", () => {
  const options = selfHostedPostHogOptions({ host: HOST });

  it("masks every input and all page text in session replay", () => {
    expect(options.session_recording).toMatchObject({
      maskAllInputs: true,
      maskTextSelector: "*",
      blockClass: "ph-no-capture",
    });
    expect(options.session_recording.blockSelector).toContain(
      "img[src^='data:']",
    );
  });

  it("never records request headers, bodies, timings, canvas or the console", () => {
    expect(options.session_recording).toMatchObject({
      recordHeaders: false,
      recordBody: false,
      captureCanvas: { recordCanvas: false },
    });
    expect(options.session_recording.maskCapturedNetworkRequestFn).toBe(
      maskReplayRequest,
    );
    expect(options.capture_performance).toEqual({
      web_vitals: true,
      network_timing: false,
    });
    expect(options.enable_recording_console_log).toBe(false);
  });

  it("pins off what a PostHog project could switch on remotely", () => {
    expect(options).toMatchObject({
      capture_heatmaps: false,
      capture_dead_clicks: false,
      capture_exceptions: false,
      disable_surveys: true,
      disable_web_experiments: true,
    });
  });

  it("captures clicks without element text or attribute values", () => {
    expect(options.autocapture).toBe(true);
    expect(options.mask_all_text).toBe(true);
    expect(options.mask_all_element_attributes).toBe(true);
  });

  it("cleans every event before it is sent", () => {
    const event = {
      event: "$pageview",
      properties: { $current_url: "https://ai.example.test/shared/secret-x" },
    };
    expect(options.before_send(event)).toEqual(cleanSelfHostedEvent(event));
  });

  it("drops replay data captured while a blocked page is showing", () => {
    const guarded = selfHostedPostHogOptions({
      host: HOST,
      isBlockedPath: (path) => path.startsWith("/blocked"),
      currentPath: () => "/blocked/page",
    });
    expect(guarded.before_send({ event: "$snapshot", properties: {} })).toBeNull();
    expect(guarded.before_send({ event: "$pageview", properties: {} })).not.toBeNull();
    const open = selfHostedPostHogOptions({
      host: HOST,
      isBlockedPath: (path) => path.startsWith("/blocked"),
      currentPath: () => "/open/page",
    });
    expect(open.before_send({ event: "$snapshot", properties: {} })).not.toBeNull();
  });

  it("stores no raw first address and pins off tours and conversations", () => {
    expect(options).toMatchObject({
      save_referrer: false,
      save_campaign_params: false,
      disable_product_tours: true,
      disable_conversations: true,
    });
  });

  it("ignores remote settings that would turn console-log export on", () => {
    const onRemoteConfig = vi.fn();
    const loadIfEnabled = vi.fn();
    const ph = { register: vi.fn(), logs: { onRemoteConfig, loadIfEnabled } };

    options.loaded(ph);
    ph.logs.onRemoteConfig({ logs: { captureConsoleLogs: true } });
    ph.logs.loadIfEnabled();

    expect(onRemoteConfig).not.toHaveBeenCalled();
    expect(loadIfEnabled).not.toHaveBeenCalled();
  });

  it("sets no futureagi.com cookie domain, honours Do Not Track, no debug", () => {
    expect(options).not.toHaveProperty("cookie_domain");
    expect(options).not.toHaveProperty("cross_subdomain_cookie");
    expect(options.respect_dnt).toBe(true);
    const ph = { register: vi.fn(), debug: vi.fn() };
    options.loaded(ph);
    expect(ph.register).toHaveBeenCalledWith({ deploy: "oss" });
    expect(ph.debug).not.toHaveBeenCalled();
  });
});

describe("cleanSelfHostedEvent", () => {
  const UID = "11111111-2222-3333-4444-555555555555";
  const SECRETS = [
    "secret-verify",
    "secret-invite",
    "secret-share",
    "secret-sso",
    "secret-access",
    "secret-entry",
    "secret-prev",
    "secret-vitals",
    "secret-href",
    "secret-chain",
    "secret-external",
    "Synthetic Dataset Title",
  ];

  // Shaped as posthog-js 1.360.2 builds a $pageview / $autocapture event.
  const event = {
    uuid: "e-1",
    event: "$autocapture",
    properties: {
      $current_url: `https://ai.example.test/auth/jwt/verify/${UID}/secret-verify`,
      $pathname: `/auth/jwt/verify/${UID}/secret-verify`,
      $referrer: "https://ai.example.test/dashboard?sso_token=secret-sso",
      $session_entry_url: "https://ai.example.test/shared/secret-entry",
      $session_entry_pathname: "/shared/secret-entry",
      $session_entry_referrer: "https://ai.example.test/sos?access=secret-access",
      $prev_pageview_pathname: "/shared/secret-prev",
      $external_click_url: "https://ai.example.test/shared/secret-external",
      $web_vitals_LCP_event: {
        $current_url: "https://ai.example.test/shared/secret-vitals",
      },
      $elements: [{ tag_name: "a", attr__href: "/shared/secret-href" }],
      $elements_chain: 'a:attr__href="/shared/secret-chain"href="/shared/secret-chain"',
      title: "Synthetic Dataset Title",
      kept: 1,
    },
    $set: { $current_url: "https://ai.example.test/shared/secret-share" },
    $set_once: {
      $initial_current_url: `https://ai.example.test/auth/jwt/invitation/accept/${UID}/secret-invite`,
      $initial_pathname: "/shared/secret-share",
      $initial_referrer: "https://ai.example.test/sos?access=secret-access",
      $current_url: "https://ai.example.test/shared/secret-share",
      $pathname: "/shared/secret-share",
    },
  };

  it("sends no link code, sign-in parameter or page title anywhere", () => {
    const sent = JSON.stringify(cleanSelfHostedEvent(event));

    SECRETS.forEach((secret) => expect(sent).not.toContain(secret));
  });

  it("keeps the route pattern, other properties and the input as they were", () => {
    const cleaned = cleanSelfHostedEvent(event);

    expect(cleaned.properties.$pathname).toBe("/auth/jwt/verify/:uuid/:token");
    expect(cleaned.properties.$session_entry_pathname).toBe("/shared/:token");
    expect(cleaned.properties.kept).toBe(1);
    expect(cleaned.uuid).toBe("e-1");
    expect(event.properties.$pathname).toContain("secret-verify");
  });

  it("passes events with nothing to clean through", () => {
    expect(cleanSelfHostedEvent(null)).toBeNull();
    expect(cleanSelfHostedEvent({ event: "x" })).toEqual({
      event: "x",
      properties: {},
    });
  });
});

describe("maskReplayRequest", () => {
  it("never records a network or resource timing entry", () => {
    expect(
      maskReplayRequest({
        name: "https://api.example.test/model-hub/x?token=secret-q",
        entryType: "resource",
      }),
    ).toBeUndefined();
  });

  it("drops the query string and link codes from a recorded request", () => {
    expect(
      maskReplayRequest({
        name: "https://api.example.test/shared/secret-req?token=secret-q",
        duration: 3,
      }),
    ).toEqual({ name: "https://api.example.test/shared/:token", duration: 3 });
  });
});

describe("replayPathGuard", () => {
  const recorder = () => {
    let recording = false;
    return {
      sessionRecordingStarted: () => recording,
      stopSessionRecording: vi.fn(() => (recording = false)),
      // A start that is still loading: not yet reported as started.
      startSessionRecording: vi.fn(),
    };
  };
  const blocked = (path) => path.startsWith("/blocked");

  it("starts on an open first page, and stops at once on a blocked one", () => {
    const ph = recorder();
    let path = "/open";
    const guard = replayPathGuard(ph, blocked, () => path);

    guard.check();
    expect(ph.startSessionRecording).toHaveBeenCalledTimes(1);

    path = "/blocked/page";
    guard.check();
    expect(ph.stopSessionRecording).toHaveBeenCalledTimes(1);
  });

  it("cancels a start that is still loading when a blocked page shows", () => {
    const ph = recorder();
    let path = "/open";
    const guard = replayPathGuard(ph, blocked, () => path);

    guard.check();
    expect(ph.sessionRecordingStarted()).toBe(false);
    path = "/blocked/page";
    guard.check();
    guard.check();

    expect(ph.stopSessionRecording).toHaveBeenCalledTimes(2);
  });

  it("resumes only when the next page has committed, never from events", () => {
    const ph = recorder();
    let path = "/blocked/page";
    const guard = replayPathGuard(ph, blocked, () => path);

    guard.check();
    path = "/open";
    guard.check();
    guard.check();
    expect(ph.startSessionRecording).not.toHaveBeenCalled();

    guard.committed();
    guard.committed();
    expect(ph.startSessionRecording).toHaveBeenCalledTimes(1);
  });

  it("does not resume on a commit while a blocked page is showing", () => {
    const ph = recorder();
    const guard = replayPathGuard(ph, blocked, () => "/blocked/page");

    guard.check();
    guard.committed();

    expect(ph.startSessionRecording).not.toHaveBeenCalled();
  });
});

describe("initPostHog on a self-hosted install", () => {
  beforeEach(() => {
    vi.resetModules();
    Object.values(mocks.posthog).forEach((fn) => fn.mockReset());
    mocks.get.mockReset();
    window.history.replaceState({}, "", "/dashboard/home");
  });

  afterEach(() => {
    window.history.replaceState({}, "", "/");
    delete navigator.doNotTrack;
    delete navigator.msDoNotTrack;
    delete window.doNotTrack;
  });


  const start = async () => {
    const module = await import("../posthog");
    return { module, started: await module.initPostHog() };
  };

  it("starts with the project the server names and identifies the user", async () => {
    mocks.get.mockResolvedValue(answer(ON));

    const { module, started } = await start();
    module.identifyPostHogUser({ id: "user-1", email: "lead@example.com", name: "Ada" });

    expect(started).toBe(true);
    expect(mocks.get).toHaveBeenCalledWith("/api/deployment-info/");
    const [key, options] = mocks.posthog.init.mock.calls[0];
    expect(key).toBe(KEY);
    expect(options.api_host).toBe(HOST);
    expect(options.session_recording.maskTextSelector).toBe("*");
    expect(mocks.posthog.startSessionRecording).toHaveBeenCalled();
    expect(mocks.posthog.identify).toHaveBeenCalledWith(
      "user-1",
      expect.objectContaining({ email: "lead@example.com", name: "Ada" }),
      undefined,
    );
  });

  it("identifies a user who signed in while the settings were loading", async () => {
    let respond;
    mocks.get.mockReturnValue(new Promise((resolve) => (respond = resolve)));
    const module = await import("../posthog");

    const started = module.initPostHog();
    module.identifyPostHogUser({ id: "user-2", email: "early@example.com" });
    respond(answer(ON));
    await started;

    expect(mocks.posthog.identify).toHaveBeenCalledWith(
      "user-2",
      expect.objectContaining({ email: "early@example.com" }),
      undefined,
    );
  });

  it("wires the blocked-page rules into the options PostHog starts with", async () => {
    mocks.get.mockResolvedValue(answer(ON));
    await start();
    const { before_send } = mocks.posthog.init.mock.calls[0][1];

    window.history.replaceState({}, "", "/dashboard/observe/project");
    expect(before_send({ event: "$snapshot", properties: {} })).toBeNull();
    window.history.replaceState({}, "", "/dashboard/home");
    expect(before_send({ event: "$snapshot", properties: {} })).not.toBeNull();
  });

  it("stops replay on any captured event on a blocked page, resumes on commit", async () => {
    mocks.get.mockResolvedValue(answer(ON));
    const { module } = await start();
    const [eventName, onEvent] = mocks.posthog.on.mock.calls[0];
    expect(eventName).toBe("eventCaptured");
    expect(mocks.posthog.startSessionRecording).toHaveBeenCalledTimes(1);

    window.history.replaceState({}, "", "/dashboard/observe/project");
    onEvent({ event: "$autocapture" });
    expect(mocks.posthog.stopSessionRecording).toHaveBeenCalledTimes(1);
    onEvent({ event: "$snapshot" });
    expect(mocks.posthog.stopSessionRecording).toHaveBeenCalledTimes(2);

    window.history.replaceState({}, "", "/dashboard/home");
    onEvent({ event: "$pageview" });
    expect(mocks.posthog.startSessionRecording).toHaveBeenCalledTimes(1);
    module.notifyRouteCommitted();
    expect(mocks.posthog.startSessionRecording).toHaveBeenCalledTimes(2);
  });

  it.each([
    ["navigator.doNotTrack is 1", () => Object.defineProperty(navigator, "doNotTrack", { value: "1", configurable: true })],
    ["navigator.doNotTrack is yes", () => Object.defineProperty(navigator, "doNotTrack", { value: "yes", configurable: true })],
    ["navigator.msDoNotTrack is 1", () => Object.defineProperty(navigator, "msDoNotTrack", { value: "1", configurable: true })],
    ["window.doNotTrack is 1", () => Object.defineProperty(window, "doNotTrack", { value: "1", configurable: true })],
  ])("starts nothing when %s", async (_, arrange) => {
    arrange();
    mocks.get.mockResolvedValue(answer(ON));

    const { started } = await start();

    expect(started).toBe(false);
    expect(mocks.get).not.toHaveBeenCalled();
    expect(mocks.posthog.init).not.toHaveBeenCalled();
  });

  it("starts nothing when the browser asks not to be tracked", async () => {
    Object.defineProperty(navigator, "doNotTrack", { value: "1", configurable: true });
    mocks.get.mockResolvedValue(answer(ON));

    const { module, started } = await start();
    module.identifyPostHogUser({ id: "user-1", email: "lead@example.com" });

    expect(started).toBe(false);
    expect(mocks.get).not.toHaveBeenCalled();
    expect(mocks.posthog.init).not.toHaveBeenCalled();
    expect(mocks.posthog.identify).not.toHaveBeenCalled();
  });

  it("forgets a user who signed out while the settings were loading", async () => {
    let respond;
    mocks.get.mockReturnValue(new Promise((resolve) => (respond = resolve)));
    const module = await import("../posthog");

    const started = module.initPostHog();
    module.identifyPostHogUser({ id: "user-3", email: "gone@example.com" });
    module.resetPostHogUser();
    respond(answer(ON));
    await started;

    expect(mocks.posthog.identify).not.toHaveBeenCalled();
  });

  it("does not start replay on a blocked first page", async () => {
    window.history.replaceState({}, "", "/dashboard/observe/x");
    mocks.get.mockResolvedValue(answer(ON));

    await start();

    expect(mocks.posthog.init.mock.calls[0][1].disable_session_recording).toBe(
      true,
    );
    expect(mocks.posthog.startSessionRecording).not.toHaveBeenCalled();
  });

  it.each([
    ["the server switches it off", () => mocks.get.mockResolvedValue(answer({ enabled: false, key: "", host: "" }))],
    ["the answer has no analytics", () => mocks.get.mockResolvedValue(answer(undefined))],
    ["the request fails", () => mocks.get.mockRejectedValue(new Error("offline"))],
  ])("sends, records and identifies nothing when %s", async (_, arrange) => {
    arrange();

    const { module, started } = await start();
    module.identifyPostHogUser({ id: "user-1", email: "lead@example.com" });

    expect(started).toBe(false);
    expect(mocks.posthog.init).not.toHaveBeenCalled();
    expect(mocks.posthog.identify).not.toHaveBeenCalled();
    expect(mocks.posthog.startSessionRecording).not.toHaveBeenCalled();
  });
});
