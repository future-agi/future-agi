// Keep post-login navigation inside the app.
// Returns the same-origin path + query + hash for `raw`, or null when the
// value is not a plain in-app destination.
// eslint-disable-next-line no-control-regex
const CONTROL_CHARS = /[\u0000-\u001F\u007F]/;

export function safeInAppPath(raw) {
  if (typeof raw !== "string" || raw === "") return null;
  try {
    const url = new URL(raw, window.location.origin);
    if (url.origin !== window.location.origin) return null;
    if (url.protocol !== "http:" && url.protocol !== "https:") return null;
    // The stored path is decoded again by later readers, so the decoded
    // pathname must also stay a single-slash, same-origin path.
    const decoded = decodeURIComponent(url.pathname);
    if (
      decoded.startsWith("//") ||
      decoded.includes("\\") ||
      CONTROL_CHARS.test(decoded)
    ) {
      return null;
    }
    return url.pathname + url.search + url.hash;
  } catch {
    return null;
  }
}
