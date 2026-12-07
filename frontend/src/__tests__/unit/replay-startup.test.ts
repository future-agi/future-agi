import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { replayIntegration } from "@sentry-internal/replay";
import { createSentryReplay } from "src/utils/sentry-replay";
import { scrubSamlRecordingEvent } from "src/utils/saml-telemetry-urls";
import { isCredentialLocation } from "src/utils/replay-route-guard";
import {
  REPLAY_BLOCK_ATTRIBUTE,
  REPLAY_BLOCK_LINKS_SELECTOR,
  REPLAY_BLOCK_PROPS,
  REPLAY_BLOCK_SELECTOR,
} from "src/utils/replay-block";

vi.mock("@sentry-internal/replay", () => ({
  replayIntegration: vi.fn(() => ({ name: "Replay" })),
}));
// The route-guard module is imported only for its URL classifier.
vi.mock("@sentry/react", () => ({ getClient: vi.fn() }));

// Exercise the shipped effect without mounting the app's route tree. Only the
// dynamic import is substituted; the separately loaded module is tested below.
const main = readFileSync("src/main.jsx", "utf8");
const start = main.indexOf("function AfterFirstPaint()");
const end = main.indexOf("const root = ReactDOM.createRoot", start);
const component = main
  .slice(start, end)
  .replace('import("./utils/sentry-replay")', "loadReplay()");

beforeEach(() => {
  vi.useFakeTimers();
  vi.clearAllMocks();
});
afterEach(() => vi.useRealTimers());

