// Session Replay blocking for elements that show a credential link (an
// invitation link, a shared-link URL) on an ordinary page, and for links and
// media in content the app did not write. Replay records a blocked element as
// an empty box of the same size: only its size and class name are kept; its
// other attributes (href, src, srcset, title, style), text and children are
// not recorded, and later changes inside it are ignored. Spread
// REPLAY_BLOCK_PROPS onto the element that holds the link; MUI components
// pass it to their root element. sentry-replay.ts passes
// REPLAY_BLOCK_SELECTOR to the integration.
import { isCredentialUrl, reduceTelemetryUrl } from "./saml-telemetry-urls";

export const REPLAY_BLOCK_ATTRIBUTE = "data-sentry-block";
export const REPLAY_BLOCK_SELECTOR = `[${REPLAY_BLOCK_ATTRIBUTE}]`;
export const REPLAY_BLOCK_PROPS = Object.freeze({
  [REPLAY_BLOCK_ATTRIBUTE]: "",
});

// Containers whose links are written by a library from a document the app
// did not write, so no renderer of the app can mark them (the PDF preview:
// PDF.js writes the link layer). Every link inside such a container that
// leaves the page, that is every href except an in-page "#..." one, is
// blocked by this selector, which the recorder checks as it adds the
// element, before it writes the href. Spread REPLAY_BLOCK_LINKS_PROPS onto
// the container.
export const REPLAY_BLOCK_LINKS_ATTRIBUTE = "data-replay-block-links";
export const REPLAY_BLOCK_LINKS_SELECTOR = `[${REPLAY_BLOCK_LINKS_ATTRIBUTE}] a[href]:not([href^="#"])`;
export const REPLAY_BLOCK_LINKS_PROPS = Object.freeze({
  [REPLAY_BLOCK_LINKS_ATTRIBUTE]: "",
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
 * True when Replay must not record a link or media element with this href or
 * src from content the app did not write (Markdown, model replies, operator
 * links, prompt media). Judged on the resolved URL (resolveContentUrl): it
 * points to another origin than the page (any external link, and mailto:),
 * it carries a user name or password, it does not resolve, it is a
 * credential URL (isCredentialUrl: a shared-link, invitation or reset link, a
 * sign-in token, a storage signature) as written or as resolved, or the
 * telemetry URL rule would change it (reduceTelemetryUrl on the resolved
 * URL: the query drop of PAGE_FREE_TEXT_QUERY_KEYS such as ?search=, and the
 * embedded-URL reducer for a URL in a parameter value such as
 * ?file=<encoded signed URL>). The recorder writes the href as written, so
 * such a link is blocked rather than rewritten (the link must keep working).
 * Only same-origin app links the telemetry rule keeps as they are, without a
 * credential, are recorded. Renderers call this while rendering: a value
 * the rules cannot read (one that makes them throw) is blocked, and the
 * render goes on.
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
    if (isCredentialUrl(value.trim()) || isCredentialUrl(url.href)) return true;
    return reduceTelemetryUrl(url.href) !== url.href;
  } catch {
    return true;
  }
}

/**
 * REPLAY_BLOCK_PROPS when needsReplayBlock(url), otherwise undefined. For
 * renderers of content the app did not write: spread it onto each link and
 * media element they emit.
 */
export const replayBlockPropsForUrl = (url) =>
  needsReplayBlock(url) ? REPLAY_BLOCK_PROPS : undefined;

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
