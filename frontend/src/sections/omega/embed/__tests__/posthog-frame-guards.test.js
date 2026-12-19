import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// PostHog is the one product analytics SDK (utils/Mixpanel forwards to it).
// Once the Console and Studio are routed, their pages must stay out of
// autocapture and replay, and no event, stored value or recorded request may
// carry a public receipt share token or a server on this computer.

const mocks = vi.hoisted(() => ({
  posthog: {
    init: vi.fn(),
    startSessionRecording: vi.fn(),
    stopSessionRecording: vi.fn(),
  },
  logger: { debug: vi.fn(), error: vi.fn() },
}));

vi.mock("posthog-js", () => ({ default: mocks.posthog }));
vi.mock("src/config-global", () => ({
  CURRENT_ENVIRONMENT: "test",
  POSTHOG_KEY: "phc_test",
  POSTHOG_HOST: "https://posthog.example.test",
}));
vi.mock("src/utils/logger", () => ({ default: mocks.logger }));

// Synthetic, in the shape EE signs (rpl_v1.<payload>.<signature>).
const SHARE_TOKEN = "rpl_v1.synthetic-receipt-payload.synthetic-signature-0001";
const CONNECT_TOKEN = "synthetic-connect-token-0001";
const LOCAL_STUDIO = "http://localhost:4317";

const originalUrl = window.location.href;

const initAt = async (path = "/dashboard") => {
  window.history.replaceState(null, "", path);
  const posthogModule = await import("src/utils/PostHog/posthog");
  posthogModule.initPostHog();
  return {
    ...posthogModule,
    config: mocks.posthog.init.mock.calls[0][1],
  };
};

beforeEach(() => {
  vi.resetModules();
  Object.values(mocks.posthog).forEach((fn) => fn.mockReset?.());
  delete mocks.posthog.persistence;
});

afterEach(() => {
  window.history.replaceState(null, "", originalUrl);
  delete mocks.posthog.persistence;
});

describe("PostHog on pages that frame an Omega surface", () => {
  it.each([
    ["$autocapture", "/dashboard/studio"],
    ["$rageclick", "/dashboard/studio/projects/p-1"],
    ["$dead_click", "/dashboard/console"],
    ["$copy_autocapture", "/dashboard/console/chat"],
  ])("drops %s on %s", async (event, pathname) => {
    const { config } = await initAt();
    const sent = config.before_send({
      event,
      properties: {
        $pathname: pathname,
        $current_url: `https://app.example.test${pathname}`,
      },
    });
    expect(sent).toBeNull();
  });

  it("keeps a page view and autocapture elsewhere", async () => {
    const { config } = await initAt();
    const pageview = config.before_send({
      event: "$pageview",
      properties: { $pathname: "/dashboard/studio" },
    });
    expect(pageview?.event).toBe("$pageview");
    const click = config.before_send({
      event: "$autocapture",
      properties: { $pathname: "/dashboard/datasets" },
    });
    expect(click?.event).toBe("$autocapture");
  });

  it.each(["/dashboard/studio", "/dashboard/console/chat"])(
    "turns replay off at init on %s",
    async (path) => {
      const { config } = await initAt(path);
      expect(config.disable_session_recording).toBe(true);
    },
  );

  it("stops replay on moving to a frame page and restarts after", async () => {
    const { syncPostHogReplay } = await initAt("/dashboard/datasets");
    window.history.replaceState(null, "", "/dashboard/studio");
    syncPostHogReplay("/dashboard/studio");
    expect(mocks.posthog.stopSessionRecording).toHaveBeenCalledTimes(1);
    window.history.replaceState(null, "", "/dashboard/datasets");
    syncPostHogReplay("/dashboard/datasets");
    expect(mocks.posthog.startSessionRecording).toHaveBeenCalledTimes(1);
  });
});

describe("PostHog events carry no Omega link secrets", () => {
  it("removes a share token from the remix page and a sign-in returnTo", async () => {
    const { config } = await initAt();
    const remix = `https://app.example.test/dashboard/console/remix/${SHARE_TOKEN}`;
    const login = `https://app.example.test/auth/jwt/login?returnTo=${encodeURIComponent(
      `/dashboard/console/remix/${SHARE_TOKEN}`,
    )}`;
    const sent = config.before_send({
      event: "$pageview",
      properties: {
        $current_url: remix,
        $pathname: `/dashboard/console/remix/${SHARE_TOKEN}`,
        $referrer: login,
        $elements_chain: `a:href="${remix}"`,
      },
    });
    expect(JSON.stringify(sent)).not.toContain(SHARE_TOKEN);
    expect(sent.properties.$current_url).toContain("/dashboard/console/remix/");
  });

  it("removes the address of a server on this computer", async () => {
    const { config } = await initAt();
    const sent = config.before_send({
      event: "studio_connect_failed",
      properties: {
        $referrer: `${LOCAL_STUDIO}/?from=studio`,
        error: `fetch ${LOCAL_STUDIO}/api/health failed`,
      },
    });
    expect(JSON.stringify(sent)).not.toContain("localhost:4317");
  });

  it("cleans a share token stored on an earlier visit at init", async () => {
    const props = {
      $initial_person_info: {
        r: "$direct",
        u: `https://app.example.test/dashboard/console/remix/${SHARE_TOKEN}`,
      },
      distinct_id: "synthetic-distinct-id",
    };
    mocks.posthog.persistence = {
      props,
      register: vi.fn((values) => Object.assign(props, values)),
    };
    await initAt();
    expect(JSON.stringify(props)).not.toContain(SHARE_TOKEN);
    expect(props.distinct_id).toBe("synthetic-distinct-id");
  });
});

