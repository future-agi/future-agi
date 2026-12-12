import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import * as organizationFlags from "src/utils/PostHog/organizationFlags";
import * as skillTraces from "./skillTracesFlag";

const posthogStub = vi.hoisted(() => ({}));
vi.mock("posthog-js", () => ({ default: posthogStub }));

// A stand-in for posthog-js. It holds one flags answer and, as the SDK does,
// replays that answer to each new onFeatureFlags subscriber at once.
const remote = { flags: {}, groups: {}, subscribers: new Set() };

function answer(subscriber) {
  subscriber(Object.keys(remote.flags), { ...remote.flags });
}

function resetPosthog() {
  remote.flags = {};
  remote.groups = { organization: "org-1" };
  remote.subscribers.clear();
  posthogStub.__loaded = true;
  // posthog-js isFeatureEnabled: undefined for a flag it holds no value for,
  // otherwise the value as a boolean (a variant name reads as true).
  posthogStub.isFeatureEnabled = vi.fn((key) =>
    remote.flags[key] === undefined ? undefined : Boolean(remote.flags[key]),
  );
  posthogStub.getGroups = vi.fn(() => remote.groups);
  posthogStub.onFeatureFlags = vi.fn((subscriber) => {
    remote.subscribers.add(subscriber);
    answer(subscriber);
    return () => remote.subscribers.delete(subscriber);
  });
}

// PostHog receives a new flags answer and tells every subscriber, in the
// order they subscribed.
function deliverFlags(flags) {
  remote.flags = { ...flags };
  act(() => {
    [...remote.subscribers].forEach((subscriber) => answer(subscriber));
  });
}

// What identifyPostHogUser does when sign-in switches the organization.
function signIn() {
  organizationFlags.markOrganizationFlagsPending();
  expect(organizationFlags.organizationFlagsPending()).toBe(true);
}

// Unmount first, so no mounted hook hears the latch or the override reset.
function restore() {
  cleanup();
  organizationFlags.clearOrganizationFlagsPending();
  skillTraces.setSkillTracesOverride(null);
  vi.useRealTimers();
}

const setBuild = (value) => vi.stubEnv("VITE_SKILL_TRACES", value);
const expectFlag = (value) =>
  expect(skillTraces.isSkillTracesEnabled()).toBe(value);

beforeEach(resetPosthog);
afterEach(restore);
afterEach(() => vi.unstubAllEnvs());

describe("isSkillTracesEnabled and useSkillTracesEnabled", () => {
  test("reads the PostHog flag named skillTraces", () => {
    expect(skillTraces.SKILL_TRACES_FLAG).toBe("skillTraces");
  });

  test.each([
    { build: "on", posthog: undefined, on: true },
    { build: "on", posthog: true, on: true },
    { build: "on", posthog: false, on: false },
    { build: " ON ", posthog: "control", on: true },
    { build: "true", posthog: true, on: true },
    { build: "1", posthog: undefined, on: true },
    { build: "off", posthog: undefined, on: false },
    { build: "off", posthog: true, on: true },
    { build: "off", posthog: "control", on: true },
    { build: "off", posthog: false, on: false },
    { build: undefined, posthog: undefined, on: false },
  ])("build $build, PostHog $posthog: $on", ({ build, posthog, on }) => {
    setBuild(build);
    remote.flags = posthog === undefined ? {} : { skillTraces: posthog };
    expectFlag(on);
    expect(posthogStub.isFeatureEnabled).toHaveBeenCalledWith("skillTraces");
  });

  // The latch subscribes before the hook here, as it does at sign-in, so the
  // organization's answer clears it before the hook reads the flag again.
  test.each([
    { build: "off", held: true, meanwhile: false, fresh: false },
    { build: "off", held: true, meanwhile: false, fresh: true },
    { build: "on", held: false, meanwhile: false, fresh: true },
    { build: "on", held: true, meanwhile: true, fresh: false },
  ])("build $build holding $held: $meanwhile, then $fresh", (row) => {
    setBuild(row.build);
    remote.flags = { skillTraces: row.held };
    signIn();
    expectFlag(row.meanwhile);
    const hook = renderHook(() => skillTraces.useSkillTracesEnabled());
    expect(hook.result.current).toBe(row.meanwhile);

    deliverFlags({ skillTraces: row.fresh });
    expect(organizationFlags.organizationFlagsPending()).toBe(false);
    expect(hook.result.current).toBe(row.fresh);
    expectFlag(row.fresh);
  });

  test("keeps an opted-in build on when PostHog is not running or cannot answer", () => {
    setBuild("on");
    posthogStub.__loaded = false;
    expectFlag(true);
    expect(posthogStub.isFeatureEnabled).not.toHaveBeenCalled();

    posthogStub.__loaded = true;
    posthogStub.isFeatureEnabled.mockImplementation(() => {
      throw new Error("PostHog flags failed");
    });
    expectFlag(true);
    setBuild("off");
    expectFlag(false);
  });

  test("lets an override win without reading PostHog, then restores the real answer", () => {
    setBuild("on");
    remote.flags = { skillTraces: false };
    const hook = renderHook(() => skillTraces.useSkillTracesEnabled());
    expect(hook.result.current).toBe(false);

    posthogStub.isFeatureEnabled.mockClear();
    act(() => skillTraces.setSkillTracesOverride(true));
    expect(hook.result.current).toBe(true);
    expectFlag(true);
    expect(posthogStub.isFeatureEnabled).not.toHaveBeenCalled();

    act(() => skillTraces.setSkillTracesOverride(null));
    expect(hook.result.current).toBe(false);
    expectFlag(false);
  });

  test("tells a flag PostHog does not hold from an explicit false, and unsubscribes", () => {
    setBuild("on");
    remote.flags = { unrelated: true };
    const hook = renderHook(() => skillTraces.useSkillTracesEnabled());
    expect(hook.result.current).toBe(true);

    deliverFlags({ unrelated: true, skillTraces: false });
    expect(hook.result.current).toBe(false);

    hook.unmount();
    expect(remote.subscribers.size).toBe(0);
  });
});

