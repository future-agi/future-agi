import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const key = "VITE_SESSION_REPLAY_BLOCKED_PATH_PREFIXES";
function loadPolicy(env, runtime) {
  vi.resetModules();
  vi.stubEnv(key, env);
  vi.stubGlobal("__FUTURE_AGI_CONFIG__", { [key]: runtime });
  return import("../sessionReplayPolicy");
}

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

const blocklistMatches = (rules, path) =>
  rules.some(({ url }) => new RegExp(url).test(`https://app.invalid${path}`));

describe("sessionReplayPolicy overrides", () => {
  it.each([
    ["environment", "/custom,/custom/", undefined],
    ["runtime", "/env-only", "/custom,/custom/"],
    ["overlapping", "/custom,/auth/,/auth", undefined],
  ])("keeps the mandatory rule with a %s override", async (_, env, runtime) => {
    const policy = await loadPolicy(env, runtime);
    expect(policy.SESSION_REPLAY_BLOCKED_PATH_PREFIXES).toEqual([
      "/custom",
      "/auth",
      "/shared",
    ]);
    for (const [path, blocked] of [
      ["/auth/jwt/login", true],
      ["/shared/example-token", true],
      ["/custom/item", true],
      ["/env-only", false],
      ["/dashboard/observe", false],
      ["/dashboard?next=/auth/jwt/login", false],
    ]) {
      expect(policy.isSessionReplayBlockedPath(path)).toBe(blocked);
      expect(blocklistMatches(policy.SESSION_REPLAY_URL_BLOCKLIST, path)).toBe(
        blocked,
      );
    }
  });
});

describe("sessionReplayPolicy", () => {
  let policy;
  beforeEach(async () => {
    policy = await loadPolicy(undefined, undefined);
  });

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
    expect(policy.isSessionReplayBlockedPath(pathname)).toBe(true);
  });

  it.each([
    "/dashboard/develop",
    "/dashboard/prompt",
    "/dashboard/user-settings",
    "/authoring",
    "/dashboard/develop?next=/auth/jwt/login",
  ])("does not overmatch route %s", (pathname) => {
    expect(policy.isSessionReplayBlockedPath(pathname)).toBe(false);
  });

  it.each([
    "/auth",
    "/auth/jwt/login",
    "/AUTH/jwt/login",
    "/%61uth/jwt/login",
    "/shared/example-token",
  ])(
    "blocks the authentication or shared-link route %s by default",
    (pathname) => {
      expect(policy.isSessionReplayBlockedPath(pathname)).toBe(true);
      expect(blocklistMatches(policy.SESSION_REPLAY_URL_BLOCKLIST, pathname)).toBe(
        true,
      );
    },
  );

  it("produces a PostHog regex block for every configured prefix", () => {
    const { SESSION_REPLAY_URL_BLOCKLIST, SESSION_REPLAY_BLOCKED_PATH_PREFIXES } =
      policy;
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
