import { HOST_API, RUNTIME_CONFIG_MISSING } from "src/config-global";

/**
 * This deployment's API origin (scheme://host[:port]) as the app's own client
 * is configured to call it, or "" when it is not known: /config.js did not
 * load (the address is then only a stand-in for the page's origin) or the
 * configured value is not an http(s) URL.
 */
export function apiBaseOrigin() {
  if (RUNTIME_CONFIG_MISSING) return "";
  try {
    const url = new URL(HOST_API);
    return url.protocol === "http:" || url.protocol === "https:"
      ? url.origin
      : "";
  } catch {
    return "";
  }
}
