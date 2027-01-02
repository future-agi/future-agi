import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { isTopicsTabEnabled, setTopicsTabOverride } from "../topicsTabFlag";

beforeEach(() => {
  vi.stubEnv("VITE_TOPICS_TAB", "");
});

afterEach(() => {
  delete window.__FUTURE_AGI_CONFIG__;
  setTopicsTabOverride(null);
  vi.unstubAllEnvs();
});

describe("topicsTab flag", () => {
  it("is on by default without any build setting, PostHog or override", () => {
    expect(isTopicsTabEnabled()).toBe(true);
  });

  it.each(["off", "false", "0", "no"])(
    "turns off when the build sets %j",
    (value) => {
      vi.stubEnv("VITE_TOPICS_TAB", value);
      expect(isTopicsTabEnabled()).toBe(false);
    },
  );

  it.each(["on", "true", "1", " ON "])(
    "turns on from runtime config %j even when the build sets off",
    (value) => {
      vi.stubEnv("VITE_TOPICS_TAB", "off");
      window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_TAB: value };
      expect(isTopicsTabEnabled()).toBe(true);
    },
  );

  it.each(["off", "false", "0", "no"])(
    "lets non-empty falsy runtime config %j override a build-time on",
    (value) => {
      vi.stubEnv("VITE_TOPICS_TAB", "on");
      window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_TAB: value };
      expect(isTopicsTabEnabled()).toBe(false);
    },
  );

  it.each(["", "   ", undefined, null])(
    "falls back to the build setting when runtime config is %j",
    (value) => {
      // docker-entrypoint.sh writes "" for a variable that is not set.
      vi.stubEnv("VITE_TOPICS_TAB", "off");
      window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_TAB: value };
      expect(isTopicsTabEnabled()).toBe(false);
    },
  );

  it("lets the override win over runtime config and null restore it", () => {
    window.__FUTURE_AGI_CONFIG__ = { VITE_TOPICS_TAB: "on" };
    setTopicsTabOverride(false);
    expect(isTopicsTabEnabled()).toBe(false);
    setTopicsTabOverride(null);
    expect(isTopicsTabEnabled()).toBe(true);
  });

  it("follows the override, and the default on after it is cleared", () => {
    setTopicsTabOverride(false);
    expect(isTopicsTabEnabled()).toBe(false);
    setTopicsTabOverride(null);
    expect(isTopicsTabEnabled()).toBe(true);
  });
});
