import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  environment: "test",
  posthogKey: "phc_test",
  posthog: {
    init: vi.fn(),
    capture: vi.fn(),
    identify: vi.fn(),
    group: vi.fn(),
    getGroups: vi.fn(),
    onFeatureFlags: vi.fn(),
    reset: vi.fn(),
    startSessionRecording: vi.fn(),
    stopSessionRecording: vi.fn(),
  },
  logger: { debug: vi.fn(), error: vi.fn() },
}));

vi.mock("posthog-js", () => ({ default: mocks.posthog }));
vi.mock("src/config-global", () => ({
  get CURRENT_ENVIRONMENT() {
    return mocks.environment;
  },
  get POSTHOG_KEY() {
    return mocks.posthogKey;
  },
  POSTHOG_HOST: "https://posthog.example.test",
}));
vi.mock("src/utils/logger", () => ({ default: mocks.logger }));

// The module remembers that it initialized, so each test loads a fresh copy.
const identify = async (userData) => {
  const { initPostHog, identifyPostHogUser } = await import("../posthog");
  initPostHog();
  identifyPostHogUser(userData);
};

const organizationGroupCalls = () =>
  mocks.posthog.group.mock.calls.filter(([type]) => type === "organization");

beforeEach(() => {
  vi.resetModules();
  mocks.environment = "test";
  mocks.posthogKey = "phc_test";
  Object.values(mocks.posthog).forEach((fn) => fn.mockReset());
  mocks.logger.debug.mockReset();
  mocks.logger.error.mockReset();
});

describe("PostHog event initialization", () => {
  it("does not capture before initialization or when no key is configured", async () => {
    const { initPostHog, trackPostHogEvent } = await import("../posthog");
    expect(trackPostHogEvent("api_error")).toBe(false);
    expect(mocks.posthog.capture).not.toHaveBeenCalled();

    mocks.posthogKey = "";
    initPostHog();
    expect(trackPostHogEvent("api_error")).toBe(false);
    expect(mocks.posthog.init).not.toHaveBeenCalled();
    expect(mocks.posthog.capture).not.toHaveBeenCalled();
  });

  const outcomes = [
    ["login_failed", { reason_code: "recaptcha_not_ready", status_code: 0 }],
    ["signup_submitted", { method: "email" }],
    ["signup_failed", { reason_code: "network_error", status_code: 0 }],
  ];

  it("does not capture auth outcomes before initialization", async () => {
    const { trackEvent } = await import("../../Mixpanel/mixpanel");
    for (const [name, fields] of outcomes) expect(trackEvent(name, fields)).toBe(false);
    expect(mocks.posthog.capture).not.toHaveBeenCalled();
  });

  it("does not initialize or capture auth outcomes without a key", async () => {
    mocks.posthogKey = "";
    const { initPostHog } = await import("../posthog");
    const { trackEvent } = await import("../../Mixpanel/mixpanel");
    initPostHog();
    for (const [name, fields] of outcomes) expect(trackEvent(name, fields)).toBe(false);
    expect(mocks.posthog.init).not.toHaveBeenCalled();
    expect(mocks.posthog.capture).not.toHaveBeenCalled();
  });

  it("shares one auth outcome id per load and replaces it on a new load", async () => {
    const capturePage = async () => {
      vi.resetModules();
      const { initPostHog, trackPostHogEvent } = await import("../posthog");
      initPostHog();
      const { before_send } = mocks.posthog.init.mock.lastCall[1];
      const ids = outcomes.map(([name, fields]) => {
        expect(trackPostHogEvent(name, fields)).toBe(true);
        const id = mocks.posthog.capture.mock.lastCall[1].distinct_id;
        expect(before_send({ event: name, properties: fields }).properties.distinct_id).toBe(id);
        return id;
      });
      expect(new Set(ids).size).toBe(1);
      return ids[0];
    };
    const first = await capturePage();
    expect(first).toEqual(expect.any(String));
    expect(await capturePage()).not.toBe(first);
  });

  it("returns true only when the SDK capture completes without throwing", async () => {
    const { initPostHog, trackPostHogEvent } = await import("../posthog");
    initPostHog();
    mocks.posthog.capture.mockImplementationOnce(() => {
      throw new Error("synthetic capture failure");
    });
    expect(trackPostHogEvent("api_error")).toBe(false);
    expect(trackPostHogEvent("api_error")).toBe(true);
    expect(mocks.posthog.capture).toHaveBeenCalledTimes(2);
  });

  it.each([
    ["production", true],
    ["local", false],
  ])("sets respect_dnt for %s to %s", async (environment, expected) => {
    mocks.environment = environment;
    const { initPostHog } = await import("../posthog");
    initPostHog();
    expect(mocks.posthog.init).toHaveBeenCalledWith(
      mocks.posthogKey,
      expect.objectContaining({ respect_dnt: expected }),
    );
  });
});

