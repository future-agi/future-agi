import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { replayIntegration } from "@sentry-internal/replay";
import { createSentryReplay } from "src/utils/sentry-replay";
import { scrubSamlRecordingEvent } from "src/utils/saml-telemetry-urls";

vi.mock("@sentry-internal/replay", () => ({
  replayIntegration: vi.fn(() => ({ name: "Replay" })),
}));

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
  function setup({ transport = true, enabled = true, existing = false } = {}) {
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
    const applyReplayRouteRule = vi.fn();
    const mount = runInNewContext(`${component}; AfterFirstPaint;`, {
      React: { useEffect: (callback: typeof effect) => (effect = callback) },
      Sentry,
      logger,
      applyReplayRouteRule,
      window: { location: { pathname: "/dashboard/insights/p1/ask" } },
      loadReplay,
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
      applyReplayRouteRule,
    };
  }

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
    // The page open when Replay arrives is checked against the route rule.
    expect(state.applyReplayRouteRule).toHaveBeenCalledExactlyOnceWith(
      "/dashboard/insights/p1/ask",
    );
    expect(state.logger.warn).not.toHaveBeenCalled();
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

  const historyFrame = (to: string, previous = "/dashboard") => ({
    type: 5 as const,
    timestamp: 0,
    data: {
      tag: "performanceSpan" as const,
      payload: {
        op: "navigation.push",
        description: to,
        startTimestamp: 0,
        endTimestamp: 0,
        data: { previous },
      },
    },
  });

  const recordingHook = () => {
    createSentryReplay();
    const options = vi.mocked(replayIntegration).mock.calls[0][0]!;
    return options.beforeAddRecordingEvent!;
  };

  it("keeps Replay masking and the existing URL projection on ordinary navigation", () => {
    const filter = recordingHook();
    expect(replayIntegration).toHaveBeenCalledExactlyOnceWith({
      maskAllText: true,
      blockAllMedia: true,
      // Elements marked for no replay (the webhook settings page and its
      // portalled dialog) and Insights page roots are recorded only as empty
      // placeholders.
      block: [".ph-no-capture", "[data-sentry-block]"],
      beforeAddRecordingEvent: expect.any(Function),
    });
    const clean = historyFrame("/dashboard?keep=1");
    expect(filter(clean)).toEqual(clean);
    expect(filter(historyFrame("/dashboard?keep=1&saml_code=example"))).toEqual(
      clean,
    );
    // The hook is typed for Sentry custom (type 5) frames; the rrweb Meta
    // (type 4) projection is asserted on the exported function directly.
    expect(
      filter({
        type: 5,
        timestamp: 0,
        data: {
          tag: "breadcrumb",
          payload: {
            timestamp: 0,
            type: "default",
            category: "navigation",
            data: {
              from: "https://app.invalid/login",
              to: "https://app.invalid/dashboard?keep=1&saml_code=example",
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
          timestamp: 0,
          type: "default",
          category: "navigation",
          data: {
            from: "https://app.invalid/login",
            to: "https://app.invalid/dashboard?keep=1",
          },
        },
      },
    });
    expect(
      scrubSamlRecordingEvent({
        type: 4,
        timestamp: 0,
        data: {
          href: "https://app.invalid/dashboard?keep=1&saml_code=example",
          width: 100,
          height: 100,
        },
      }),
    ).toEqual({
      type: 4,
      timestamp: 0,
      data: {
        href: "https://app.invalid/dashboard?keep=1",
        width: 100,
        height: 100,
      },
    });
  });

  it("drops recording events on the webhook settings route and resumes after leaving it", () => {
    // The hook is typed for Sentry custom (type 5) frames; the DOM snapshot
    // (type 2) below is passed through the same hook.
    const filterReplayRecordingEvent = recordingHook() as unknown as (
      event: unknown,
    ) => unknown;
    const breadcrumb = {
      type: 5,
      timestamp: 0,
      data: {
        tag: "breadcrumb",
        payload: { timestamp: 0, type: "default", category: "ui.click" },
      },
    };
    const snapshot = { type: 2, timestamp: 0, data: { node: {} } };
    try {
      window.history.pushState(null, "", "/dashboard/skills");
      expect(filterReplayRecordingEvent(breadcrumb)).toEqual(breadcrumb);
      // SPA navigation into the page, with and without a trailing slash.
      for (const path of [
        "/dashboard/skills/webhooks",
        "/dashboard/skills/webhooks/",
      ]) {
        window.history.pushState(null, "", path);
        expect(filterReplayRecordingEvent(breadcrumb)).toBeNull();
        expect(filterReplayRecordingEvent(snapshot)).toBeNull();
      }
      // Leaving the page resumes recording.
      window.history.pushState(null, "", "/dashboard/skills");
      expect(filterReplayRecordingEvent(breadcrumb)).toEqual(breadcrumb);
      expect(filterReplayRecordingEvent(snapshot)).toEqual(snapshot);
      // A performance-only PostHog pause is not a Sentry privacy rule.
      window.history.pushState(null, "", "/dashboard/observe");
      expect(filterReplayRecordingEvent(breadcrumb)).toEqual(breadcrumb);
    } finally {
      window.history.replaceState(null, "", "/");
    }
  });

  it.each([
    ["/auth/jwt/login", "/dashboard"],
    ["/dashboard", "https://app.invalid/auth/jwt/invitation/accept/id/example"],
    ["/auth/jwt/verify/id/example", "/dashboard"],
  ])("drops navigation to %s from %s", (to, from) => {
    expect(recordingHook()(historyFrame(to, from))).toBeNull();
  });

  it("drops a breadcrumb carrying an authentication URL", () => {
    const filter = recordingHook();
    expect(
      filter({
        type: 5,
        timestamp: 0,
        data: {
          tag: "breadcrumb",
          payload: {
            type: "default",
            category: "replay.hydrate-error",
            timestamp: 0,
            data: { url: "/auth/jwt/login" },
          },
        },
      }),
    ).toBeNull();
  });

  it.each(["accept-invitation", "password-reset-confirm"])(
    "drops the token-bearing %s network span",
    (route) => {
      const filter = recordingHook();
      expect(
        filter({
          type: 5,
          timestamp: 0,
          data: {
            tag: "performanceSpan",
            payload: {
              op: "resource.fetch",
              description: `https://api.invalid/accounts/${route}/id/example/`,
              startTimestamp: 0,
              endTimestamp: 0,
            },
          },
        }),
      ).toBeNull();
    },
  );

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

// The route component main.jsx mounts inside the router, run as shipped.
const routeStart = main.indexOf("function ReplayRoute()");
const routeEnd = main.indexOf("// Schedule from a committed React tree", routeStart);
const routeComponent = main.slice(routeStart, routeEnd);

describe("the shipped Replay route hook", () => {
  function mountAt(pathname: string) {
    const calls: string[] = [];
    let effect!: () => void;
    const record =
      (name: string) =>
      (...args: unknown[]) =>
        calls.push(`${name}:${String(args[0])}`);
    const ReplayRoute = runInNewContext(`${routeComponent}; ReplayRoute;`, {
      React: {
        useLayoutEffect: (callback: () => void, deps: unknown[]) => {
          effect = callback;
          expect(deps).toEqual([pathname]);
        },
      },
      useLocation: () => ({ pathname }),
      noteSentryReplayPath: record("note"),
      syncPostHogReplay: record("posthog"),
      applyReplayRouteRule: record("rule"),
    });
    expect(ReplayRoute()).toBe(null);
    effect();
    return calls;
  }

  it.each([
    "/dashboard/insights/p1/ask",
    "/saml2_auth/acs/",
    "/dashboard/projects",
  ])("applies the route rule with the new path on %s", (pathname) => {
    // Token pages are noted before any recording decision, then PostHog and
    // Sentry Replay each apply their own rule to the new path.
    expect(mountAt(pathname)).toEqual([
      `note:${pathname}`,
      `posthog:${pathname}`,
      `rule:${pathname}`,
    ]);
  });
});
