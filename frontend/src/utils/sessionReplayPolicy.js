const DEFAULT_BLOCKED_PATH_PREFIXES = [
  "/dashboard/observe",
  "/dashboard/users",
  "/dashboard/dashboards",
  "/dashboard/tasks",
  "/dashboard/annotations",
  "/dashboard/error-feed",
  "/dashboard/insights",
];

// Routes that show one-time secrets or credential-bearing URLs. Always blocked:
// a runtime or build-time list can add routes but never remove these.
export const SENSITIVE_REPLAY_PATH_PREFIXES = ["/dashboard/skills/webhooks"];

const runtimeBlockedPrefixes =
  typeof window === "undefined"
    ? undefined
    : window.__FUTURE_AGI_CONFIG__?.VITE_SESSION_REPLAY_BLOCKED_PATH_PREFIXES;
const configuredBlockedPrefixes =
  runtimeBlockedPrefixes !== undefined &&
  String(runtimeBlockedPrefixes).trim() !== ""
    ? runtimeBlockedPrefixes
    : import.meta.env.VITE_SESSION_REPLAY_BLOCKED_PATH_PREFIXES;

const configuredOrDefault = configuredBlockedPrefixes
  ? configuredBlockedPrefixes
      .split(",")
      .map((prefix) => prefix.trim())
      .filter(Boolean)
  : DEFAULT_BLOCKED_PATH_PREFIXES;

export const SESSION_REPLAY_BLOCKED_PATH_PREFIXES = [
  ...new Set([...configuredOrDefault, ...SENSITIVE_REPLAY_PATH_PREFIXES]),
];

const normalizePathname = (pathname) => {
  if (typeof pathname !== "string" || pathname.length === 0) return "/";
  return pathname.split(/[?#]/, 1)[0].replace(/\/$/, "") || "/";
};

const matchesPrefix = (prefixes, pathname) => {
  const normalizedPathname = normalizePathname(pathname);

  return prefixes.some((prefix) => {
    const normalizedPrefix = normalizePathname(prefix);
    return (
      normalizedPathname === normalizedPrefix ||
      normalizedPathname.startsWith(`${normalizedPrefix}/`)
    );
  });
};

export const isSessionReplayBlockedPath = (pathname) =>
  matchesPrefix(SESSION_REPLAY_BLOCKED_PATH_PREFIXES, pathname);

// Only the sensitive routes: the rest of the blocklist is a PostHog
// performance pause, not a privacy rule, and other recorders keep it.
export const isSensitiveReplayPath = (pathname) =>
  matchesPrefix(SENSITIVE_REPLAY_PATH_PREFIXES, pathname);

// Elements every session replay recorder skips. PostHog never records
// `.ph-no-capture`; Sentry Replay records an element matching its `block`
// selectors (see sentry-replay.ts) only as a same-size placeholder with no
// child content, so text, input values and labels such as aria-label inside
// it are not recorded.
export const NO_REPLAY_CLASS = "ph-no-capture";
export const NO_REPLAY_PROPS = {
  className: NO_REPLAY_CLASS,
  "data-sentry-block": "true",
};
export const NO_REPLAY_SELECTORS = [
  `.${NO_REPLAY_CLASS}`,
  "[data-sentry-block]",
];

const escapeRegExp = (value) => value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

export const SESSION_REPLAY_URL_BLOCKLIST =
  SESSION_REPLAY_BLOCKED_PATH_PREFIXES.map((prefix) => ({
    url: `${escapeRegExp(normalizePathname(prefix))}(?:[/?#]|$)`,
    matching: "regex",
  }));
