import { beforeEach, describe, expect, it } from "vitest";

import {
  confirmPendingAuthMethod,
  getLastAuthMethod,
  markAuthMethodPending,
} from "../last-auth-method";

beforeEach(() => localStorage.clear());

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
});
