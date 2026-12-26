// Pure Sentry privacy and release helpers (zero imports so startup chunk stays lean).

const PLACEHOLDER_RELEASES = new Set(["", "unknown", "latest", "dev"]);

const USER_PII_FIELDS = new Set(["ip_address", "email", "username"]);

const IP_HEADER_NAMES = new Set([
  "x-forwarded-for",
  "x-real-ip",
  "cf-connecting-ip",
  "true-client-ip",
  "forwarded",
]);

function normalizeRelease(value) {
  if (typeof value !== "string") return undefined;
  const trimmed = value.trim();
  if (!trimmed || PLACEHOLDER_RELEASES.has(trimmed.toLowerCase())) {
    return undefined;
  }
  return trimmed;
}

/**
 * Resolve the Sentry release identifier with runtime-over-build precedence.
 * Ignores blank strings and generic placeholder tags ("unknown", "latest", "dev").
 */
export function resolveSentryRelease(
  runtime = typeof window !== "undefined"
    ? window.__FUTURE_AGI_CONFIG__
    : undefined,
  env = import.meta.env,
) {
  const candidates = [
    runtime?.VITE_SENTRY_RELEASE,
    runtime?.VITE_APP_VERSION,
    env?.VITE_SENTRY_RELEASE,
    env?.VITE_APP_VERSION,
  ];
  for (const candidate of candidates) {
    const resolved = normalizeRelease(candidate);
    if (resolved) return resolved;
  }
  return undefined;
}

/**
 * Strip user IP/email/username fields and client IP request headers from a
 * Sentry event or transaction while preserving non-PII diagnostics (such as
 * opaque user.id).
 */
export function scrubSentryUserPii(event) {
  if (!event || typeof event !== "object") return event;

  let next = event;

  if (event.user && typeof event.user === "object") {
    const scrubbedUser = {};
    let removedUserField = false;
    for (const [key, value] of Object.entries(event.user)) {
      if (USER_PII_FIELDS.has(key.toLowerCase())) {
        removedUserField = true;
      } else {
        scrubbedUser[key] = value;
      }
    }
    if (removedUserField) {
      next = { ...next };
      if (Object.keys(scrubbedUser).length > 0) {
        next.user = scrubbedUser;
      } else {
        delete next.user;
      }
    }
  }

  if (event.request?.headers && typeof event.request.headers === "object") {
    const scrubbedHeaders = {};
    let removedHeader = false;
    for (const [key, value] of Object.entries(event.request.headers)) {
      if (IP_HEADER_NAMES.has(key.toLowerCase())) {
        removedHeader = true;
      } else {
        scrubbedHeaders[key] = value;
      }
    }
    if (removedHeader) {
      next = next === event ? { ...next } : next;
      next.request = { ...event.request, headers: scrubbedHeaders };
    }
  }

  return next;
}
