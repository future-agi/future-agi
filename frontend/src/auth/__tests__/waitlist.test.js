import { describe, expect, it } from "vitest";

import { WAITLIST_LAUNCH_URL } from "src/config-global";

import {
  BUILD_STEP,
  ORG_SETUP_STEP,
  buildPostText,
  gatedHomePath,
  isGatedAllowedPath,
  isOrgSetupPending,
  isWaitlistGated,
  isWaitlistedError,
  orgSetupPath,
  parsePostUrl,
  profilingStepIndex,
  xIntentUrl,
} from "../waitlist";

describe("isWaitlistGated", () => {
  it.each(["waitlisted", "priority_review"])("gates %s", (status) => {
    expect(isWaitlistGated({ waitlist_status: status })).toBe(true);
  });

  it.each(["granted", null, undefined, ""])("does not gate %s", (status) => {
    expect(isWaitlistGated({ waitlist_status: status })).toBe(false);
  });

  it("does not gate a missing user", () => {
    expect(isWaitlistGated(null)).toBe(false);
    expect(isWaitlistGated(undefined)).toBe(false);
  });
});

describe("isOrgSetupPending", () => {
  it.each(["granted", null, undefined])(
    "is pending for org_setup_pending true and status %s",
    (status) => {
      expect(
        isOrgSetupPending({ waitlist_status: status, org_setup_pending: true }),
      ).toBe(true);
    },
  );

  it.each(["waitlisted", "priority_review"])(
    "is never pending while gated (%s)",
    (status) => {
      expect(
        isOrgSetupPending({ waitlist_status: status, org_setup_pending: true }),
      ).toBe(false);
    },
  );

  it.each([false, null, undefined, "true"])(
    "is not pending for org_setup_pending %s",
    (value) => {
      expect(
        isOrgSetupPending({
          waitlist_status: "granted",
          org_setup_pending: value,
        }),
      ).toBe(false);
    },
  );

  it("is not pending without a user", () => {
    expect(isOrgSetupPending(null)).toBe(false);
  });
});

describe("paths", () => {
  it("routes org setup to the team step", () => {
    expect(ORG_SETUP_STEP).toBe(2);
    expect(orgSetupPath()).toBe("/auth/jwt/setup-org?step=2");
  });

  it.each([
    ["role", 0, "/auth/jwt/setup-org?step=0"],
    ["goals", 1, "/auth/jwt/setup-org?step=1"],
    ["building", BUILD_STEP, "/auth/jwt/setup-org?step=3"],
    ["done", undefined, "/auth/jwt/waitlist"],
    ["something_new", undefined, "/auth/jwt/waitlist"],
    [undefined, undefined, "/auth/jwt/waitlist"],
  ])("maps profiling_step %s", (step, index, path) => {
    const user = { waitlist_status: "waitlisted", profiling_step: step };
    expect(profilingStepIndex(user)).toBe(index);
    expect(gatedHomePath(user)).toBe(path);
  });

  it.each([
    ["/auth/jwt/setup-org", true],
    ["/auth/jwt/waitlist", true],
    ["/auth/jwt/waitlist/", false],
    ["/auth/jwt/login", false],
    ["/dashboard/develop", false],
    ["/", false],
  ])("allows %s while gated: %s", (pathname, allowed) => {
    expect(isGatedAllowedPath(pathname)).toBe(allowed);
  });
});

describe("isWaitlistedError", () => {
  it("matches the interceptor's rejection shape", () => {
    expect(isWaitlistedError({ code: "waitlisted", statusCode: 403 })).toBe(
      true,
    );
  });

  it("matches a raw axios error", () => {
    expect(
      isWaitlistedError({ code: "waitlisted", response: { status: 403 } }),
    ).toBe(true);
  });

  it.each([
    [{ code: "waitlisted", statusCode: 401 }],
    [{ code: "permission_denied", statusCode: 403 }],
    [{ statusCode: 403 }],
    [null],
    [undefined],
  ])("ignores %j", (error) => {
    expect(isWaitlistedError(error)).toBe(false);
  });
});

describe("parsePostUrl", () => {
  it.each([
    ["https://x.com/a_b/status/123", "a_b", "123"],
    ["https://twitter.com/a_b/status/123", "a_b", "123"],
    ["https://x.com/a_b/status/123/", "a_b", "123"],
    ["https://x.com/a_b/status/123?s=20", "a_b", "123"],
    ["https://x.com/a_b/status/123?s=20&t=x", "a_b", "123"],
    ["  https://x.com/a_b/status/123?s=20  ", "a_b", "123"],
    [
      "https://x.com/a_b/status/12345678901234567890",
      "a_b",
      "12345678901234567890",
    ],
    ["https://x.com/abcdefghijklmno/status/1", "abcdefghijklmno", "1"],
  ])("accepts %s", (raw, handle, id) => {
    expect(parsePostUrl(raw)).toEqual({ handle, id });
  });

  it.each([
    "https://X.com/a/status/1",
    "https://Twitter.com/a/status/1",
    "https://www.x.com/a/status/1",
    "https://mobile.twitter.com/a/status/1",
    "https://x.com/a/status/1#frag",
    "https://x.com/a/status/1?s=1#frag",
    "http://x.com/a/status/1",
    "x.com/u/status/1",
    "https://x.com.evil.io/a/status/1",
    "https://evilx.com/a/status/1",
    "https://user@x.com/a/status/1",
    "https://x.com:443/a/status/1",
    "https://x.com/a/status/1/photo/1",
    "https://x.com/a/status/123456789012345678901",
    "https://x.com/a/status/0",
    "https://x.com/a/status/000",
    "https://x.com/abcdefghijklmnop/status/1",
    "https://x.com/a-b/status/1",
    "https://x.com/a/status/12ab",
    "https://x.com/i/web/status/1",
    "",
    null,
    undefined,
  ])("rejects %s", (raw) => {
    expect(parsePostUrl(raw)).toBeNull();
  });
});

describe("buildPostText", () => {
  it("builds the post text around the trimmed answer", () => {
    expect(buildPostText("  an eval bot  ", "https://example.com/l")).toBe(
      "an eval bot\nBuilding it with @FutureAGI_ https://example.com/l",
    );
  });

  it("stays within X's 280 limit for a 200-character answer", () => {
    const text = buildPostText("a".repeat(200), WAITLIST_LAUNCH_URL);
    // X counts any URL as 23 characters.
    const weighted = text.replace(WAITLIST_LAUNCH_URL, "u".repeat(23)).length;
    expect(weighted).toBeLessThanOrEqual(280);
    expect(text.length).toBeLessThanOrEqual(280);
  });
});

describe("xIntentUrl", () => {
  it("encodes characters that would break the query", () => {
    const text = "a & b # c ? d\ne 🚀";
    const url = xIntentUrl(text);
    const prefix = "https://x.com/intent/post?text=";
    expect(url.startsWith(prefix)).toBe(true);
    const encoded = url.slice(prefix.length);
    expect(encoded).not.toMatch(/[&#?\n ]/);
    expect(new URL(url).searchParams.get("text")).toBe(text);
  });
});
