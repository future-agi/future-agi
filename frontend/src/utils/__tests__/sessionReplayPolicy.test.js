import { afterEach, describe, expect, it, vi } from "vitest";

import {
  isSensitiveReplayPath,
  isSessionReplayBlockedPath,
  SESSION_REPLAY_BLOCKED_PATH_PREFIXES,
  SESSION_REPLAY_URL_BLOCKLIST,
} from "../sessionReplayPolicy";

describe("sessionReplayPolicy", () => {
  it.each([
    "/dashboard/observe",
    "/dashboard/observe/project-id/llm-tracing",
    "/dashboard/users/guest-1",
    "/dashboard/dashboards/dashboard-id",
    "/dashboard/tasks/create",
    "/dashboard/annotations/queues/queue-id",
    "/dashboard/error-feed",
    "/dashboard/insights",
    "/dashboard/insights/project-id/reports",
  ])("blocks mutation-heavy route %s", (pathname) => {
    expect(isSessionReplayBlockedPath(pathname)).toBe(true);
  });

  it.each([
    "/dashboard/develop",
    "/dashboard/prompt",
    "/dashboard/user-settings",
    "/auth/jwt/login",
  ])("does not overmatch route %s", (pathname) => {
    expect(isSessionReplayBlockedPath(pathname)).toBe(false);
  });

  it.each(["/dashboard/skills/webhooks", "/dashboard/skills/webhooks/"])(
    "always blocks the route that shows a signing secret: %s",
    (pathname) => {
      expect(isSessionReplayBlockedPath(pathname)).toBe(true);
      expect(
        SESSION_REPLAY_URL_BLOCKLIST.some(({ url }) =>
          new RegExp(url).test(`https://app.futureagi.com${pathname}`),
        ),
      ).toBe(true);
    },
  );

  it("treats only the credential routes as sensitive for every recorder", () => {
    expect(isSensitiveReplayPath("/dashboard/skills/webhooks")).toBe(true);
    expect(isSensitiveReplayPath("/dashboard/skills/webhooks/")).toBe(true);
    expect(isSensitiveReplayPath("/dashboard/skills/webhooks-help")).toBe(
      false,
    );
    expect(isSensitiveReplayPath("/dashboard/skills")).toBe(false);
    // Performance pauses stay PostHog-only.
    expect(isSensitiveReplayPath("/dashboard/observe")).toBe(false);
  });

  it("does not block other Skills pages", () => {
    expect(isSessionReplayBlockedPath("/dashboard/skills")).toBe(false);
    expect(isSessionReplayBlockedPath("/dashboard/skills/webhooks-help")).toBe(
      false,
    );
  });

  it("produces a PostHog regex block for every configured prefix", () => {
    expect(SESSION_REPLAY_URL_BLOCKLIST).toHaveLength(
      SESSION_REPLAY_BLOCKED_PATH_PREFIXES.length,
    );

    for (const { url, matching } of SESSION_REPLAY_URL_BLOCKLIST) {
      expect(matching).toBe("regex");
      const expression = new RegExp(url);
      expect(
        SESSION_REPLAY_BLOCKED_PATH_PREFIXES.some((prefix) =>
          expression.test(`https://app.futureagi.com${prefix}`),
        ),
      ).toBe(true);
    }
  });
});

describe("sessionReplayPolicy with an operator-configured list", () => {
  afterEach(() => {
    delete window.__FUTURE_AGI_CONFIG__;
    vi.resetModules();
  });

  it("cannot drop the sensitive routes", async () => {
    window.__FUTURE_AGI_CONFIG__ = {
      VITE_SESSION_REPLAY_BLOCKED_PATH_PREFIXES: "/dashboard/observe",
    };
    vi.resetModules();
    const policy = await import("../sessionReplayPolicy");
    expect(policy.SESSION_REPLAY_BLOCKED_PATH_PREFIXES).toEqual([
      "/dashboard/observe",
      "/dashboard/skills/webhooks",
    ]);
    expect(policy.isSessionReplayBlockedPath("/dashboard/skills/webhooks")).toBe(
      true,
    );
    expect(policy.isSessionReplayBlockedPath("/dashboard/tasks")).toBe(false);
    expect(policy.SESSION_REPLAY_URL_BLOCKLIST).toHaveLength(2);
  });
});