describe("PostHog replay route policy", () => {
  const originalUrl = window.location.href;
  const recordingDisabled = () =>
    mocks.posthog.init.mock.calls[0][1].disable_session_recording;
  const initAt = async (pathname) => {
    window.history.replaceState(null, "", pathname);
    const { initPostHog, syncPostHogReplay } = await import("../posthog");
    initPostHog();
    return syncPostHogReplay;
  };

  afterEach(() => {
    window.history.replaceState(null, "", originalUrl);
    mocks.environment = "test";
    vi.unstubAllEnvs();
  });

  it.each(["/auth/jwt/login", "/custom/item"])(
    "disables recording on a blocked landing at %s",
    async (path) => {
      vi.stubEnv("VITE_SESSION_REPLAY_BLOCKED_PATH_PREFIXES", "/custom");
      await initAt(path);
      expect(recordingDisabled()).toBe(true);
    },
  );

  it("pins session_recording.recordBody to false", async () => {
    await initAt("/dashboard/develop");
    expect(mocks.posthog.init.mock.calls[0][1].session_recording.recordBody).toBe(
      false,
    );
  });

  it("stops on entry to authentication pages", async () => {
    const navigate = await initAt("/dashboard/develop");
    expect(recordingDisabled()).toBe(false);
    navigate("/auth/jwt/login");
    expect(mocks.posthog.stopSessionRecording).toHaveBeenCalledOnce();
    expect(mocks.posthog.startSessionRecording).not.toHaveBeenCalled();
  });

  it("resumes once on leaving authentication for an allowed route", async () => {
    const navigate = await initAt("/auth/jwt/login");
    navigate("/dashboard/develop");
    navigate("/dashboard/prompt");
    expect(mocks.posthog.startSessionRecording).toHaveBeenCalledExactlyOnceWith();
  });

  it("does not resume on leaving authentication for a configured blocked route", async () => {
    vi.stubEnv("VITE_SESSION_REPLAY_BLOCKED_PATH_PREFIXES", "/custom");
    const navigate = await initAt("/auth/jwt/login");
    navigate("/custom/item");
    expect(mocks.posthog.startSessionRecording).not.toHaveBeenCalled();
  });

  it("does not resume when recording was disabled by config", async () => {
    mocks.environment = "local";
    const navigate = await initAt("/auth/jwt/login");
    navigate("/dashboard/develop");
    expect(mocks.posthog.startSessionRecording).not.toHaveBeenCalled();
  });

  it.each([
    ["/auth/jwt/invitation/accept/id/example", 0],
    ["/auth/jwt/invitation/set-password/id/example", 0],
    ["/auth/jwt/verify/id/example", 0],
    ["/shared/example", 0],
    ["/auth/jwt/login", 1],
    ["/auth/jwt/forget-password", 1],
  ])(
    "after %s, starts recording %i time(s) on the same page load",
    async (path, starts) => {
      const navigate = await initAt("/dashboard/develop");
      // The sync notes each path itself, so no other caller is needed.
      for (const pathname of [path, "/dashboard/develop", "/dashboard/prompt"]) {
        navigate(pathname);
      }
      expect(mocks.posthog.stopSessionRecording).toHaveBeenCalledOnce();
      expect(mocks.posthog.startSessionRecording).toHaveBeenCalledTimes(starts);
    },
  );

  it("notes a one-time link page even when recording is off by config", async () => {
    mocks.environment = "local";
    const navigate = await initAt("/dashboard/develop");
    navigate("/auth/jwt/verify/id/example");
    // Same specifier as posthog.js, so this is the module instance it wrote.
    const { hasVisitedTokenReplayPath } = await import(
      "src/utils/saml-telemetry-urls"
    );
    expect(hasVisitedTokenReplayPath()).toBe(true);
    expect(mocks.posthog.stopSessionRecording).not.toHaveBeenCalled();
  });
});