// posthog-js 1.360.2 sends replay data, recorded network timings included,
// as $snapshot events through before_send. The navigation timing entry keeps
// the address the page was opened with, connect fragment and all.
describe("PostHog replay network timings", () => {
  const snapshot = (requests) => ({
    event: "$snapshot",
    properties: {
      $snapshot_data: [
        {
          type: 6,
          timestamp: 1,
          data: { plugin: "rrweb/network@1", payload: { requests } },
        },
      ],
    },
  });

  it("removes a connect fragment, a share token and a local server", async () => {
    const { config } = await initAt();
    const sent = config.before_send(
      snapshot([
        {
          name: `https://app.example.test/dashboard/studio#connect=${encodeURIComponent(
            LOCAL_STUDIO,
          )}&t=${CONNECT_TOKEN}`,
          initiatorType: "navigation",
        },
        {
          name: `https://app.example.test/dashboard/console/remix/${SHARE_TOKEN}`,
          initiatorType: "navigation",
        },
        { name: `${LOCAL_STUDIO}/api/health`, initiatorType: "fetch" },
      ]),
    );
    const text = JSON.stringify(sent);
    expect(text).not.toContain(CONNECT_TOKEN);
    expect(text).not.toContain(SHARE_TOKEN);
    expect(text).not.toContain("localhost:4317");
  });

  it("keeps an ordinary request as it is", async () => {
    const { config } = await initAt();
    const request = {
      name: "https://api.example.test/model-hub/datasets/?page=2",
      initiatorType: "fetch",
    };
    const sent = config.before_send(snapshot([request]));
    expect(sent.properties.$snapshot_data[0].data.payload.requests).toEqual([
      request,
    ]);
  });
});

describe("PostHog masking for Omega auth-url sign-in link shapes", () => {
  const HANDOFF_CODE = "A".repeat(43);

  it.each([
    [
      "accounts/accept-invitation request path",
      "https://app.example.test/accounts/accept-invitation/uid-1/inv-secret-999/",
      "inv-secret-999",
    ],
    [
      "accounts/password-reset-confirm request path",
      "https://app.example.test/accounts/password-reset-confirm/uid-2/reset-secret-888/",
      "reset-secret-888",
    ],
    [
      "model-hub/review-links request path",
      "https://app.example.test/api/model-hub/review-links/rev-secret-777/?tab=1",
      "rev-secret-777",
    ],
    [
      "review path token",
      "https://app.example.test/review/rev-link-secret-666?tab=1",
      "rev-link-secret-666",
    ],
    [
      "43-char sign-in handoff code= outside /sos",
      `https://app.example.test/dashboard/develop?code=${HANDOFF_CODE}&tab=runs`,
      HANDOFF_CODE,
    ],
    [
      "percent-encoded accounts/accept-invitation inside returnTo=",
      "https://app.example.test/auth/jwt/login?returnTo=" +
        encodeURIComponent(
          "/accounts/accept-invitation/uid-3/encoded-inv-secret/",
        ),
      "encoded-inv-secret",
    ],
  ])("redacts %s in events and stored values", async (_label, url, secret) => {
    const register = vi.fn();
    mocks.posthog.persistence = {
      props: { $initial_person_info: { u: url, r: url } },
      register,
    };
    const { config } = await initAt("/dashboard/develop");

    const sent = config.before_send({
      event: "$pageview",
      properties: {
        $current_url: url,
        $referrer: url,
      },
    });
    expect(JSON.stringify(sent)).not.toContain(secret);
    expect(register).toHaveBeenCalled();
    expect(JSON.stringify(register.mock.calls.at(-1)?.[0])).not.toContain(
      secret,
    );
  });

  it("keeps short non-handoff code= values unchanged", async () => {
    const { config } = await initAt("/dashboard/develop");

    const safeUrl =
      "https://app.example.test/dashboard/gateway/models?access=managed&code=python";
    const sent = config.before_send({
      event: "$pageview",
      properties: { $current_url: safeUrl },
    });
    expect(sent.properties.$current_url).toBe(safeUrl);
  });
});
