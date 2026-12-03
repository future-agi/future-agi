import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  SELF_HOSTED_POSTHOG_HOST,
  SELF_HOSTED_POSTHOG_KEY,
  cleanSelfHostedEvent,
  resolveSelfHostedPostHog,
  selfHostedPostHogOptions,
  telemetryDisabled,
} from "../selfHosted";

const mocks = vi.hoisted(() => ({
  posthog: {
    init: vi.fn(),
    identify: vi.fn(),
    group: vi.fn(),
    register: vi.fn(),
  },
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
  SESSION_REPLAY_URL_BLOCKLIST: [{ url: "/dashboard/observe" }],
}));
vi.mock("src/utils/logger", () => ({ default: mocks.logger }));

const OWN_KEY = "phc_own_project";

describe("resolveSelfHostedPostHog", () => {
  it("uses the self-hosted project, which sends nothing while its key is empty", () => {
    expect(resolveSelfHostedPostHog({})).toEqual({
      key: SELF_HOSTED_POSTHOG_KEY.trim() || null,
      host: SELF_HOSTED_POSTHOG_HOST,
    });
  });

  it.each(["1", "true", "TRUE", " yes ", "on"])(
    "sends nothing when FUTURE_AGI_TELEMETRY_DISABLED is %s, own key or not",
    (value) => {
      const config = {
        FUTURE_AGI_TELEMETRY_DISABLED: value,
        POSTHOG_API_KEY: OWN_KEY,
      };
      expect(telemetryDisabled(config)).toBe(true);
      expect(resolveSelfHostedPostHog(config).key).toBeNull();
    },
  );

  it.each(["", "false", "0", "no"])(
    "stays on when FUTURE_AGI_TELEMETRY_DISABLED is %j",
    (value) => {
      expect(telemetryDisabled({ FUTURE_AGI_TELEMETRY_DISABLED: value })).toBe(
        false,
      );
    },
  );

  it("uses the install's own project key and host", () => {
    expect(
      resolveSelfHostedPostHog({
        POSTHOG_API_KEY: OWN_KEY,
        POSTHOG_HOST: "https://eu.i.posthog.com",
      }),
    ).toEqual({ key: OWN_KEY, host: "https://eu.i.posthog.com" });
  });

  it("ignores a key that is not a public project key", () => {
    const resolved = resolveSelfHostedPostHog({ POSTHOG_API_KEY: "phx_personal" });
    expect(resolved.key).not.toBe("phx_personal");
  });
});

describe("selfHostedPostHogOptions", () => {
  const options = selfHostedPostHogOptions({
    host: "https://us.i.posthog.com",
    urlBlocklist: [{ url: "/dashboard/observe" }],
  });

  it("masks every input and all page text in session replay", () => {
    expect(options.disable_session_recording).toBe(false);
    expect(options.session_recording).toMatchObject({
      maskAllInputs: true,
      maskTextSelector: "*",
      blockClass: "ph-no-capture",
      urlBlocklist: [{ url: "/dashboard/observe" }],
    });
  });

  it("captures clicks without element text or attribute values", () => {
    expect(options.autocapture).toBe(true);
    expect(options.mask_all_text).toBe(true);
    expect(options.mask_all_element_attributes).toBe(true);
  });

  it("sets no futureagi.com cookie domain and honours Do Not Track", () => {
    expect(options).not.toHaveProperty("cookie_domain");
    expect(options).not.toHaveProperty("cross_subdomain_cookie");
    expect(options.respect_dnt).toBe(true);
  });

  it("tags every event as self-hosted and never turns on debug output", () => {
    const ph = { register: vi.fn(), debug: vi.fn() };
    options.loaded(ph);
    expect(ph.register).toHaveBeenCalledWith({ deploy: "oss" });
    expect(ph.debug).not.toHaveBeenCalled();
  });
});

describe("cleanSelfHostedEvent", () => {
  it("reports addresses without link codes or sign-in parameters", () => {
    const event = {
      event: "$pageview",
      properties: {
        $current_url:
          "https://ai.example.test/auth/jwt/verify/11111111-2222-3333-4444-555555555555/synthetic-code",
        $pathname: "/auth/jwt/verify/11111111-2222-3333-4444-555555555555/synthetic-code",
        $referrer: "https://ai.example.test/dashboard?sso_token=synthetic-token",
        kept: 1,
      },
      $set: { $current_url: "https://ai.example.test/shared/synthetic-share" },
      $set_once: {
        $initial_current_url:
          "https://ai.example.test/auth/jwt/invitation/accept/11111111-2222-3333-4444-555555555555/synthetic-invite",
        $initial_pathname: "/shared/synthetic-first",
        $initial_referrer: "https://ai.example.test/sos?access=synthetic-access",
      },
    };

    const cleaned = cleanSelfHostedEvent(event);

    const sent = JSON.stringify(cleaned);
    [
      "synthetic-code",
      "synthetic-token",
      "synthetic-share",
      "synthetic-invite",
      "synthetic-first",
      "synthetic-access",
    ].forEach((secret) => expect(sent).not.toContain(secret));
    expect(cleaned.properties.kept).toBe(1);
    expect(event.properties.$current_url).toContain("synthetic-code");
  });

  it("passes other events through", () => {
    expect(cleanSelfHostedEvent(null)).toBeNull();
    expect(cleanSelfHostedEvent({ event: "x" })).toEqual({
      event: "x",
      properties: {},
    });
  });
});

describe("initPostHog on a self-hosted install", () => {
  beforeEach(() => {
    vi.resetModules();
    Object.values(mocks.posthog).forEach((fn) => fn.mockReset());
  });

  afterEach(() => {
    delete window.__FUTURE_AGI_CONFIG__;
  });

  const init = async () => {
    const { initPostHog, identifyPostHogUser } = await import("../posthog");
    initPostHog();
    return identifyPostHogUser;
  };

  it("starts with the install's settings from config.js", async () => {
    window.__FUTURE_AGI_CONFIG__ = { POSTHOG_API_KEY: OWN_KEY };

    const identify = await init();
    identify({ id: "user-1", email: "lead@example.com", name: "Ada" });

    expect(mocks.posthog.init).toHaveBeenCalledTimes(1);
    const [key, options] = mocks.posthog.init.mock.calls[0];
    expect(key).toBe(OWN_KEY);
    expect(options.session_recording.maskAllInputs).toBe(true);
    expect(options.session_recording.maskTextSelector).toBe("*");
    expect(mocks.posthog.identify).toHaveBeenCalledWith(
      "user-1",
      expect.objectContaining({ email: "lead@example.com", name: "Ada" }),
      undefined,
    );
  });

  it("does not start, record or identify when telemetry is off", async () => {
    window.__FUTURE_AGI_CONFIG__ = {
      FUTURE_AGI_TELEMETRY_DISABLED: "true",
      POSTHOG_API_KEY: OWN_KEY,
    };

    const identify = await init();
    identify({ id: "user-1", email: "lead@example.com" });

    expect(mocks.posthog.init).not.toHaveBeenCalled();
    expect(mocks.posthog.identify).not.toHaveBeenCalled();
  });
});