describe("PostHog replay masking", () => {
  it("masks authentication pages in replay and keeps event capture settings", async () => {
    const policy = await import("src/utils/sessionReplayPolicy");
    const { initPostHog } = await import("../posthog");
    initPostHog();
    const config = mocks.posthog.init.mock.calls[0][1];

    // No maskTextSelector or blockSelector: a project-level setting still applies.
    expect(config.session_recording).toEqual({
      maskAllInputs: false,
      recordHeaders: false,
      recordBody: false,
      maskNetworkRequestFn: expect.any(Function),
      maskInputOptions: policy.REPLAY_MASK_INPUT_TYPES,
      maskInputFn: policy.maskReplayInput,
      maskTextClass: policy.AUTH_REPLAY_MASK_CLASS,
      blockClass: policy.REPLAY_BLOCK_CLASS,
      urlBlocklist: policy.SESSION_REPLAY_URL_BLOCKLIST,
    });
    expect(config.session_recording.maskInputOptions).not.toHaveProperty(
      "select",
    );
    // The recorder's default text-mask class.
    expect(config.session_recording.maskTextClass).toBe("ph-mask");
    expect(config).toMatchObject({
      autocapture: true,
      capture_pageview: "history_change",
      capture_pageleave: true,
      capture_performance: {
        network_timing: false,
        web_vitals: true,
      },
    });
  });
});

describe("PostHog organization group name", () => {
  it("is the display name, which a rename sets, over the name", async () => {
    await identify({
      id: "user-1",
      organization: { id: "org-1", name: "acme", display_name: "Acme Labs" },
    });

    expect(organizationGroupCalls()).toEqual([
      ["organization", "org-1", { name: "Acme Labs" }],
    ]);
    expect(mocks.logger.error).not.toHaveBeenCalled();
  });

  it("falls back to the name when there is no display name", async () => {
    await identify({
      id: "user-1",
      organization: { id: "org-1", name: "acme", display_name: "" },
    });

    expect(organizationGroupCalls()).toEqual([
      ["organization", "org-1", { name: "acme" }],
    ]);
  });
});

describe("PostHog organization flags at sign-in", () => {
  const user = { id: "user-1", organization: { id: "org-1", name: "acme" } };
  const pending = async () =>
    (await import("../organizationFlags")).organizationFlagsPending();

  beforeEach(() => {
    mocks.posthog.onFeatureFlags.mockReturnValue(() => {});
  });

  it("marks them owed when sign-in switches the organization", async () => {
    mocks.posthog.getGroups.mockReturnValue({});
    await identify(user);

    expect(await pending()).toBe(true);
    // Marked after the group is set, so the group's reload clears it.
    expect(
      mocks.posthog.onFeatureFlags.mock.invocationCallOrder[0],
    ).toBeGreaterThan(mocks.posthog.group.mock.invocationCallOrder[0]);
    expect(mocks.logger.error).not.toHaveBeenCalled();
  });

  it("leaves them settled when PostHog already holds this organization", async () => {
    mocks.posthog.getGroups.mockReturnValue({ organization: "org-1" });
    await identify(user);

    expect(await pending()).toBe(false);
    expect(mocks.posthog.onFeatureFlags).not.toHaveBeenCalled();
  });

  it("reads the previous organization before group() replaces it", async () => {
    // PostHog's groups as the SDK keeps them: group() overwrites the entry,
    // so a read after it would always see the new organization.
    let groups = { organization: "org-0" };
    mocks.posthog.getGroups.mockImplementation(() => groups);
    mocks.posthog.group.mockImplementation((type, key) => {
      groups = { ...groups, [type]: key };
    });

    await identify(user);

    const organizationCall = mocks.posthog.group.mock.calls.findIndex(
      ([type]) => type === "organization",
    );
    expect(mocks.posthog.getGroups.mock.invocationCallOrder[0]).toBeLessThan(
      mocks.posthog.group.mock.invocationCallOrder[organizationCall],
    );
    // org-0 to org-1 is a switch, so the flags are owed.
    expect(await pending()).toBe(true);

    // Signing in again to org-1, which PostHog now holds, owes nothing.
    const flags = await import("../organizationFlags");
    flags.clearOrganizationFlagsPending();
    mocks.posthog.onFeatureFlags.mockClear();
    await identify(user);

    expect(await pending()).toBe(false);
    expect(mocks.posthog.onFeatureFlags).not.toHaveBeenCalled();
    expect(mocks.logger.error).not.toHaveBeenCalled();
  });

  it("forgets them at sign-out", async () => {
    mocks.posthog.getGroups.mockReturnValue({});
    await identify(user);
    const { resetPostHogUser } = await import("../posthog");
    resetPostHogUser();

    expect(await pending()).toBe(false);
    expect(mocks.posthog.reset).toHaveBeenCalledTimes(1);
  });
});

