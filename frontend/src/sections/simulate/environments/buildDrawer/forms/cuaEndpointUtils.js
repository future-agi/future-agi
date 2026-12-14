const IPV4_RE = /^\d{1,3}(?:\.\d{1,3}){3}$/;
const INTERNAL_SUFFIXES = [
  ".internal",
  ".local",
  ".localhost",
  ".home.arpa",
  ".intranet",
  ".corp",
  ".lan",
];

export const CUA_ENDPOINT_SECRET_REF = "CUA_ENDPOINT_TOKEN";

/**
 * Validates a remote CUA endpoint URL against the backend's `cua_endpoint` rules:
 * must be an `https://` URL with a public multi-label hostname (no IP literals,
 * localhost, internal suffixes, or embedded credentials).
 */
export function validateCuaEndpointUrl(raw) {
  const trimmed = String(raw || "").trim();
  if (!trimmed) return "";
  let parsed;
  try {
    parsed = new URL(trimmed);
  } catch {
    return "Enter a valid https:// endpoint URL";
  }
  if (parsed.protocol !== "https:") {
    return "Endpoint URL must start with https://";
  }
  if (parsed.username || parsed.password) {
    return "Endpoint URL must not include username or password credentials";
  }
  const host = parsed.hostname.trim().toLowerCase().replace(/\.$/, "");
  if (
    !host ||
    !host.includes(".") ||
    host === "localhost" ||
    IPV4_RE.test(host) ||
    host.includes(":") ||
    INTERNAL_SUFFIXES.some((suffix) => host.endsWith(suffix))
  ) {
    return "Enter a public https:// host name (IP addresses, localhost, and internal hosts are blocked)";
  }
  return "";
}