// `ready` tells a settled off from an answer that has not come yet, so a page
// that picks its landing tab once does not pick it from a stale off.
describe("useSkillTracesFlag", () => {
  // Hosted builds: off unless PostHog turns skill traces on.
  beforeEach(() => setBuild("off"));

  test.each([
    ["an override", () => skillTraces.setSkillTracesOverride(false)],
    [
      "PostHog not running",
      () => Object.assign(posthogStub, { __loaded: false }),
    ],
  ])("is ready at once with %s while flags are owed", (_name, arrange) => {
    arrange();
    signIn();
    const hook = renderHook(() => skillTraces.useSkillTracesFlag());
    expect(hook.result.current).toEqual({ enabled: false, ready: true });
  });

  test.each([
    [{}, false],
    [{ skillTraces: true }, true],
  ])("decides at once from a returning user's flags %j", (flags, enabled) => {
    remote.flags = flags;
    const hook = renderHook(() => skillTraces.useSkillTracesFlag());
    expect(hook.result.current).toEqual({ enabled, ready: true });
  });

  test("waits through the answer replayed after sign-in, then follows a fresh on", () => {
    signIn();
    const hook = renderHook(() => skillTraces.useSkillTracesFlag());
    expect(hook.result.current).toEqual({ enabled: false, ready: false });

    deliverFlags({ skillTraces: true });
    expect(hook.result.current).toEqual({ enabled: true, ready: true });
  });

  test("settles as off when the organization's answer leaves traces off, and follows a later on", () => {
    signIn();
    const hook = renderHook(() => skillTraces.useSkillTracesFlag());
    expect(hook.result.current.ready).toBe(false);

    deliverFlags({ unrelated: true });
    expect(hook.result.current).toEqual({ enabled: false, ready: true });

    deliverFlags({ skillTraces: true });
    expect(hook.result.current).toEqual({ enabled: true, ready: true });
  });

  test("stops waiting after SKILL_TRACES_FLAG_WAIT_MS when no answer comes", () => {
    vi.useFakeTimers();
    signIn();
    const hook = renderHook(() => skillTraces.useSkillTracesFlag());
    act(() => {
      vi.advanceTimersByTime(skillTraces.SKILL_TRACES_FLAG_WAIT_MS - 1);
    });
    expect(hook.result.current.ready).toBe(false);

    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(hook.result.current).toEqual({ enabled: false, ready: true });
  });

  test("does not settle on an answer it hears before the latch clears", () => {
    vi.useFakeTimers();
    // Mounted on the sign-in page, before PostHog has an organization group.
    remote.groups = {};
    const hook = renderHook(() => skillTraces.useSkillTracesFlag());
    expect(hook.result.current.ready).toBe(false);

    remote.groups = { organization: "org-1" };
    signIn();
    // The hook subscribed first, so it hears this answer with the latch set.
    deliverFlags({ skillTraces: true });
    expect(organizationFlags.organizationFlagsPending()).toBe(false);
    expect(hook.result.current).toEqual({ enabled: false, ready: false });

    act(() => {
      vi.advanceTimersByTime(skillTraces.SKILL_TRACES_FLAG_WAIT_MS);
    });
    expect(hook.result.current).toEqual({ enabled: true, ready: true });
  });
});