describe("Replay after the committed frame", () => {
  function setup({
    transport = true,
    enabled = true,
    existing = false,
    pathname = "/dashboard/develop",
    search = "",
    hash = "",
    username = "",
    password = "",
  } = {}) {
    const location = { pathname, search, hash, username, password };
    const deferReplayStart = vi.fn();
    let effect!: () => () => void;
    const replay = { name: "Replay" };
    const createReplay = vi.fn(() => replay);
    const loadReplay = vi.fn(async () => ({
      createSentryReplay: createReplay,
    }));
    const options = { enabled };
    const client = {
      getTransport: () => (transport ? {} : undefined),
      getOptions: () => options,
      getIntegrationByName: vi.fn(() => (existing ? replay : undefined)),
    };
    const Sentry = {
      addIntegration: vi.fn(() => {
        client.getIntegrationByName.mockReturnValue(replay);
      }),
      getClient: vi.fn((): typeof client | undefined => client),
    };
    const logger = { warn: vi.fn() };
    const mount = runInNewContext(`${component}; AfterFirstPaint;`, {
      React: { useEffect: (callback: typeof effect) => (effect = callback) },
      Sentry,
      logger,
      loadReplay,
      isCredentialLocation,
      deferReplayStart,
      window: { location },
      requestAnimationFrame,
      cancelAnimationFrame,
      setTimeout,
      clearTimeout,
    });
    mount();
    return {
      effect,
      loadReplay,
      createReplay,
      Sentry,
      client,
      options,
      logger,
      location,
      deferReplayStart,
    };
  }

  // The start function handed to deferReplayStart by its latest call.
  const deferredStart = (state: ReturnType<typeof setup>) => {
    const call = state.deferReplayStart.mock.calls.at(-1);
    expect(call?.[0]).toBeTypeOf("function");
    return call![0] as () => void;
  };

  it("waits for the effect, animation frame and next task, then adds Replay once", async () => {
    const state = setup();
    expect(state.loadReplay).not.toHaveBeenCalled();
    state.effect();
    expect(state.loadReplay).not.toHaveBeenCalled();
    vi.advanceTimersToNextFrame();
    expect(state.loadReplay).not.toHaveBeenCalled();
    await vi.runAllTimersAsync();
    expect(state.Sentry.addIntegration).toHaveBeenCalledExactlyOnceWith({
      name: "Replay",
    });
    state.effect();
    await vi.runAllTimersAsync();
    expect(state.loadReplay).toHaveBeenCalledOnce();
    expect(state.createReplay).toHaveBeenCalledOnce();
  });

  it.each([{ transport: false }, { enabled: false }, { existing: true }])(
    "does not even load Replay for an inactive or existing client: %o",
    async (options) => {
      const state = setup(options);
      state.effect();
      await vi.runAllTimersAsync();
      expect(state.loadReplay).not.toHaveBeenCalled();
      expect(state.Sentry.addIntegration).not.toHaveBeenCalled();
    },
  );

  it.each([
    "/auth/jwt/verify/TVRJek5EVTI/c8x-5f2a1b3c",
    "/auth/jwt/invitation/accept/TVRJek5EVTI/c8x-5f2a1b3c",
    "/auth/jwt/invitation/set-password/TVRJek5EVTI/c8x-5f2a1b3c",
    "/shared/c8x-5f2a1b3c",
    "/shared/c8x-5f2a1b3c/traces/t-1",
  ])("does not start Replay when landing on %s", async (pathname) => {
    const state = setup({ pathname });
    state.effect();
    await vi.runAllTimersAsync();
    expect(state.loadReplay).not.toHaveBeenCalled();
    expect(state.Sentry.addIntegration).not.toHaveBeenCalled();
  });

  it.each(["/dashboard/develop", "/auth/jwt/login", "/shared"])(
    "starts Replay when landing on %s",
    async (pathname) => {
      const state = setup({ pathname });
      state.effect();
      await vi.runAllTimersAsync();
      expect(state.Sentry.addIntegration).toHaveBeenCalledOnce();
      expect(state.deferReplayStart).not.toHaveBeenCalled();
    },
  );

  // The sign-in link a shared-link page shows to a visitor who is not signed
  // in; synthetic value.
  it.each([
    ["?returnTo=%2Fshared%2Fc8x-5f2a1b3c", ""],
    ["?next=%2Fshared%2Fc8x-5f2a1b3c", ""],
    ["?redirect=%2Fshared%2Fc8x-5f2a1b3c", ""],
    ["?returnTo=https%3A%2F%2Fapp.invalid%2Fshared%2Fc8x-5f2a1b3c", ""],
    ["", "#next=%2Fshared%2Fc8x-5f2a1b3c"],
  ])(
    "does not start Replay when landing on /auth/jwt/login%s%s",
    async (search, hash) => {
      const state = setup({ pathname: "/auth/jwt/login", search, hash });
      state.effect();
      await vi.runAllTimersAsync();
      expect(state.loadReplay).not.toHaveBeenCalled();
      expect(state.Sentry.addIntegration).not.toHaveBeenCalled();
    },
  );

  // SSO and OAuth landings carry the sign-in token in the query or fragment;
  // synthetic value.
  const signInToken = "sgn-7d41c0e9b2";
  it.each(
    [
      "sso_token",
      "access_token",
      "refresh_token",
      "id_token",
      "onboarding_token",
      "onboarding_gcp_token",
      "onboarding_azure_token",
      "saml_code",
      "oauth_code",
    ].flatMap((name) => [
      [`?${name}=${signInToken}&next=%2Fdashboard`, ""],
      ["", `#${name}=${signInToken}&token_type=bearer`],
    ]),
  )(
    "does not start Replay when landing on /auth/jwt/login%s%s",
    async (search, hash) => {
      const state = setup({ pathname: "/auth/jwt/login", search, hash });
      state.effect();
      await vi.runAllTimersAsync();
      expect(state.loadReplay).not.toHaveBeenCalled();
      expect(state.Sentry.addIntegration).not.toHaveBeenCalled();
      // Deferred to the first page without the token.
      expect(state.deferReplayStart).toHaveBeenCalledOnce();
    },
  );

  it.each([
    // The support sign-in page.
    ["/sos", `?access=${signInToken}&refresh=${signInToken}`, ""],
    ["/sos", "", `#access=${signInToken}`],
    // OAuth sign-in lands without auth=saml, so the SAML bootstrap does not
    // remove the token first.
    ["/dashboard/develop", `?sso_token=${signInToken}&is_new_user=false`, ""],
    // Marketplace sign-up.
    ["/auth/jwt/register", `?onboarding_token=${signInToken}`, ""],
    ["/auth/jwt/register", `?onboarding_gcp_token=${signInToken}`, ""],
    // The MCP authorization page and the connector callbacks.
    ["/mcp/authorize", `?request_id=${signInToken}&client_id=app`, ""],
    ["/mcp/authorize", `?code=${signInToken}&state=${signInToken}`, ""],
    ["/integrations/slack/callback/", `?code=${signInToken}`, ""],
    [
      "/falcon-ai/mcp-connectors/c-1/oauth/callback/",
      `?state=${signInToken}`,
      "",
    ],
    // The GitHub App install return to the integrations page.
    [
      "/dashboard/settings/integrations",
      `?github=complete&state=${signInToken}&setup_action=install&code=${signInToken}&installation_id=42`,
      "",
    ],
  ])(
    "does not start Replay when landing on %s%s%s",
    async (pathname, search, hash) => {
      const state = setup({ pathname, search, hash });
      state.effect();
      await vi.runAllTimersAsync();
      expect(state.loadReplay).not.toHaveBeenCalled();
      expect(state.Sentry.addIntegration).not.toHaveBeenCalled();
    },
  );

  // A page opened through an address with a user name or password: the
  // recorder's Meta event would write window.location.href as it is.
  it.each([
    { username: "user", password: "pass" },
    { username: "user", password: "" },
    { username: "", password: "pass" },
  ])(
    "does not start Replay on an address with a user name or password (%o)",
    async (userinfo) => {
      const state = setup(userinfo);
      state.effect();
      await vi.runAllTimersAsync();
      expect(state.loadReplay).not.toHaveBeenCalled();
      expect(state.Sentry.addIntegration).not.toHaveBeenCalled();
      // A later move inside the app keeps the same address authority.
      const start = deferredStart(state);
      state.location.pathname = "/dashboard/settings";
      start();
      await vi.runAllTimersAsync();
      expect(state.loadReplay).not.toHaveBeenCalled();
    },
  );

  it("starts Replay once, on the first move from a credential page to an ordinary one", async () => {
    const state = setup({
      pathname: "/auth/jwt/login",
      search: "?returnTo=%2Fshared%2Fc8x-5f2a1b3c",
    });
    state.effect();
    await vi.runAllTimersAsync();
    expect(state.loadReplay).not.toHaveBeenCalled();
    const start = deferredStart(state);
    // The route guard runs it after the move, with the new URL current.
    state.location.search = "";
    state.location.pathname = "/dashboard/develop";
    start();
    await vi.runAllTimersAsync();
    expect(state.Sentry.addIntegration).toHaveBeenCalledExactlyOnceWith({
      name: "Replay",
    });
    start();
    await vi.runAllTimersAsync();
    expect(state.loadReplay).toHaveBeenCalledOnce();
    expect(state.Sentry.addIntegration).toHaveBeenCalledOnce();
  });

  it("defers Replay on the GitHub install return until the integrations page cleans the address", async () => {
    const state = setup({
      pathname: "/dashboard/settings/integrations",
      search: `?github=complete&state=${signInToken}&setup_action=install&code=${signInToken}&installation_id=42`,
    });
    state.effect();
    await vi.runAllTimersAsync();
    expect(state.loadReplay).not.toHaveBeenCalled();
    const start = deferredStart(state);
    // IntegrationsList.jsx replaces the address with the bare path; the route
    // guard then runs the deferred start.
    state.location.search = "";
    start();
    await vi.runAllTimersAsync();
    expect(state.Sentry.addIntegration).toHaveBeenCalledOnce();
  });

  it("clears a deferred start when unmounted", async () => {
    const state = setup({ pathname: "/shared/c8x-5f2a1b3c" });
    const cleanup = state.effect();
    await vi.runAllTimersAsync();
    const start = deferredStart(state);
    cleanup();
    expect(state.deferReplayStart).toHaveBeenLastCalledWith(undefined);
    state.location.pathname = "/dashboard/develop";
    start();
    await vi.runAllTimersAsync();
    expect(state.loadReplay).not.toHaveBeenCalled();
  });

  it("defers again when the app moved to a credential page while the chunk loaded", async () => {
    const state = setup();
    let resolve!: (value: {
      createSentryReplay: typeof state.createReplay;
    }) => void;
    state.loadReplay.mockImplementationOnce(
      () => new Promise((done) => (resolve = done)),
    );
    state.effect();
    await vi.runAllTimersAsync();
    expect(state.loadReplay).toHaveBeenCalledOnce();
    state.location.pathname = "/shared/c8x-5f2a1b3c";
    resolve({ createSentryReplay: state.createReplay });
    await vi.runAllTimersAsync();
    expect(state.Sentry.addIntegration).not.toHaveBeenCalled();
    const start = deferredStart(state);
    state.location.pathname = "/dashboard/develop";
    start();
    await vi.runAllTimersAsync();
    expect(state.Sentry.addIntegration).toHaveBeenCalledOnce();
  });

  it("does not register when the app moved to the shared-link sign-in page while the chunk loaded", async () => {
    const state = setup();
    let resolve!: (value: {
      createSentryReplay: typeof state.createReplay;
    }) => void;
    state.loadReplay.mockImplementationOnce(
      () => new Promise((done) => (resolve = done)),
    );
    state.effect();
    await vi.runAllTimersAsync();
    state.location.pathname = "/auth/jwt/login";
    state.location.search = "?returnTo=%2Fshared%2Fc8x-5f2a1b3c";
    resolve({ createSentryReplay: state.createReplay });
    await vi.runAllTimersAsync();
    expect(state.Sentry.addIntegration).not.toHaveBeenCalled();
  });

  it("mounts the route guard inside the router and installs the history hooks around Sentry.init", () => {
    const rendered = main.slice(main.indexOf("root.render("));
    const open = rendered.indexOf("<BrowserRouter>");
    const close = rendered.indexOf("</BrowserRouter>");
    expect(open).toBeGreaterThan(-1);
    expect(close).toBeGreaterThan(open);
    expect(rendered.slice(open, close)).toContain("<ReplayRouteGuard />");
    expect(main).toMatch(
      /function ReplayRouteGuard\(\) \{\s*useReplayRouteGuard\(\);\s*return null;\s*\}/,
    );
    // The popstate listener precedes Sentry's; the history wrapper sits
    // outside Sentry's wrapper, and both precede the post-paint Replay start.
    const init = main.indexOf("\nSentry.init({");
    const initEnd = main.indexOf("\n});", init);
    const popState = main.indexOf("\ninstallReplayPopStateGuard();");
    const history = main.indexOf("\ninstallReplayHistoryGuard();");
    expect(init).toBeGreaterThan(-1);
    expect(popState).toBeGreaterThan(-1);
    expect(popState).toBeLessThan(init);
    expect(history).toBeGreaterThan(initEnd);
    expect(history).toBeLessThan(main.indexOf("function AfterFirstPaint()"));
  });

  it("does not load Replay without a client", async () => {
    const state = setup();
    state.Sentry.getClient.mockReturnValue(undefined);
    state.effect();
    await vi.runAllTimersAsync();
    expect(state.loadReplay).not.toHaveBeenCalled();
  });

  it("cancels before the frame and after the frame but before its task", async () => {
    const first = setup();
    first.effect()();
    const second = setup();
    const cleanup = second.effect();
    vi.advanceTimersToNextFrame();
    cleanup();
    await vi.runAllTimersAsync();
    expect(first.loadReplay).not.toHaveBeenCalled();
    expect(second.loadReplay).not.toHaveBeenCalled();
  });

  it.each(["unmounted", "disabled", "replaced", "registered"])(
    "does not register when the client is %s while the chunk loads",
    async (change) => {
      const state = setup();
      let resolve!: (value: {
        createSentryReplay: typeof state.createReplay;
      }) => void;
      state.loadReplay.mockImplementationOnce(
        () => new Promise((done) => (resolve = done)),
      );
      const cleanup = state.effect();
      await vi.runAllTimersAsync();
      expect(state.loadReplay).toHaveBeenCalledOnce();
      if (change === "unmounted") cleanup();
      if (change === "disabled") state.options.enabled = false;
      if (change === "replaced")
        state.Sentry.getClient.mockReturnValue(undefined);
      if (change === "registered")
        state.client.getIntegrationByName.mockReturnValue({ name: "Replay" });
      resolve({ createSentryReplay: state.createReplay });
      await vi.runAllTimersAsync();
      expect(state.createReplay).not.toHaveBeenCalled();
      expect(state.Sentry.addIntegration).not.toHaveBeenCalled();
    },
  );

  it("contains an optional chunk load failure", async () => {
    const state = setup();
    state.loadReplay.mockRejectedValueOnce(new Error("load unavailable"));
    state.effect();
    await vi.runAllTimersAsync();
    expect(state.logger.warn).toHaveBeenCalledOnce();
    expect(state.Sentry.addIntegration).not.toHaveBeenCalled();
  });

  it("keeps the existing Replay masking and recording URL projection", () => {
    createSentryReplay();
    expect(replayIntegration).toHaveBeenCalledExactlyOnceWith({
      maskAllText: true,
      blockAllMedia: true,
      maskAttributes: [
        "title",
        "placeholder",
        "aria-label",
        "href",
        "src",
        "action",
        "formaction",
        "cite",
        "longdesc",
        "poster",
        "ping",
      ],
      block: [
        "[data-sentry-block]",
        '[data-replay-block-links] a[href]:not([href^="#"])',
      ],
      beforeAddRecordingEvent: scrubSamlRecordingEvent,
    });
    const options = vi.mocked(replayIntegration).mock.calls[0][0]!;
    // Replay passes only custom (type 5) events to this hook, such as the
    // navigation breadcrumbs it records.
    expect(
      options.beforeAddRecordingEvent!({
        type: 5,
        timestamp: 0,
        data: {
          tag: "breadcrumb",
          payload: {
            type: "default",
            category: "navigation",
            timestamp: 0,
            data: {
              from: "/dashboard",
              to: "/dashboard/develop?keep=1&saml_code=example",
            },
          },
        },
      }),
    ).toEqual({
      type: 5,
      timestamp: 0,
      data: {
        tag: "breadcrumb",
        payload: {
          type: "default",
          category: "navigation",
          timestamp: 0,
          data: {
            from: "/dashboard",
            to: "/dashboard/develop?keep=1",
          },
        },
      },
    });
  });

  it("masks title, aria-label and form targets at record time, with masked text", () => {
    // The SDK applies maskAttributes only together with maskAllText. The
    // recorder rewrites href, src and srcset before the mask applies, so
    // those are covered by blocking (next test), not by this list.
    createSentryReplay();
    const options = vi.mocked(replayIntegration).mock.calls[0][0]!;
    expect(options.maskAllText).toBe(true);
    expect(options.maskAttributes).toEqual(
      expect.arrayContaining([
        "title",
        "placeholder",
        "aria-label",
        "action",
        "formaction",
        "cite",
      ]),
    );
  });

  it("blocks the elements marked with the shared Replay block attribute", () => {
    createSentryReplay();
    const options = vi.mocked(replayIntegration).mock.calls[0][0]!;
    expect(options.block).toEqual([
      REPLAY_BLOCK_SELECTOR,
      REPLAY_BLOCK_LINKS_SELECTOR,
    ]);
    expect(REPLAY_BLOCK_SELECTOR).toBe(`[${REPLAY_BLOCK_ATTRIBUTE}]`);
    expect(Object.keys(REPLAY_BLOCK_PROPS)).toEqual([REPLAY_BLOCK_ATTRIBUTE]);
    // Media elements (img, svg, video, ...) stay blocked by the SDK.
    expect(options.blockAllMedia).toBe(true);
  });

  it("retains startup error/tracing monitoring and Replay sample rates", () => {
    const init = main.slice(
      main.indexOf("Sentry.init({"),
      main.indexOf("// Initialize PostHog"),
    );
    expect(init).toContain("Sentry.browserTracingIntegration(");
    expect(init).toContain("tracesSampleRate: sentryTracesSampleRate");
    expect(init).toContain("replaysSessionSampleRate: 0.1");
    expect(init).toContain("replaysOnErrorSampleRate: 1.0");
    expect(init).not.toContain("replayIntegration(");
  });
});
