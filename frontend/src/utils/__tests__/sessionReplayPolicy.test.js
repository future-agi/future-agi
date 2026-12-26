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
      "/review",
      "/mcp/authorize",
      "/mcp/oauth",
      "/saml2_auth",
      "/sos",
      "/integrations/slack/callback",
      "/dashboard/skills/webhooks",
    ]);
    for (const [path, blocked] of [
      ["/auth/jwt/login", true],
      ["/shared/example-token", true],
      ["/review/example-token", true],
      ["/dashboard/develop/dataset-id/review/queue-id", false],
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
    "/dashboard/error%2Dfeed",
    "/dashboard/error%2dfeed/issue-1",
    "/Dashboard/Error-Feed",
    "/dashboard/error%2Dfeed/%ZZ",
    "/dashboard/insights",
    "/dashboard/insights/project-id/reports",
    "/dashboard/topics",
    "/dashboard/topics/project-id/changes/one",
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

  it.each(["/dashboard/skills/webhooks", "/dashboard/skills/webhooks/"])(
    "always blocks the route that shows a signing secret: %s",
    (pathname) => {
      expect(policy.isSessionReplayBlockedPath(pathname)).toBe(true);
      expect(
        policy.SESSION_REPLAY_URL_BLOCKLIST.some(({ url }) =>
          new RegExp(url).test(`https://app.futureagi.com${pathname}`),
        ),
      ).toBe(true);
    },
  );

  it("treats only the credential routes as sensitive for every recorder", () => {
    expect(policy.isSensitiveReplayPath("/dashboard/skills/webhooks")).toBe(
      true,
    );
    expect(policy.isSensitiveReplayPath("/dashboard/skills/webhooks/")).toBe(
      true,
    );
    expect(
      policy.isSensitiveReplayPath("/dashboard/skills/webhooks-help"),
    ).toBe(false);
    expect(policy.isSensitiveReplayPath("/dashboard/skills")).toBe(false);
    // Performance pauses stay PostHog-only.
    expect(policy.isSensitiveReplayPath("/dashboard/observe")).toBe(false);
  });

  it("does not block other Skills pages", () => {
    expect(policy.isSessionReplayBlockedPath("/dashboard/skills")).toBe(false);
    expect(
      policy.isSessionReplayBlockedPath("/dashboard/skills/webhooks-help"),
    ).toBe(false);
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
      expect(
        blocklistMatches(policy.SESSION_REPLAY_URL_BLOCKLIST, pathname),
      ).toBe(true);
    },
  );

  it("produces a PostHog regex block for every configured prefix", () => {
    const {
      SESSION_REPLAY_URL_BLOCKLIST,
      SESSION_REPLAY_BLOCKED_PATH_PREFIXES,
    } = policy;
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
  it("cannot drop the sensitive routes", async () => {
    const policy = await loadPolicy(undefined, "/dashboard/observe");
    expect(policy.SESSION_REPLAY_BLOCKED_PATH_PREFIXES).toEqual([
      "/dashboard/observe",
      "/auth",
      "/shared",
      "/review",
      "/mcp/authorize",
      "/mcp/oauth",
      "/saml2_auth",
      "/sos",
      "/integrations/slack/callback",
      "/dashboard/skills/webhooks",
    ]);
    expect(policy.isSessionReplayBlockedPath("/dashboard/skills/webhooks")).toBe(
      true,
    );
    expect(policy.isSessionReplayBlockedPath("/dashboard/tasks")).toBe(false);
    expect(policy.SESSION_REPLAY_URL_BLOCKLIST).toHaveLength(10);
  });
});

describe("replay input masking", () => {
  const originalUrl = window.location.href;
  const typed = "user@example.com";
  const hidden = "*".repeat(typed.length);
  let policy;

  beforeEach(async () => {
    policy = await loadPolicy(undefined, undefined);
  });
  afterEach(() => {
    window.history.replaceState(null, "", originalUrl);
  });

  const at = (pathname) => window.history.replaceState(null, "", pathname);
  const field = (type, attributes = {}) => {
    const element = document.createElement(
      type === "textarea" ? "textarea" : "input",
    );
    if (type !== "textarea") element.type = type;
    for (const [name, value] of Object.entries(attributes)) {
      element.setAttribute(name, value);
    }
    return element;
  };
  const TYPED_FIELDS = ["email", "text", "tel", "search", "number", "textarea"];

  it.each([
    "/auth/jwt/login",
    "/auth/jwt/register",
    "/auth/jwt/forget-password",
    "/auth/jwt/verify/id/example",
    "/auth/jwt/invitation/accept/id/example",
    "/auth/jwt/invitation/set-password/id/example",
    "/AUTH/jwt/login",
    "/%61uth/jwt/login",
  ])("masks every typed value on %s", (pathname) => {
    at(pathname);
    for (const type of TYPED_FIELDS) {
      expect(policy.maskReplayInput(typed, field(type))).toBe(hidden);
    }
  });

  it.each(["/dashboard/develop", "/dashboard/user-settings", "/authoring"])(
    "records typed values on %s unchanged",
    (pathname) => {
      at(pathname);
      for (const type of TYPED_FIELDS) {
        expect(policy.maskReplayInput(typed, field(type))).toBe(typed);
      }
    },
  );

  it.each(["/dashboard/develop", "/auth/jwt/login"])(
    "always masks passwords on %s",
    (pathname) => {
      at(pathname);
      expect(policy.maskReplayInput("secret", field("password"))).toBe(
        "******",
      );
      // A password field switched to text, as the recorder marks it.
      expect(
        policy.maskReplayInput(
          "secret",
          field("text", { "data-rr-is-password": "true" }),
        ),
      ).toBe("******");
    },
  );

  it("masks inside an authentication page root after the path has changed", () => {
    at("/dashboard/develop");
    const root = document.createElement("main");
    root.className = policy.AUTH_REPLAY_MASK_CLASS;
    const input = field("email");
    root.append(input);
    expect(policy.maskReplayInput(typed, input)).toBe(hidden);
    expect(policy.maskReplayInput(typed, field("email"))).toBe(typed);
  });

  it("hands every typed input type to the mask function, but not select", () => {
    for (const type of [...TYPED_FIELDS, "password", "url"]) {
      expect(policy.REPLAY_MASK_INPUT_TYPES[type]).toBe(true);
    }
    expect(policy.REPLAY_MASK_INPUT_TYPES).not.toHaveProperty("select");
  });
});
