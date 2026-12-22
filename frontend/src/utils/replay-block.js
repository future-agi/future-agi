// Elements the app writes that show a one-time or personal link (an
// invitation link, a share link, an invoice link, a document address or the
// pages of a document) are recorded by session replay as a blocked box:
// Sentry Replay and PostHog session recording keep only the element's size
// and class, not its text, other attributes or children. Mark only the
// element that holds the link, never a whole screen.
import { REPLAY_BLOCK_CLASS } from "./sessionReplayPolicy";
import { scrubProtocolUrl } from "./saml-telemetry-urls";

// Sentry Replay blocks elements with this attribute: it is in the SDK's
// default block list and in the block option in sentry-replay.ts.
export const REPLAY_BLOCK_ATTRIBUTE = "data-sentry-block";
export const REPLAY_BLOCK_SELECTOR = `[${REPLAY_BLOCK_ATTRIBUTE}]`;

/**
 * Props that mark an element as blocked for both recorders: the Sentry
 * attribute and PostHog's block class (REPLAY_BLOCK_CLASS). Spread them onto
 * the element that holds the link; MUI components pass both to their root
 * element. Pass the element's own className so it is kept.
 */
export const replayBlockProps = (className) => ({
  [REPLAY_BLOCK_ATTRIBUTE]: "",
  className: className
    ? `${className} ${REPLAY_BLOCK_CLASS}`
    : REPLAY_BLOCK_CLASS,
});

// The base the browser resolves an href or src against: the document base
// (which a <base href> changes), else the page address.
function documentBase() {
  if (typeof document !== "undefined" && document.baseURI) {
    return document.baseURI;
  }
  if (typeof window !== "undefined" && window.location) {
    return window.location.href;
  }
  return undefined;
}

/**
 * The URL a link or media element with this href or src opens, resolved as
 * the browser resolves it: a relative or protocol-relative value, dot
 * segments and a <base href> all count. Null for a non-string, an empty
 * value, or a value that does not resolve.
 */
export function resolveContentUrl(value) {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  if (!trimmed) return null;
  try {
    return new URL(trimmed, documentBase());
  } catch {
    return null;
  }
}

/**
 * True when Session Replay must not record a link or media element with this
 * href or src from content the app did not write (Markdown, model replies,
 * operator links, prompt media, document attachments). Judged on the resolved
 * URL: it points to another origin than the page (any external link or
 * mailto:), carries a user name or password, does not resolve, or would be
 * scrubbed by the telemetry URL rule (one-time/auth/signed-storage links).
 * Only same-origin app links that the telemetry rule keeps unchanged are
 * recorded. Renderers call this while rendering: any error fails closed.
 */
export function needsReplayBlock(value) {
  if (typeof value !== "string" || !value.trim()) return false;
  try {
    const url = resolveContentUrl(value);
    if (!url) return true;
    if (url.username || url.password) return true;
    const pageOrigin =
      typeof window !== "undefined" && window.location
        ? window.location.origin
        : undefined;
    if (!pageOrigin || url.origin !== pageOrigin) return true;
    const trimmed = value.trim();
    if (scrubProtocolUrl(trimmed) !== trimmed) return true;
    return scrubProtocolUrl(url.href) !== url.href;
  } catch {
    return true;
  }
}

/**
 * Replay block props for both Sentry and PostHog when needsReplayBlock(url),
 * otherwise undefined. Pass className to preserve the element's own class.
 */
export const replayBlockPropsForUrl = (url, className) =>
  needsReplayBlock(url) ? replayBlockProps(className) : undefined;

/**
 * `value` without a user name or password (https://user:pass@host/ becomes
 * https://host/), for the href or src a renderer writes into the DOM. Other
 * values are returned as they are.
 */
export function withoutUrlUserinfo(value) {
  const url = resolveContentUrl(value);
  if (!url || (!url.username && !url.password)) return value;
  url.username = "";
  url.password = "";
  return url.href;
}
