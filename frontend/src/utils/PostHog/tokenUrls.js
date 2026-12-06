import { tokenPagePattern, tokenParamNames } from "../analytics-url";

const isUrl = (text) => /^(?:\/|(?:https?|wss?):\/\/)/i.test(text);
const decode = (text) => {
  try {
    return decodeURIComponent(text);
  } catch {
    return text;
  }
};

// Work on individual fields, not URLSearchParams.toString(): keep duplicate
// parameters, escapes and ordering in the rest of the URL exactly as received.
function redactParams(params, names) {
  return params.replace(/(^|&)([^=&]+)=([^&]*)/g, (pair, sep, key, value) => {
    if (!value) return pair;
    if (names.has(decode(key).toLowerCase())) return `${sep}${key}=[redacted]`;
    // Login links can carry the token page itself in an encoded returnTo.
    const inner = decode(value);
    const url = isUrl(inner) ? inner : decode(inner);
    if (!isUrl(url)) return pair;
    const clean = redactTokenUrl(url);
    if (clean === url) return pair;
    const encoded = inner === value ? clean : encodeURIComponent(clean);
    return `${sep}${key}=${url === inner ? encoded : encodeURIComponent(encoded)}`;
  });
}

export function redactTokenUrl(value) {
  if (typeof value !== "string" || !isUrl(value)) return value;
  const [, origin = "", path, search = "", hash = ""] = value.match(
    /^((?:(?:https?|wss?):)?\/\/[^/?#]*)?([^?#]*)(\?[^#]*)?(#[\s\S]*)?$/i,
  );
  const names = tokenParamNames(path);
  // Match decoded route segments without turning an encoded slash into a separator.
  // Only use this path for classification; preserve the original escapes on output.
  const segments = path.split("/");
  const routePath = segments.map((segment) => decode(segment).replace(/\//g, "%2F")).join("/");
  if (/^\/auth\/jwt\/(?:login|register)\/?$/i.test(routePath)) {
    names.add("token");
    names.add("code");
  }
  if (/^\/ws\/simulation-updates\/?$/i.test(routePath)) names.add("token");
  // The consent page passes its authorization request id to this endpoint.
  if (/\/mcp\/oauth\/approve-info\/?$/i.test(routePath)) names.add("request_id");

  const pattern = tokenPagePattern(path);
  if (pattern) {
    const index = pattern.split("/").indexOf(":token");
    if (segments[index]) segments[index] = ":token";
  }
  const pathname = segments.join("/").replace(
    /(\/(?:accounts\/(?:password-reset-confirm|accept-invitation)\/[^/]+|tracer\/shared)\/)[^/]+/i,
    "$1:token",
  );
  const query = search && `?${redactParams(search.slice(1), names)}`;
  const fragment = hash.replace(
    /^#(!?)(\/.*)$|^(#[^?=]*\?|#)(.*)$/s,
    (_, bang, route, prefix, params) =>
      route ? `#${bang}${redactTokenUrl(route)}` : prefix + redactParams(params, names),
  );
  return origin + pathname + query + fragment;
}

// A link inside free text: a URL with a scheme, or a path that starts a word,
// optionally after a bare host name. Stop at quotes and backslashes so escaped
// text stays intact. No lookbehind, for older browsers.
const embeddedUrlPattern =
  /((?:https?|wss?):\/\/[^\s"'<>\\]+)|(^|[^\w/.:-])((?:[a-z\d-]+\.)+[a-z]{2,}(?::\d+)?)?(\/[^\s"'<>\\]+)/gi;
const urlKeyPattern = /(?:^|[_$])(?:url|pathname|referrer|href|src|action|path|link)$/i;
// Autocapture copies element text and attributes, which can show a link.
const elementTextKeyPattern = /^(?:\$el_text|\$selected_content|attr__.+)$/;

export function redactEmbeddedUrls(text) {
  if (typeof text !== "string") return text;
  return text.replace(embeddedUrlPattern, (match, url, before, host = "", path) =>
    url ? redactTokenUrl(url) : `${before}${host}${redactTokenUrl(path)}`,
  );
}

// PostHog includes URL fields in nested $set/$set_once, web vitals and link
// attributes as well as in the event's top-level properties. Copy on change.
export function redactEventUrls(data, checkStringValues = false) {
  if (!data || typeof data !== "object" || data instanceof Date) return data;
  let result = data;
  for (const [key, value] of Object.entries(data)) {
    let clean = value;
    if (key === "$elements_chain" && typeof value === "string") {
      clean = value.replace(
        /((?:href|src|action)=")((?:\\.|[^"\\])*)"/g,
        (_, prefix, url) => `${prefix}${redactTokenUrl(url)}"`,
      );
      // The SDK escapes quotes but not backslashes, so the chain cannot be split
      // into pairs reliably. Scan all of it; matches never cross a quote.
      clean = redactEmbeddedUrls(clean);
    } else if (key === "$heatmap_data" && value && typeof value === "object") {
      // Heatmap URLs are keys; combine point lists if redaction unifies two.
      const points = new Map();
      let changed = false;
      for (const [url, list] of Object.entries(value)) {
        const redacted = redactTokenUrl(url);
        changed ||= redacted !== url;
        points.set(redacted, points.has(redacted) ? [].concat(points.get(redacted), list) : list);
      }
      if (changed) clean = Object.fromEntries(points);
    } else if (typeof value === "string") {
      const elementText = !urlKeyPattern.test(key) && elementTextKeyPattern.test(key);
      if (checkStringValues || elementText || urlKeyPattern.test(key)) {
        // A cached campaign value may itself be a percent-encoded link.
        const decodable = (checkStringValues || elementText) && value.includes("%") && !isUrl(value);
        const url = decodable ? decode(value) : value;
        const redacted = redactTokenUrl(url);
        if (redacted !== url) clean = url === value ? redacted : encodeURIComponent(redacted);
      }
      // Element text can also show a link among other words.
      if (elementText) clean = redactEmbeddedUrls(clean);
    } else if (key !== "$snapshot_data") {
      // Campaign values and their session-entry and initial copies can be URLs
      // even when their keys have no URL suffix. Leave ordinary text unchanged.
      clean = redactEventUrls(value, key === "properties" || key === "$set_once");
    }
    if (clean !== value) {
      if (result === data) result = Array.isArray(data) ? [...data] : { ...data };
      result[key] = clean;
    }
  }
  return result;
}

export const exitReloadKey = "posthog.tokenRouteExitReload";

export function tokenLanding() {
  const href = window.location.href;
  const referrer = document.referrer || "$direct";
  const u = redactTokenUrl(href);
  const r = redactTokenUrl(referrer);
  if (u !== href || window.__FAGI_TOKEN_LANDING__ === true) return { u, r };
  if (r === referrer) return null;
  try {
    if (window.sessionStorage.getItem(exitReloadKey) === "1") {
      // Ignore an inherited referrer on recovery. The SDK also reads it directly
      // on every session rotation, bypassing before_send and first-touch config.
      Object.defineProperty(document, "referrer", { configurable: true, value: r });
      return null;
    }
  } catch {
    // If the clean view cannot be installed, keep the SDK in memory mode.
  }
  return { u, r };
}

export function registerTokenLanding(ph, landing) {
  if (!landing || !ph.is_capturing()) return;
  // Mirror getPersonInfo's 1000-character cap, but truncate *after* masking.
  // Respect both formats of already-recorded first-touch attribution.
  if (
    !ph.get_property("$initial_campaign_params") &&
    !ph.get_property("$initial_referrer_info")
  ) {
    ph.register_once({
      $initial_person_info: {
        u: landing.u.slice(0, 1000),
        r: landing.r.slice(0, 1000),
      },
    });
  }
  if (
    document.referrer &&
    landing.r !== document.referrer &&
    ph.getSessionProperty("$referrer") === undefined
  ) {
    ph.register_for_session({ $referrer: landing.r });
  }
}
