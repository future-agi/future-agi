import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  clearOrganizationFlagsPending,
  markOrganizationFlagsPending,
} from "src/utils/PostHog/organizationFlags";
import {
  SKILL_TRACES_FLAG,
  SKILL_TRACES_FLAG_WAIT_MS,
  isSkillTracesEnabled,
  setSkillTracesOverride,
  useSkillTracesEnabled,
  useSkillTracesFlag,
} from "./skillTracesFlag";

const sdk = vi.hoisted(() => ({
  __loaded: true,
  getFeatureFlag: vi.fn(),
  getGroups: vi.fn(),
  onFeatureFlags: vi.fn(),
}));
vi.mock("posthog-js", () => ({ default: sdk }));

beforeEach(() => {
  sdk.__loaded = true;
  sdk.getFeatureFlag.mockReset();
  sdk.getGroups.mockReset();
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

// `ready` tells a settled off from an answer that has not arrived yet, so a
// page that chooses a landing tab once does not choose it from a stale off.
describe("useSkillTracesFlag", () => {
  const handlers = new Set();
  const deliverFlags = () => [...handlers].forEach((handler) => handler());
  beforeEach(() => {
    handlers.clear();
    // Hosted builds: off unless PostHog turns it on for the organization.
    vi.stubEnv("VITE_SKILL_TRACES", "off");
    sdk.getGroups.mockReturnValue({ organization: "org-1" });
    // As posthog-js: a new subscriber hears the answer it already holds.
    sdk.onFeatureFlags.mockImplementation((callback) => {
      handlers.add(callback);
      callback();
      return () => handlers.delete(callback);
    });
  });
  afterEach(() => vi.useRealTimers());

  it.each([
    ["an override", () => setSkillTracesOverride(false)],
    ["an uninitialized SDK", () => { sdk.__loaded = false; }],
  ])("is ready at once with %s, even while flags are owed", (_reason, arrange) => {
    arrange();
    markOrganizationFlagsPending();
    const { result, unmount } = renderHook(useSkillTracesFlag);
    expect(result.current).toEqual({ enabled: false, ready: true });
    unmount();
  });

  it("decides at once from a returning user's flags when nothing is owed", () => {
    const { result, unmount } = renderHook(useSkillTracesFlag);
    expect(result.current).toEqual({ enabled: false, ready: true });
    unmount();
  });

  it("waits through the replayed answer after sign-in, then follows a fresh on", () => {
    markOrganizationFlagsPending();
    const { result, unmount } = renderHook(useSkillTracesFlag);
    expect(result.current).toEqual({ enabled: false, ready: false });
    sdk.getFeatureFlag.mockReturnValue(true);
    act(() => deliverFlags());
    expect(result.current).toEqual({ enabled: true, ready: true });
    unmount();
  });

  it("settles as off when the organization's answer leaves traces off", () => {
    markOrganizationFlagsPending();
    const { result, unmount } = renderHook(useSkillTracesFlag);
    expect(result.current.ready).toBe(false);
    act(() => deliverFlags());
    expect(result.current).toEqual({ enabled: false, ready: true });
    unmount();
  });

  it("stops waiting after the time limit when no answer arrives", () => {
    vi.useFakeTimers();
    markOrganizationFlagsPending();
    const { result, unmount } = renderHook(useSkillTracesFlag);
    act(() => {
      vi.advanceTimersByTime(SKILL_TRACES_FLAG_WAIT_MS - 1);
    });
    expect(result.current.ready).toBe(false);
    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(result.current).toEqual({ enabled: false, ready: true });
    unmount();
  });

  it("does not settle on the organization's answer heard before the latch clears", () => {
    vi.useFakeTimers();
    // Mounted before sign-in: the replayed answer has no organization group.
    sdk.getGroups.mockReturnValue({});
    const { result, unmount } = renderHook(useSkillTracesFlag);
    expect(result.current.ready).toBe(false);
    sdk.getGroups.mockReturnValue({ organization: "org-1" });
    markOrganizationFlagsPending();
    sdk.getFeatureFlag.mockReturnValue(true);
    // This subscriber hears the answer first, while the latch is still set.
    act(() => deliverFlags());
    expect(result.current).toEqual({ enabled: false, ready: false });
    act(() => {
      vi.advanceTimersByTime(SKILL_TRACES_FLAG_WAIT_MS);
    });
    expect(result.current).toEqual({ enabled: true, ready: true });
    unmount();
  });
});
