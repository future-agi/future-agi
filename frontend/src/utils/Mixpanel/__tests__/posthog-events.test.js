import { readFileSync } from "node:fs";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Events } from "../EventNames";

const mocks = vi.hoisted(() => ({
  capture: vi.fn(),
  logger: { error: vi.fn() },
}));

vi.mock("src/utils/PostHog/posthog", () => ({
  trackPostHogEvent: mocks.capture,
}));
vi.mock("src/utils/logger", () => ({ default: mocks.logger }));

const loadEvents = async () => import("../mixpanel");

describe("product events sent through PostHog", () => {
  beforeEach(() => {
    vi.resetModules();
    mocks.capture.mockReset();
    mocks.logger.error.mockReset();
    window.history.replaceState({}, "", "/dashboard/develop");
  });

  afterEach(() => {
    window.history.replaceState({}, "", "/");
  });

  it("does not load the Mixpanel SDK", () => {
    const source = readFileSync("src/utils/Mixpanel/mixpanel.js", "utf8");
    expect(source).not.toMatch(/mixpanel-browser/);
    const pkg = JSON.parse(readFileSync("package.json", "utf8"));
    expect(pkg.dependencies?.["mixpanel-browser"]).toBeUndefined();
    expect(pkg.devDependencies?.["mixpanel-browser"]).toBeUndefined();
  });

  it("sends an event with its name and properties unchanged", async () => {
    const { trackEvent } = await loadEvents();
    trackEvent("unrelated", { count: 2 });
    expect(mocks.capture).toHaveBeenCalledTimes(1);
    expect(mocks.capture).toHaveBeenCalledWith("unrelated", { count: 2 });
  });

  it.each([
    "openai",
    "bedrock",
    "sagemaker",
    "azure",
    "vertex_ai",
    "custom",
    "unknown",
  ])(
    "sends only provider and operation for custom-model events (%s)",
    async (provider) => {
      const { trackEvent } = await loadEvents();
      const marker = "SYNTHETIC_PROVIDER_VALUE_" + provider;
      trackEvent(Events.customModelAdded, {
        model_provider: provider,
        operation: "edit",
        form_fields: { payload: { config_json: { arbitrary: marker } } },
        api_key: marker,
      });
      expect(mocks.capture).toHaveBeenCalledTimes(1);
      const [name, properties] = mocks.capture.mock.calls[0];
      expect(name).toBe(Events.customModelAdded);
      expect(JSON.stringify(properties)).not.toContain(marker);
      expect(properties).toEqual({
        model_provider: provider === "unknown" ? "other" : provider,
        operation: "edit",
      });
    },
  );

  it("drops credential-like keys at any depth and keeps ordinary ones", async () => {
    const { trackEvent } = await loadEvents();
    const marker = "SYNTHETIC_CREDENTIAL_VALUE";
    const callerProperties = {
      id: "agent-1",
      form_fields: {
        agent_type: "voice",
        provider: "vapi",
        api_key: marker,
        headers: [{ key: "Authorization", value: marker }],
        livekit: { livekit_api_secret: marker, livekit_url: "wss://x.test" },
        steps: [{ name: "first", token: marker }],
      },
    };

    trackEvent(Events.createAgentDefClicked, callerProperties);

    const properties = mocks.capture.mock.calls[0][1];
    expect(JSON.stringify(properties)).not.toContain(marker);
    expect(properties).toEqual({
      id: "agent-1",
      form_fields: {
        agent_type: "voice",
        provider: "vapi",
        livekit: { livekit_url: "wss://x.test" },
        steps: [{ name: "first" }],
      },
    });
    expect(callerProperties.form_fields.api_key).toBe(marker);
  });

  it("names a client error by the page it happened on", async () => {
    const { trackError } = await loadEvents();
    window.history.replaceState({}, "", "/dashboard/settings/billing");

    trackError({ error: "load failed", api_key: "SYNTHETIC_KEY" });

    expect(mocks.capture).toHaveBeenCalledWith(
      "Client Error : /dashboard/settings/billing",
      { error: "load failed" },
    );
  });

  it("names a client error by the place the caller passes", async () => {
    const { trackError } = await loadEvents();
    trackError({ error: "save failed" }, "dataset drawer");
    expect(mocks.capture).toHaveBeenCalledWith(
      "Client Error : dataset drawer",
      { error: "save failed" },
    );
  });

  it("sends a docs click with its source", async () => {
    const { handleOnDocsClicked } = await loadEvents();
    handleOnDocsClicked("observe");
    expect(mocks.capture).toHaveBeenCalledWith(Events.docLinkClicked, {
      click: true,
      source: "observe",
    });
  });

  it("keeps the app running when sending fails", async () => {
    const { trackEvent } = await loadEvents();
    mocks.capture.mockImplementationOnce(() => {
      throw new Error("synthetic transport failure");
    });
    expect(() => trackEvent("unrelated", { count: 1 })).not.toThrow();
    expect(mocks.logger.error).toHaveBeenCalledTimes(1);
  });
});
