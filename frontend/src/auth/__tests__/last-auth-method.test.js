import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  clearPendingAuthMethod,
  confirmPendingAuthMethod,
  getLastAuthMethod,
  hasPendingProviderSignIn,
  markAuthMethodPending,
} from "../last-auth-method";

beforeEach(() => localStorage.clear());
afterEach(() => vi.useRealTimers());

describe("last auth method", () => {
  it("does not count a method that was only started", () => {
    markAuthMethodPending("passkey");
    expect(getLastAuthMethod()).toBeNull();
  });

  it("becomes last used once a session starts", () => {
    markAuthMethodPending("google");
    confirmPendingAuthMethod();
    expect(getLastAuthMethod()).toBe("google");
  });

  it("keeps the previous method when a later attempt never signs in", () => {
    markAuthMethodPending("github");
    confirmPendingAuthMethod();
    markAuthMethodPending("passkey"); // cancelled, no session
    expect(getLastAuthMethod()).toBe("github");
  });

  it("uses the latest started method when several were tried", () => {
    markAuthMethodPending("passkey");
    markAuthMethodPending("email");
    confirmPendingAuthMethod();
    expect(getLastAuthMethod()).toBe("email");
  });

  it("does nothing on a session start with no pending method", () => {
    confirmPendingAuthMethod();
    expect(getLastAuthMethod()).toBeNull();
  });

  it("drops a pending method when the attempt fails", () => {
    markAuthMethodPending("google");
    clearPendingAuthMethod();
    confirmPendingAuthMethod();
    expect(getLastAuthMethod()).toBeNull();
  });

  it("ignores a pending method older than 15 minutes", () => {
    vi.useFakeTimers();
    markAuthMethodPending("google"); // abandoned on the Google page
    vi.advanceTimersByTime(16 * 60 * 1000);
    confirmPendingAuthMethod(); // a later, unrelated session start
    expect(getLastAuthMethod()).toBeNull();
  });

  it("confirms only once", () => {
    markAuthMethodPending("sso");
    confirmPendingAuthMethod();
    markAuthMethodPending("passkey"); // cancelled
    clearPendingAuthMethod();
    confirmPendingAuthMethod();
    expect(getLastAuthMethod()).toBe("sso");
  });

  it.each([
    ["google", true],
    ["github", true],
    ["microsoft", true],
    ["sso", true],
    ["email", false],
    ["passkey", false],
  ])("a started %s sign-in comes back from a provider: %s", (method, back) => {
    markAuthMethodPending(method);
    expect(hasPendingProviderSignIn()).toBe(back);
  });

  it("expects no provider without a recent, unfinished start", () => {
    expect(hasPendingProviderSignIn()).toBe(false);

    localStorage.setItem("fagi.pendingAuthMethod", "not json");
    expect(hasPendingProviderSignIn()).toBe(false);

    markAuthMethodPending("google");
    confirmPendingAuthMethod();
    expect(hasPendingProviderSignIn()).toBe(false);

    vi.useFakeTimers();
    markAuthMethodPending("google");
    vi.advanceTimersByTime(16 * 60 * 1000);
    expect(hasPendingProviderSignIn()).toBe(false);
  });
});
