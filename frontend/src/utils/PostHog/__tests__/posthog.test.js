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

  it("forgets them at sign-out", async () => {
    mocks.posthog.getGroups.mockReturnValue({});
    await identify(user);
    const { resetPostHogUser } = await import("../posthog");
    resetPostHogUser();

    expect(await pending()).toBe(false);
    expect(mocks.posthog.reset).toHaveBeenCalledTimes(1);
  });
});
