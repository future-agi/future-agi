import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { resolveSentryRelease, scrubSentryUserPii } from "../sentry-privacy";

describe("resolveSentryRelease", () => {
  it("prefers runtime VITE_SENTRY_RELEASE over runtime and build VITE_APP_VERSION", () => {
    expect(
      resolveSentryRelease(
        { VITE_SENTRY_RELEASE: "v1.68.0", VITE_APP_VERSION: "v1.67.0" },
        { VITE_SENTRY_RELEASE: "v1.66.0", VITE_APP_VERSION: "v1.65.0" },
      ),
    ).toBe("v1.68.0");
  });

  it("falls back through runtime VITE_APP_VERSION to build env vars", () => {
    expect(
      resolveSentryRelease(
        { VITE_SENTRY_RELEASE: "", VITE_APP_VERSION: "  v1.68.1  " },
        { VITE_APP_VERSION: "v1.65.0" },
      ),
    ).toBe("v1.68.1");
    expect(
      resolveSentryRelease(
        {},
        { VITE_SENTRY_RELEASE: "frontend@2026.12.16", VITE_APP_VERSION: "v1.0" },
      ),
    ).toBe("frontend@2026.12.16");
    expect(
      resolveSentryRelease(undefined, { VITE_APP_VERSION: "v1.68.2" }),
    ).toBe("v1.68.2");
  });

  it("ignores blank and placeholder release values", () => {
    expect(
      resolveSentryRelease(
        { VITE_SENTRY_RELEASE: "dev", VITE_APP_VERSION: "latest" },
        { VITE_SENTRY_RELEASE: "unknown", VITE_APP_VERSION: "   " },
      ),
    ).toBeUndefined();
  });
});

describe("scrubSentryUserPii", () => {
  it("strips ip_address, email, and username while retaining non-PII user.id", () => {
    const scrubbed = scrubSentryUserPii({
      message: "boom",
      user: {
        id: "user-123",
        ip_address: "203.0.113.10",
        email: "person@example.invalid",
        username: "person",
      },
    });
    expect(scrubbed).toEqual({
      message: "boom",
      user: { id: "user-123" },
    });
  });

  it("drops event.user entirely when only PII fields were present", () => {
    const scrubbed = scrubSentryUserPii({
      type: "transaction",
      user: { ip_address: "{{auto}}", email: "person@example.invalid" },
    });
    expect(scrubbed).toEqual({ type: "transaction" });
    expect("user" in scrubbed).toBe(false);
  });

  it("strips client IP headers from event.request.headers case-insensitively", () => {
    const scrubbed = scrubSentryUserPii({
      request: {
        url: "https://app.invalid/auth/jwt/login",
        headers: {
          "X-Forwarded-For": "203.0.113.10",
          "x-real-ip": "203.0.113.10",
          "CF-Connecting-IP": "203.0.113.10",
          "Content-Type": "application/json",
        },
      },
    });
    expect(scrubbed.request.headers).toEqual({
      "Content-Type": "application/json",
    });
  });
});

describe("main.jsx Sentry privacy wiring", () => {
  it("wires resolveSentryRelease and scrubSentryUserPii into Sentry.init", () => {
    const mainSrc = readFileSync("src/main.jsx", "utf8");
    expect(mainSrc).toContain("release: resolveSentryRelease()");
    expect(mainSrc).toContain("scrubSentryUserPii(");
    expect(mainSrc).toContain("sendDefaultPii: false");
  });
});