describe("PostHog shared-link token", () => {
  const TOKEN = "synthetic-share-token-9f3c";
  const beforeSend = async () => {
    const { initPostHog } = await import("../posthog");
    initPostHog();
    return mocks.posthog.init.mock.calls[0][1].before_send;
  };

  it("replaces the token in every value an event carries", async () => {
    const send = await beforeSend();
    const page = `https://app.example.test/shared/${TOKEN}?view=trace#span`;
    const event = {
      event: "$pageview",
      properties: {
        $current_url: page,
        $pathname: `/shared/${TOKEN}`,
        $referrer: page,
        $elements_chain: `a:attr__href="/shared/${TOKEN}"`,
        $set_once: { $initial_current_url: page },
        nested: [{ link: `/SHARED/${TOKEN}/details` }],
        count: 3,
      },
      $set: { $current_url: page },
    };

    const sent = send(event);

    expect(JSON.stringify(sent)).not.toContain(TOKEN);
    expect(sent.properties.$pathname).toBe("/shared/[shared-link]");
    expect(sent.properties.$current_url).toBe(
      "https://app.example.test/shared/[shared-link]?view=trace#span",
    );
    expect(sent.properties.count).toBe(3);
    expect(sent.event).toBe("$pageview");
  });

  it("replaces the token of an outside review link", async () => {
    const send = await beforeSend();

    const sent = send({
      event: "$pageview",
      properties: {
        $current_url: `https://app.example.test/review/${TOKEN}?item=i1`,
        $pathname: `/review/${TOKEN}`,
      },
    });

    expect(JSON.stringify(sent)).not.toContain(TOKEN);
    expect(sent.properties.$pathname).toMatch(/^\/review\/./);
    expect(sent.properties.$current_url).toMatch(/\?item=i1$/);
  });

  it("leaves events without a shared-link path as they were", async () => {
    const send = await beforeSend();
    const event = {
      event: "$pageview",
      properties: {
        $current_url: "https://app.example.test/dashboard/develop",
      },
    };

    expect(send(event)).toEqual(event);
    expect(send(null)).toBeNull();
  });

  it("passes the event's timestamp on unchanged", async () => {
    const send = await beforeSend();
    const timestamp = new Date("2026-12-09T12:00:00Z");

    const sent = send({
      event: "$pageview",
      timestamp,
      properties: { $pathname: `/shared/${TOKEN}` },
    });

    expect(sent.timestamp).toBe(timestamp);
    expect(sent.properties.$pathname).toBe("/shared/[shared-link]");
  });

  it("replaces the token when the path is percent-encoded in a query value", async () => {
    const send = await beforeSend();
    const login = "https://app.example.test/auth/jwt/login";

    const sent = send({
      event: "$pageview",
      properties: {
        $current_url: `${login}?returnTo=%2Fshared%2F${TOKEN}%3Fview%3Dtrace`,
        $referrer: `${login}?next=%2fshared%2f${TOKEN}%2fdetails%26tab%3D1`,
        $initial_current_url: `${login}?next=%252Fshared%252F${TOKEN}%2526x%253D1`,
        $pathname: "/auth/jwt/login",
      },
    });

    expect(JSON.stringify(sent)).not.toContain(TOKEN);
    expect(sent.properties.$current_url).toBe(
      `${login}?returnTo=%2Fshared%2F[shared-link]%3Fview%3Dtrace`,
    );
    expect(sent.properties.$referrer).toBe(
      `${login}?next=%2fshared%2f[shared-link]%2fdetails%26tab%3D1`,
    );
    expect(sent.properties.$initial_current_url).toBe(
      `${login}?next=%252Fshared%252F[shared-link]%2526x%253D1`,
    );
  });

  it.each([
    ["/%73hared/", "/%73hared/[shared-link]"],
    ["/sh%61red/", "/sh%61red/[shared-link]"],
    ["/%53HAR%45D/", "/%53HAR%45D/[shared-link]"],
    ["/%2573hared/", "/%2573hared/[shared-link]"],
  ])(
    "replaces the token when letters of shared are encoded, as in %s",
    async (prefix, replaced) => {
      const send = await beforeSend();
      const login = "https://app.example.test/auth/jwt/login";

      const sent = send({
        event: "$pageview",
        properties: {
          $current_url: `https://app.example.test${prefix}${TOKEN}?view=trace`,
          $pathname: `${prefix}${TOKEN}`,
          $referrer: `${login}?next=${encodeURIComponent(`${prefix}${TOKEN}`)}`,
        },
      });

      expect(JSON.stringify(sent)).not.toContain(TOKEN);
      expect(sent.properties.$current_url).toBe(
        `https://app.example.test${replaced}?view=trace`,
      );
      expect(sent.properties.$pathname).toBe(replaced);
    },
  );

  it("leaves paths that only start with shared as they were", async () => {
    const send = await beforeSend();
    const event = {
      event: "$pageview",
      properties: {
        $current_url: "https://app.example.test/shared-files/report?next=%2Fsharedx%2Fone",
        $pathname: "/dashboard/shared",
      },
    };

    expect(send(event)).toEqual(event);
  });

  it("replaces the token at any depth and cuts a value that contains itself", async () => {
    const send = await beforeSend();
    let deep = { url: `/shared/${TOKEN}` };
    for (let level = 0; level < 10; level += 1) deep = { level, inner: [deep] };
    const loop = { name: "loop", url: `/shared/${TOKEN}` };
    loop.self = loop;

    const sent = send({
      event: "$exception",
      properties: { deep, loop, [`/shared/${TOKEN}`]: "key" },
    });

    expect(JSON.stringify(sent)).not.toContain(TOKEN);
    let node = sent.properties.deep;
    while (node.inner) node = node.inner[0];
    expect(node.url).toBe("/shared/[shared-link]");
    expect(sent.properties.loop).toEqual({
      name: "loop",
      url: "/shared/[shared-link]",
      self: "[circular]",
    });
    expect(sent.properties["/shared/[shared-link]"]).toBe("key");
  });
});

