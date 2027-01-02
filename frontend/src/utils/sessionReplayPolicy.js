// Do not record authentication pages, even when the dashboard policy is replaced.
// Sign-in pages, and shared and outside review links (whose path carries an
// access token).
const MANDATORY_BLOCKED_PATH_PREFIXES = [
  "/auth",
  "/shared",
  "/review",
  "/mcp/authorize",
  "/mcp/oauth",
  "/saml2_auth",
  "/sos",
  "/integrations/slack/callback",
];

const DEFAULT_BLOCKED_PATH_PREFIXES = [
  "/dashboard/observe",
  "/dashboard/users",
  "/dashboard/dashboards",
  "/dashboard/tasks",
  "/dashboard/annotations",
  "/dashboard/error-feed",
  "/dashboard/insights",
  "/dashboard/topics",
];

// Routes that show one-time secrets or credential-bearing URLs. Always blocked:
// a runtime or build-time list can add routes but never remove these.
const SENSITIVE_REPLAY_PATH_PREFIXES = ["/dashboard/skills/webhooks"];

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

const decodePathPercentEncoding = (pathname) => {
  try {
    return decodeURIComponent(pathname);
  } catch {
    return pathname.replace(/%[0-9a-fA-F]{2}/g, (token) => {
      try {
        return decodeURIComponent(token);
      } catch {
        return token;
      }
    });
  }
};

const normalizePathname = (pathname) => {
  if (typeof pathname !== "string" || pathname.length === 0) return "/";
  return pathname.split(/[?#]/, 1)[0].replace(/\/$/, "") || "/";
};

const normalizePathForMatch = (pathname) =>
  normalizePathname(decodePathPercentEncoding(normalizePathname(pathname))).toLowerCase();

// A path matches a prefix when it is the prefix or sits under it, compared in
// the decoded, lower-case form the router matches.
const matchesNormalizedPrefix = (normalizedPrefixes, pathname) => {
  const decodedPath = normalizePathForMatch(pathname);
  return normalizedPrefixes.some(
    (prefix) => decodedPath === prefix || decodedPath.startsWith(`${prefix}/`),
  );
};

export const SESSION_REPLAY_BLOCKED_PATH_PREFIXES = [
  ...new Set([
    ...optionalPrefixes.map(normalizePathname),
    ...MANDATORY_BLOCKED_PATH_PREFIXES,
    ...SENSITIVE_REPLAY_PATH_PREFIXES,
  ]),
];

const NORMALIZED_BLOCKED_PREFIXES =
  SESSION_REPLAY_BLOCKED_PATH_PREFIXES.map(normalizePathForMatch);

const NORMALIZED_SENSITIVE_PREFIXES =
  SENSITIVE_REPLAY_PATH_PREFIXES.map(normalizePathForMatch);

// Only the sensitive routes: the rest of the blocklist is a PostHog
// performance pause, not a privacy rule, and other recorders keep it.
export const isSensitiveReplayPath = (pathname) =>
  matchesNormalizedPrefix(NORMALIZED_SENSITIVE_PREFIXES, pathname);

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
    matchesNormalizedPrefix(NORMALIZED_BLOCKED_PREFIXES, path)
  );
};

export const SESSION_REPLAY_URL_BLOCKLIST =
  SESSION_REPLAY_BLOCKED_PATH_PREFIXES.map((prefix) => ({
    url: MANDATORY_BLOCKED_PATH_PREFIXES.includes(prefix)
      ? `^(?:https?://[^/?#]+)?${mandatoryPattern(prefix)}(?:[/?#]|$)`
      : `${escapeRegExp(prefix)}(?:[/?#]|$)`,
    matching: "regex",
  }));

// Authentication page roots, and toasts raised on pages replay must not show,
// carry this class. It is the PostHog recorder's default text-mask class, so
// replay masks text inside them wherever they render.
export const AUTH_REPLAY_MASK_CLASS = "ph-mask";

// Elements with this class are left out of replay altogether, text and
// attributes both, and autocapture skips them. It is the PostHog recorder's
// default block class (posthog-js 1.360.2 recorder: blockClass
// 'ph-no-capture').
export const REPLAY_BLOCK_CLASS = "ph-no-capture";

// The recorder calls maskInputFn only for the input types listed here. These
// are the types its maskAllInputs option covers, except select, so the
// recorded option selection stays as before.
export const REPLAY_MASK_INPUT_TYPES = {
  color: true,
  date: true,
  "datetime-local": true,
  email: true,
  month: true,
  number: true,
  range: true,
  search: true,
  tel: true,
  text: true,
  time: true,
  url: true,
  week: true,
  textarea: true,
  password: true,
};

// Same test the recorder uses: the recorder marks a password field whose
// type was switched to text so that it stays a password.
const isPasswordInput = (element) =>
  element?.type === "password" ||
  Boolean(element?.hasAttribute?.("data-rr-is-password"));

// Decided when the recorder serializes each input value: passwords are masked
// everywhere, and every value on pages replay must not show (authentication
// and shared pages) or inside an authentication page root. Other values are
// recorded unchanged.
export const maskReplayInput = (text, element) => {
  const masked = "*".repeat(String(text ?? "").length);
  try {
    if (
      isPasswordInput(element) ||
      isMandatoryReplayBlockedPath(globalThis.window?.location?.pathname) ||
      element?.closest?.(`.${AUTH_REPLAY_MASK_CLASS}`)
    ) {
      return masked;
    }
    return text;
  } catch {
    return masked;
  }
};
