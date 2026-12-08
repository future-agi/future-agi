// Do not record authentication pages, even when the dashboard policy is replaced.
// Sign-in pages and shared links (whose path carries an access token).
const MANDATORY_BLOCKED_PATH_PREFIXES = ["/auth", "/shared"];

const DEFAULT_BLOCKED_PATH_PREFIXES = [
  "/dashboard/observe",
  "/dashboard/users",
  "/dashboard/dashboards",
  "/dashboard/tasks",
  "/dashboard/annotations",
  "/dashboard/error-feed",
  "/dashboard/insights",
];

const runtimeBlockedPrefixes =
  typeof window === "undefined"
    ? undefined
    : window.__FUTURE_AGI_CONFIG__?.VITE_SESSION_REPLAY_BLOCKED_PATH_PREFIXES;
const configuredBlockedPrefixes =
  runtimeBlockedPrefixes !== undefined &&
  String(runtimeBlockedPrefixes).trim() !== ""
    ? runtimeBlockedPrefixes
    : import.meta.env.VITE_SESSION_REPLAY_BLOCKED_PATH_PREFIXES;

const optionalPrefixes =
  typeof configuredBlockedPrefixes === "string" &&
  configuredBlockedPrefixes.trim() !== ""
    ? configuredBlockedPrefixes
        .split(",")
        .map((prefix) => prefix.trim())
        .filter(Boolean)
    : DEFAULT_BLOCKED_PATH_PREFIXES;

const normalizePathname = (pathname) => {
  if (typeof pathname !== "string" || pathname.length === 0) return "/";
  return pathname.split(/[?#]/, 1)[0].replace(/\/$/, "") || "/";
};

export const SESSION_REPLAY_BLOCKED_PATH_PREFIXES = [
  ...new Set([
    ...optionalPrefixes.map(normalizePathname),
    ...MANDATORY_BLOCKED_PATH_PREFIXES,
  ]),
];

const escapeRegExp = (value) => value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

// The router matches decoded letters case-insensitively; PostHog tests raw URLs.
const mandatoryPattern = (prefix) =>
  escapeRegExp(prefix).replace(/[a-z]/g, (lower) => {
    const forms = [lower, lower.toUpperCase()].flatMap((letter) => [
      letter,
      `%${letter.charCodeAt(0).toString(16)}`.replace(
        /[a-f]/g,
        (c) => `[${c}${c.toUpperCase()}]`,
      ),
    ]);
    return `(?:${forms.join("|")})`;
  });
const mandatoryPath = new RegExp(
  `^(?:${MANDATORY_BLOCKED_PATH_PREFIXES.map(mandatoryPattern).join("|")})(?:/|$)`,
);
export const isMandatoryReplayBlockedPath = (pathname) =>
  mandatoryPath.test(normalizePathname(pathname));

export const isSessionReplayBlockedPath = (pathname) => {
  const path = normalizePathname(pathname);
  return (
    isMandatoryReplayBlockedPath(path) ||
    SESSION_REPLAY_BLOCKED_PATH_PREFIXES.some(
      (prefix) => path === prefix || path.startsWith(`${prefix}/`),
    )
  );
};

export const SESSION_REPLAY_URL_BLOCKLIST =
  SESSION_REPLAY_BLOCKED_PATH_PREFIXES.map((prefix) => ({
    url: MANDATORY_BLOCKED_PATH_PREFIXES.includes(prefix)
      ? `^(?:https?://[^/?#]+)?${mandatoryPattern(prefix)}(?:[/?#]|$)`
      : `${escapeRegExp(prefix)}(?:[/?#]|$)`,
    matching: "regex",
  }));
