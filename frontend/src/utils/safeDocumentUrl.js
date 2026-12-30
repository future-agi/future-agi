const DOCUMENT_PROTOCOLS = new Set(["https:", "http:", "blob:"]);
// eslint-disable-next-line no-control-regex
const CONTROL_CHARS = /[\u0000-\u001f\u007f]/;

/**
 * The address a document preview may load, download or open: an absolute
 * http(s) address, a blob: address, or a path on the app's own origin.
 * Returns it as written, or "" for any other value. An address with a space
 * or a control character anywhere in it is not supported.
 */
export function safeDocumentUrl(value) {
  if (typeof value !== "string") return "";
  // Checked on the raw value, because new URL() drops or escapes these.
  if (/\s/.test(value) || CONTROL_CHARS.test(value)) return "";
  try {
    const { protocol, origin } = new URL(value, window.location.origin);
    if (!DOCUMENT_PROTOCOLS.has(protocol)) return "";
    if (value.startsWith("blob:") || /^https?:\/\//i.test(value)) return value;
    // One leading slash only: "//host/file" names another host, and so does
    // "/\host/file" once the browser has resolved it.
    const isOwnPath =
      /^\/(?![\\/])/.test(value) && origin === window.location.origin;
    return isOwnPath ? value : "";
  } catch {
    return "";
  }
}
