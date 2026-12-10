import { beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  posthog: {
    init: vi.fn(),
    identify: vi.fn(),
    group: vi.fn(),
    getGroups: vi.fn(),
    onFeatureFlags: vi.fn(),
    reset: vi.fn(),
  },
  logger: { debug: vi.fn(), error: vi.fn() },
}));

vi.mock("posthog-js", () => ({ default: mocks.posthog }));
vi.mock("src/config-global", () => ({
  CURRENT_ENVIRONMENT: "test",
  POSTHOG_KEY: "phc_test",
  POSTHOG_HOST: "https://posthog.example.test",
}));
vi.mock("src/utils/sessionReplayPolicy", () => ({
  SESSION_REPLAY_URL_BLOCKLIST: [],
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
  Object.values(mocks.posthog).forEach((fn) => fn.mockReset());
  mocks.logger.debug.mockReset();
  mocks.logger.error.mockReset();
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

describe("PostHog page URLs on the Skills library", () => {
  const origin = "https://app.example.test";
  const libraryUrl = `${origin}/dashboard/skills?tag=support&search=acme-merger-playbook&page=2`;
  const keptUrl = `${origin}/dashboard/skills?tag=support&page=2`;

  it("sends every event through the scrub", async () => {
    const { initPostHog, scrubLibrarySearch } = await import("../posthog");
    initPostHog();

    expect(mocks.posthog.init).toHaveBeenCalledTimes(1);
    expect(mocks.posthog.init.mock.calls[0][1].before_send).toBe(
      scrubLibrarySearch,
    );
  });

  it("drops search from a library page URL and keeps its other params", async () => {
    const { scrubLibrarySearch } = await import("../posthog");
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

    const scrubbed = scrubLibrarySearch(event);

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
