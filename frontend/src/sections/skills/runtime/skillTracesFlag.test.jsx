import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  clearOrganizationFlagsPending,
  markOrganizationFlagsPending,
} from "src/utils/PostHog/organizationFlags";
import {
  SKILL_TRACES_FLAG,
  isSkillTracesEnabled,
  setSkillTracesOverride,
  useSkillTracesEnabled,
} from "./skillTracesFlag";

const sdk = vi.hoisted(() => ({
  __loaded: true,
  getFeatureFlag: vi.fn(),
  onFeatureFlags: vi.fn(),
}));
vi.mock("posthog-js", () => ({ default: sdk }));

beforeEach(() => {
  sdk.__loaded = true;
  sdk.getFeatureFlag.mockReset();
  sdk.onFeatureFlags.mockReset();
});
afterEach(() => {
  clearOrganizationFlagsPending();
  setSkillTracesOverride(null);
  vi.unstubAllEnvs();
});

describe("skill traces flag", () => {
  it.each([
    ["on", undefined, true],
    ["on", true, true],
    ["on", false, false],
    ["off", undefined, false],
    ["off", true, true],
    ["off", false, false],
    [undefined, undefined, false],
    ["true", true, true],
    ["1", undefined, true],
    [" ON ", "control", true],
  ])("build %s with remote %s returns %s", (build, remote, expected) => {
    vi.stubEnv("VITE_SKILL_TRACES", build);
    sdk.getFeatureFlag.mockReturnValue(remote);
    expect(isSkillTracesEnabled()).toBe(expected);
    expect(sdk.getFeatureFlag).toHaveBeenCalledWith(SKILL_TRACES_FLAG);
  });

  it.each([
    ["off", true, false, false],
    ["off", true, false, true],
    ["on", false, false, true],
    ["on", true, true, false],
  ])(
    "build %s with cached %s is %s until the new organization returns %s",
    (build, cached, whilePending, fresh) => {
      vi.stubEnv("VITE_SKILL_TRACES", build);
      sdk.getFeatureFlag.mockReturnValue(cached);
      const callbacks = new Set();
      sdk.onFeatureFlags.mockImplementation((callback) => {
        callbacks.add(callback);
        callback(); // Replay the cached answer on subscription.
        return () => callbacks.delete(callback);
      });

      markOrganizationFlagsPending();
      expect(isSkillTracesEnabled()).toBe(whilePending);
      const { result, unmount } = renderHook(useSkillTracesEnabled);
      expect(result.current).toBe(whilePending);

      sdk.getFeatureFlag.mockReturnValue(fresh);
      act(() => callbacks.forEach((callback) => callback()));
      expect(result.current).toBe(fresh);
      unmount();
    },
  );

  it("keeps an opted-in build on without an initialized SDK or an evaluation", () => {
    vi.stubEnv("VITE_SKILL_TRACES", "on");
    sdk.__loaded = false;
    expect(isSkillTracesEnabled()).toBe(true);
    expect(sdk.getFeatureFlag).not.toHaveBeenCalled();
    sdk.__loaded = true;
    sdk.getFeatureFlag.mockImplementation(() => { throw new Error("flags unavailable"); });
    expect(isSkillTracesEnabled()).toBe(true);
  });

  it("checks the override first and restores the evaluated setting on reset", () => {
    vi.stubEnv("VITE_SKILL_TRACES", "on");
    sdk.getFeatureFlag.mockReturnValue(false);
    setSkillTracesOverride(true);
    expect(isSkillTracesEnabled()).toBe(true);
    expect(sdk.getFeatureFlag).not.toHaveBeenCalled();
    setSkillTracesOverride(null);
    expect(isSkillTracesEnabled()).toBe(false);
  });

  it("distinguishes a missing flag from a live false and unsubscribes on unmount", () => {
    vi.stubEnv("VITE_SKILL_TRACES", "on");
    let flags = { unrelated: true };
    sdk.getFeatureFlag.mockImplementation((key) => flags[key]);
    let deliver;
    const unsubscribe = vi.fn();
    sdk.onFeatureFlags.mockImplementation((callback) => {
      deliver = () => callback(["unrelated"], flags);
      deliver(); // Replay the loaded answer when the component subscribes.
      return unsubscribe;
    });
    const { result, unmount } = renderHook(useSkillTracesEnabled);
    expect(result.current).toBe(true);
    flags = { unrelated: true, skillTraces: false };
    act(() => deliver());
    expect(result.current).toBe(false);
    unmount();
    expect(unsubscribe).toHaveBeenCalledOnce();
  });
});
