import { afterEach, describe, expect, it, vi } from "vitest";
import { isTopicsTabEnabled, setTopicsTabOverride } from "../topicsTabFlag";

afterEach(() => {
  setTopicsTabOverride(null);
  vi.unstubAllEnvs();
});

describe("topicsTab flag", () => {
  it("is off without the build setting, PostHog or an override", () => {
    expect(isTopicsTabEnabled()).toBe(false);
  });

  it("is on with VITE_TOPICS_TAB=on", () => {
    vi.stubEnv("VITE_TOPICS_TAB", "on");
    expect(isTopicsTabEnabled()).toBe(true);
  });

  it("follows the override, and the real setting after it is cleared", () => {
    setTopicsTabOverride(true);
    expect(isTopicsTabEnabled()).toBe(true);
    setTopicsTabOverride(null);
    expect(isTopicsTabEnabled()).toBe(false);
  });
});
