import { describe, expect, it } from "vitest";

import { isDeadTwoFactorSession } from "../two-factor-errors";

// Messages from accounts/views/two_factor_views.py.
describe("isDeadTwoFactorSession", () => {
  it.each([
    "Invalid or expired verification session.",
    "Invalid verification session.",
  ])("sends the user back to log in for %s", (message) => {
    expect(isDeadTwoFactorSession({ error: message })).toBe(true);
  });

  it.each([
    "Invalid code. Please try again.",
    "Invalid or already used recovery code.",
    "WebAuthn challenge expired.",
    "Passkey verification failed.",
  ])("keeps the user on the two-factor screen for %s", (message) => {
    expect(isDeadTwoFactorSession({ error: message })).toBe(false);
  });

  it("keeps the user on the screen when there is no message", () => {
    expect(isDeadTwoFactorSession(undefined)).toBe(false);
    expect(isDeadTwoFactorSession({})).toBe(false);
  });
});