describe("PostHog conversations widget", () => {
  const originalUrl = window.location.href;

  afterEach(() => {
    window.history.replaceState(null, "", originalUrl);
  });

  it.each(["/dashboard/develop", "/shared/synthetic-share-token-7a2e"])(
    "is turned off at init on %s",
    async (path) => {
      window.history.replaceState(null, "", path);
      const { initPostHog } = await import("../posthog");

      initPostHog();

      expect(mocks.posthog.init.mock.calls[0][1].disable_conversations).toBe(
        true,
      );
    },
  );
});

describe("PostHog stored values sent with flag requests", () => {
  const TOKEN = "synthetic-share-token-4b1d";
  const sharedPage = `https://app.example.test/shared/${TOKEN}`;
  const storeWith = (props) => {
    mocks.posthog.persistence = {
      props,
      register: vi.fn((values) => Object.assign(props, values)),
    };
    return mocks.posthog.persistence;
  };

  afterEach(() => {
    // Not a mock function, so the shared reset above must not see it.
    delete mocks.posthog.persistence;
  });

  it("replaces the token in values stored on an earlier visit at init", async () => {
    const store = storeWith({
      $initial_person_info: { r: sharedPage, u: `${sharedPage}?view=trace` },
      $stored_person_properties: { $current_url: sharedPage, plan: "team" },
      distinct_id: "synthetic-distinct-id",
    });
    const { initPostHog } = await import("../posthog");

    initPostHog();

    expect(store.register).toHaveBeenCalledOnce();
    expect(JSON.stringify(store.props)).not.toContain(TOKEN);
    expect(store.props.$initial_person_info).toEqual({
      r: "https://app.example.test/shared/[shared-link]",
      u: "https://app.example.test/shared/[shared-link]?view=trace",
    });
    expect(store.props.$stored_person_properties.plan).toBe("team");
    expect(store.props.distinct_id).toBe("synthetic-distinct-id");
  });

  it("replaces the token stored by the event being sent before it leaves", async () => {
    const store = storeWith({});
    const { initPostHog } = await import("../posthog");
    initPostHog();
    const send = mocks.posthog.init.mock.calls[0][1].before_send;
    // posthog-js stores the first page during capture, before before_send.
    store.props.$initial_person_info = { r: "$direct", u: sharedPage };

    const sent = send({ event: "$pageview", properties: { $current_url: sharedPage } });

    expect(store.props.$initial_person_info).toEqual({
      r: "$direct",
      u: "https://app.example.test/shared/[shared-link]",
    });
    expect(JSON.stringify(sent)).not.toContain(TOKEN);
  });

  it("saves nothing when the stored values hold no shared-link path", async () => {
    const store = storeWith({
      $initial_person_info: { r: "$direct", u: "https://app.example.test/dashboard" },
      $stored_group_properties: { organization: { name: "Acme" } },
    });
    const { initPostHog } = await import("../posthog");
    initPostHog();
    const send = mocks.posthog.init.mock.calls[0][1].before_send;

    send({ event: "$pageview", properties: {} });

    expect(store.register).not.toHaveBeenCalled();
  });
});

