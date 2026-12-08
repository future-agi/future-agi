import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  environment: "test",
  posthog: {
    init: vi.fn(),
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
  POSTHOG_KEY: "phc_test",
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
  Object.values(mocks.posthog).forEach((fn) => fn.mockReset());
  mocks.logger.debug.mockReset();
  mocks.logger.error.mockReset();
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
