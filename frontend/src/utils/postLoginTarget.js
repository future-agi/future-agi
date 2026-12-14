// One rule for every post-login destination (stored redirectUrl, ?returnTo=,
// SAML next). Self-hosted builds have no Falcon AI, so its pages only show an
// upgrade screen there and are never used as a post-login destination.
import { safeInAppPath } from "src/utils/safeInAppPath";

// Pages gated on the Falcon AI capability, as path segments. Each entry also
// covers every path below it. Kept literal so this module does not depend on
// the route table.
const FALCON_ROUTES = [
  ["dashboard", "falcon-ai"],
  ["dashboard", "settings", "connectors"],
  ["dashboard", "settings", "falcon-ai-connectors"],
];

// Lower-cased, decoded path segments of `path`, or null when the pathname is
// malformed or would decode differently a second time.
function decodedSegments(path) {
  if (typeof path !== "string" || path === "") return null;
  try {
    const { pathname } = new URL(path, window.location.origin);
    const decoded = decodeURIComponent(pathname);
    if (decodeURIComponent(decoded) !== decoded) return null;
    return decoded.toLowerCase().split("/").filter(Boolean);
  } catch {
    return null;
  }
}

function matchesFalconRoute(segments) {
  return FALCON_ROUTES.some(
    (route) =>
      segments.length >= route.length &&
      route.every((segment, index) => segments[index] === segment),
  );
}

// True when `path` opens a Falcon AI page. Matching is on whole segments of
// the decoded, lower-cased pathname, so /dashboard/falcon-ai-x does not match.
export function isFalconRoute(path) {
  const segments = decodedSegments(path);
  return segments !== null && matchesFalconRoute(segments);
}

// The in-app path to open after login for `raw`, or null for the default.
// Off self-hosted this is exactly safeInAppPath(raw). On self-hosted a Falcon
// page, or a pathname that does not decode cleanly once, also gives null.
export function resolvePostLoginTarget(raw, { isOSS = false } = {}) {
  const target = safeInAppPath(raw);
  if (!isOSS || target === null) return target;
  const segments = decodedSegments(target);
  if (segments === null || matchesFalconRoute(segments)) return null;
  return target;
}

// Reads the stored redirectUrl, always removes it (also when it is rejected),
// and returns resolvePostLoginTarget for it. Only for exits that end the
// stored value's use; render-time readers stay pure and the social, SSO and
// two-factor hand-offs keep the value for the next page.
export function consumeStoredReturnTo({ isOSS = false } = {}) {
  const stored = localStorage.getItem("redirectUrl");
  localStorage.removeItem("redirectUrl");
  return resolvePostLoginTarget(stored, { isOSS });
}