describe("PostHog replay policy on callback and token-carrying landings", () => {
  const originalUrl = window.location.href;
  afterEach(() => {
    window.history.replaceState(null, "", originalUrl);
  });

  it.each([
    "/mcp/authorize?request_id=req-1",
    "/mcp/oauth/consent?code=c1&state=s1",
    "/saml2_auth/complete?token=t1",
    "/sos?access=a1&refresh=r1",
    "/dashboard?id_token=tok-1",
    "/dashboard?onboarding_partner_token=tok-2",
  ])("disables session recording on landing at %s", async (path) => {
    window.history.replaceState(null, "", path);
    const { initPostHog } = await import("../posthog");
    initPostHog();
    expect(mocks.posthog.init.mock.calls[0][1].disable_session_recording).toBe(true);
  });
});


describe("PostHog session replay network capture and page titles", () => {
  const originalUrl = window.location.href;
  const originalTitle = document.title;

  afterEach(() => {
    window.history.replaceState(null, "", originalUrl);
    document.title = originalTitle;
  });

  it("disables network timing in replay while keeping web vitals and replay enabled", async () => {
    window.history.replaceState(null, "", "/dashboard/develop");
    const { initPostHog } = await import("../posthog");
    initPostHog();

    const config = mocks.posthog.init.mock.calls[0][1];
    expect(config.disable_session_recording).toBe(false);
    expect(config.capture_performance).toEqual({
      network_timing: false,
      web_vitals: true,
    });
    expect(config.session_recording.recordHeaders).toBe(false);
    expect(config.session_recording.recordBody).toBe(false);
    expect(
      config.session_recording.maskNetworkRequestFn({
        url: "https://app.example.test/api/traces?project=proj-1",
      }),
    ).toBeNull();
  });

  it.each(["$pageview", "$pageleave"])(
    "replaces record values in page titles on %s without changing document.title",
    async (eventName) => {
      const recordId = "user-record-98765";
      window.history.replaceState(null, "", `/dashboard/users/${recordId}`);
      document.title = `${recordId} - User Details`;
      const { initPostHog } = await import("../posthog");
      initPostHog();
      const send = mocks.posthog.init.mock.calls[0][1].before_send;

      const sent = send({
        event: eventName,
        properties: {
          $pathname: `/dashboard/users/${recordId}`,
          title: document.title,
        },
      });

      expect(sent.properties.title).toBe("User Details");
      expect(sent.properties.title).not.toContain(recordId);
      expect(document.title).toBe(`${recordId} - User Details`);
    },
  );

  it("keeps static page titles unchanged and sanitizes other dynamic record titles", async () => {
    const { initPostHog } = await import("../posthog");
    initPostHog();
    const send = mocks.posthog.init.mock.calls[0][1].before_send;

    const staticSent = send({
      event: "$pageview",
      properties: {
        $pathname: "/dashboard/develop",
        title: "Datasets",
      },
    });
    expect(staticSent.properties.title).toBe("Datasets");

    const traceSent = send({
      event: "$pageview",
      properties: {
        $pathname: "/dashboard/observe/obs-1/trace/tr-abc12345",
        title: "Trace — tr-abc12",
      },
    });
    expect(traceSent.properties.title).toBe("Trace");
    expect(traceSent.properties.title).not.toContain("tr-abc12");

    const rowSent = send({
      event: "$pageview",
      properties: {
        $pathname: "/dashboard/develop/ds-1",
        title: "Row 4 · Customer Billing Dataset · Future AGI",
      },
    });
    expect(rowSent.properties.title).toBe("Dataset Row");
    expect(rowSent.properties.title).not.toContain("Customer Billing Dataset");

    const datasetSent = send({
      event: "$pageview",
      properties: {
        $pathname: "/dashboard/develop/ds-1",
        title: "Customer Billing Dataset · Data · Future AGI",
      },
    });
    expect(datasetSent.properties.title).toBe("Dataset");
    expect(datasetSent.properties.title).not.toContain(
      "Customer Billing Dataset",
    );

    const compareSent = send({
      event: "$pageview",
      properties: {
        $pathname: "/dashboard/develop/ds-1",
        title: "Compare · Customer Billing Dataset · Future AGI",
      },
    });
    expect(compareSent.properties.title).toBe("Dataset");
    expect(compareSent.properties.title).not.toContain(
      "Customer Billing Dataset",
    );
  });

  it("sanitizes stale record titles from $prev_pageview_pathname and additional record-named pages", async () => {
    const { initPostHog } = await import("../posthog");
    initPostHog();
    const send = mocks.posthog.init.mock.calls[0][1].before_send;

    const prevRouteSent = send({
      event: "$pageview",
      properties: {
        $pathname: "/dashboard/develop",
        $prev_pageview_pathname: "/dashboard/models/m1/datasets/Acme Eval",
        title: "Acme Eval",
      },
    });
    expect(prevRouteSent.properties.title).toBe("Dataset Detail");
    expect(prevRouteSent.properties.title).not.toContain("Acme Eval");

    const cases = [
      ["Quarterly Revenue Analysis | Chat", "Chat", "Quarterly Revenue Analysis"],
      ["Shared dataset — Customer Churn", "Shared View", "Customer Churn"],
      ["Shared Trace — tr-99999", "Shared View", "tr-99999"],
      ["Shared Dashboard — Exec KPIs", "Shared View", "Exec KPIs"],
      ["Shared Voice Call — call-42", "Shared View", "call-42"],
      ["Prod Billing API · Deployments", "Deployments", "Prod Billing API"],
      ["Staging Runner · Sandboxes", "Sandboxes", "Staging Runner"],
      ["Agent · Support Triage Bot", "Agent", "Support Triage Bot"],
      ["Acme Custom FineTune · Models", "Model", "Acme Custom FineTune"],
    ];

    for (const [rawTitle, expected, secret] of cases) {
      const sent = send({
        event: "$pageview",
        properties: {
          $pathname: "/dashboard/develop",
          title: rawTitle,
        },
      });
      expect(sent.properties.title).toBe(expected);
      expect(sent.properties.title).not.toContain(secret);
    }
  });

  it("remembers sanitized record titles across two-hop SPA redirects", async () => {
    const { initPostHog } = await import("../posthog");
    initPostHog();
    const send = mocks.posthog.init.mock.calls[0][1].before_send;

    // Hop 1: compare/data -> /dashboard/workbench (redirecting route)
    const hop1 = send({
      event: "$pageview",
      properties: {
        $pathname: "/dashboard/workbench",
        $prev_pageview_pathname: "/dashboard/develop/ds-1/compare/data",
        title: "#1 Secret run · Secret board",
      },
    });
    expect(hop1.properties.title).toBe("Dataset");
    expect(hop1.properties.title).not.toContain("Secret");

    // Hop 2: /dashboard/workbench -> <Navigate to="all" replace /> -> /dashboard/workbench/all
    const hop2 = send({
      event: "$pageview",
      properties: {
        $pathname: "/dashboard/workbench/all",
        $prev_pageview_pathname: "/dashboard/workbench",
        title: "#1 Secret run · Secret board",
      },
    });
    expect(hop2.properties.title).toBe("Dataset");
    expect(hop2.properties.title).not.toContain("Secret");

    // Same for optimize detail -> /dashboard -> /dashboard/observe/proj-1
    const optHop1 = send({
      event: "$pageview",
      properties: {
        $pathname: "/dashboard",
        $prev_pageview_pathname: "/dashboard/models/m-1/optimize/opt-1",
        title: "Customer Pricing Optimization",
      },
    });
    expect(optHop1.properties.title).toBe("Optimize Detail");
    expect(optHop1.properties.title).not.toContain("Customer Pricing");

    const optHop2 = send({
      event: "$pageview",
      properties: {
        $pathname: "/dashboard/observe/proj-1",
        $prev_pageview_pathname: "/dashboard",
        title: "Customer Pricing Optimization",
      },
    });
    expect(optHop2.properties.title).toBe("Optimize Detail");
    expect(optHop2.properties.title).not.toContain("Customer Pricing");
  });
});

describe("PostHog page URLs on the Skills library", () => {
  const origin = "https://app.example.test";
  const libraryUrl = `${origin}/dashboard/skills?tag=support&search=acme-merger-playbook&page=2`;
  const keptUrl = `${origin}/dashboard/skills?tag=support&page=2`;

  it("drops search from a library page URL through before_send and keeps its other params", async () => {
    const { initPostHog } = await import("../posthog");
    initPostHog();
    const { before_send } = mocks.posthog.init.mock.lastCall[1];
    const event = {
      event: "$pageview",
      properties: {
        $current_url: libraryUrl,
        $pathname: "/dashboard/skills",
        $referrer: `${origin}/dashboard/skills/?search=acme-merger-playbook`,
        $host: "app.example.test",
        distinct_id: "user-1",
      },
      $set: { $current_url: libraryUrl },
      $set_once: {
        $initial_current_url: "/dashboard/skills?Search=acme-merger-playbook",
      },
    };

    const scrubbed = before_send(event);

    expect(scrubbed).toEqual({
      event: "$pageview",
      properties: {
        $current_url: keptUrl,
        $pathname: "/dashboard/skills",
        $referrer: `${origin}/dashboard/skills/`,
        $host: "app.example.test",
        distinct_id: "user-1",
      },
      $set: { $current_url: keptUrl },
      $set_once: { $initial_current_url: "/dashboard/skills" },
    });
    expect(JSON.stringify(scrubbed)).not.toContain("acme-merger-playbook");
    // The event PostHog built is not changed in place.
    expect(event.properties.$current_url).toBe(libraryUrl);
  });

  it.each([
    `${origin}/dashboard/skills/contexts?search=policy`,
    `${origin}/dashboard/skills/skill-1?search=policy`,
    `${origin}/dashboard/observe?search=policy`,
    "/dashboard/tracing?search=policy",
  ])("keeps search on a page outside the library: %s", async (url) => {
    const { scrubLibrarySearch, scrubLibrarySearchUrl } = await import(
      "../posthog"
    );
    const event = {
      event: "$pageview",
      properties: { $current_url: url, $referrer: url },
      $set: { $current_url: url },
    };

    expect(scrubLibrarySearchUrl(url)).toBe(url);
    expect(scrubLibrarySearch(event)).toBe(event);
  });

  it("leaves an event without URL properties as it was", async () => {
    const { scrubLibrarySearch } = await import("../posthog");
    const custom = {
      event: "skill_opened",
      properties: { plan: "pro", search: "acme-merger-playbook" },
    };
    const bare = { event: "$identify" };

    expect(scrubLibrarySearch(custom)).toBe(custom);
    expect(custom.properties.search).toBe("acme-merger-playbook");
    expect(scrubLibrarySearch(bare)).toBe(bare);
    expect(scrubLibrarySearch(null)).toBeNull();
  });

  // AuthGuard sends a signed-out visit to the sign-in page with the page's
  // path and query in returnTo.
  const signInUrl = (returnTo) =>
    `${origin}/auth/jwt/login?${new URLSearchParams({ returnTo })}`;

  it("drops a sign-in return URL that carries the library search", async () => {
    const { scrubLibrarySearch, scrubLibrarySearchUrl } = await import(
      "../posthog"
    );
    const loginUrl = `${signInUrl("/dashboard/skills?search=acme%20merger-playbook&tag=support")}&utm_source=mail`;
    const keptLoginUrl = `${origin}/auth/jwt/login?utm_source=mail`;
    const event = {
      event: "$pageview",
      properties: {
        $current_url: loginUrl,
        $pathname: "/auth/jwt/login",
        $session_entry_url: loginUrl,
        $referrer: "$direct",
      },
      $set_once: { $initial_current_url: loginUrl },
    };

    const scrubbed = scrubLibrarySearch(event);

    expect(scrubbed).toEqual({
      event: "$pageview",
      properties: {
        $current_url: keptLoginUrl,
        $pathname: "/auth/jwt/login",
        $session_entry_url: keptLoginUrl,
        $referrer: "$direct",
      },
      $set_once: { $initial_current_url: keptLoginUrl },
    });
    expect(JSON.stringify(scrubbed)).not.toContain("merger-playbook");
    expect(event.properties.$current_url).toBe(loginUrl);
    expect(
      scrubLibrarySearchUrl(
        "/auth/jwt/login?next=https%3A%2F%2Fapp.example.test%2Fdashboard%2Fskills%2F%3FSearch%3Dacme-merger-playbook",
      ),
    ).toBe("/auth/jwt/login");
  });

  it.each([
    signInUrl("/dashboard/observe?search=policy"),
    signInUrl("/dashboard/skills/skill-1?search=policy"),
    signInUrl("/dashboard/skills?tag=support"),
  ])("keeps a return URL without library search: %s", async (url) => {
    const { scrubLibrarySearch, scrubLibrarySearchUrl } = await import(
      "../posthog"
    );
    const event = {
      event: "$pageview",
      properties: { $current_url: url, $referrer: url },
      $set_once: { $initial_current_url: url },
    };

    expect(scrubLibrarySearchUrl(url)).toBe(url);
    expect(scrubLibrarySearch(event)).toBe(event);
  });
});
