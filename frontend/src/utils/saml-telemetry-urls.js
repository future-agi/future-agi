// Normalizes sign-in callback URLs, and links that carry a credential in their
// path (see CREDENTIAL_ROUTES), in Sentry events, breadcrumbs, spans and Replay
// recording events. Event URL fields are listed below; nested breadcrumb, span,
// context and extra values (console arguments, span attributes) are walked
// within fixed depth/size limits. Strings without such a URL are returned
// unchanged. A user name and password are removed from every URL, and URL
// fields on another origin than the app's keep only that origin
// (reduceTelemetryUrl); so does every URL inside text that leaves the
// browser (messages, exception values, tags, extra, contexts, span
// attributes, breadcrumbs: reduceUrlsInText). In production the replay
// library passes only custom (type 5) events through
// scrubSamlRecordingEvent; Replay is kept off credential URLs
// (isCredentialUrl below, used by replay-route-guard.js), and elements that
// show a credential or external link are blocked (replay-block.js).
import {
  ONE_TIME_PARAMS,
  ONE_TIME_PARAM_PREFIXES,
  PAGE_PARAMS,
  isOneTimeParam,
  pathSegments,
} from "./analytics-url";

const FILTERED = "[Filtered protocol URL]";

// The SSO callback (/saml2_auth/...) keeps this module's exact,
// case-sensitive path match (isCallbackPath); the other route-scoped entries
// use their own matchers.
const SSO_CALLBACK = PAGE_PARAMS.find(({ id }) => id === "sso-callback");
const ROUTE_PARAMETERS = Object.freeze(
  PAGE_PARAMS.filter((entry) => entry !== SSO_CALLBACK),
);

/**
 * Query and fragment parameters that carry a sign-in token or a value tied
 * to one sign-in, shared with the analytics address cleaning
 * (analytics-url.js) so there is one list:
 * - `anyPage`, and any name starting with one of `anyPagePrefixes`
 *   (onboarding_*): secret on every page (SSO and OAuth landings, SAML,
 *   marketplace sign-up).
 * - `ssoCallback`: secret on sign-in callback paths (isCallbackPath).
 * - `routes`: secret on the page each entry matches: the support sign-in
 *   page /sos (access, refresh), the MCP authorization page and the MCP
 *   OAuth API routes it calls, under any path prefix (request_id, code,
 *   state), the Slack and MCP connector callbacks (code, state, c), and the
 *   GitHub App install return to the integrations settings page (code,
 *   state).
 * A page URL with one of them is a credential URL (Replay does not record
 * it), and their values are removed from every event before it is sent.
 */
export const SIGN_IN_TOKEN_PARAMETERS = Object.freeze({
  anyPage: Object.freeze([...ONE_TIME_PARAMS]),
  anyPagePrefixes: ONE_TIME_PARAM_PREFIXES,
  ssoCallback: Object.freeze([...SSO_CALLBACK.params]),
  routes: ROUTE_PARAMETERS,
});

/**
 * Name prefixes of the query parameters that sign a storage URL (S3 and GCS
 * presigned links: X-Amz-Signature, X-Amz-Credential, the session token,
 * X-Goog-Signature, X-Goog-Credential, and their algorithm, date and expiry
 * siblings): whoever has the full URL can read the object until it expires.
 * Removed from every URL in events, like the `anyPage` names above, and a
 * page URL with one counts as a credential URL. No app parameter uses these
 * prefixes. Compared in lower case. Signed links of other providers (Azure
 * SAS, CloudFront, a CDN token in the path) are not recognized by name: they
 * are on another origin, so telemetry URL fields keep only their origin
 * (reduceTelemetryUrl) and rendered links to them are blocked in Replay
 * (needsReplayBlock in replay-block.js).
 */
export const STORAGE_SIGNATURE_PREFIXES = Object.freeze(["x-amz-", "x-goog-"]);

const isStorageSignatureKey = (name) => {
  const lower = String(name).toLowerCase();
  return STORAGE_SIGNATURE_PREFIXES.some((prefix) => lower.startsWith(prefix));
};

// Secret on every page.
const isCapabilityKey = (name) =>
  isOneTimeParam(name) || isStorageSignatureKey(name);
const CALLBACK_KEYS = new Set(SIGN_IN_TOKEN_PARAMETERS.ssoCallback);
// Every name that is secret on some page.
const PAGE_KEY_NAMES = new Set([
  ...CALLBACK_KEYS,
  ...ROUTE_PARAMETERS.flatMap(({ params }) => params),
]);
// Parameter names are letters and "_" only, so they need no escaping here;
// the storage prefixes add "-", which is literal outside a character class.
const keyPattern = (keys) => [...keys].join("|");
const CAPABILITY_NAMES = [
  keyPattern(ONE_TIME_PARAMS),
  ...ONE_TIME_PARAM_PREFIXES.map((prefix) => `${prefix}[a-z0-9_]*`),
  ...STORAGE_SIGNATURE_PREFIXES.map((prefix) => `${prefix}[a-z0-9_-]*`),
];
const CAPABILITY_NAME = `(?:${CAPABILITY_NAMES.join("|")})`;
const URL_FIELDS = [
  "url",
  "href",
  "from",
  "to",
  "previous",
  "referrer",
  "referer",
  "http.url",
  "url.full",
  "http.target",
  "http.route",
  "http.referrer",
  "url.original",
  "document.referrer",
  "performance.entry.name",
  // Long Animation Frame script metadata can retain the original page URL.
  "browser.script.invoker",
  "code.filepath",
];
const MARKER = new RegExp(`[?#&]${CAPABILITY_NAME}=`, "i");
const CALLBACK_MARKER = new RegExp(
  `[?&](?:${keyPattern(CALLBACK_KEYS)})=`,
  "i",
);
// Capability parameter names are recognized on any path. Error text can carry
// them percent-encoded (`?%73aml_code=`), so also scan one decoding level, the
// same level URLSearchParams applies to structured URL fields. Ordinary
// c/code/state/token handling stays limited to callback paths below.
const decodeOnce = (value) =>
  value.replace(/%[0-9a-f]{2}/gi, (escape) =>
    String.fromCharCode(parseInt(escape.slice(1), 16)),
  );
const hasCapabilityMarker = (value) =>
  MARKER.test(value) || (value.includes("%") && MARKER.test(decodeOnce(value)));
const BASE = "https://protocol-url.invalid/";
const isCallbackPath = (pathname) =>
  pathname === "/saml2_auth" || pathname.includes("/saml2_auth/");
// Parameter names (lower case) that are secret on this decoded path, beyond
// the capability names, which are secret everywhere. Route entries match
// lower-case path segments, as the router does ("/SOS/" opens /sos).
const pageSecretKeys = (pathname) => {
  const segments = pathSegments(pathname);
  return [
    ...(isCallbackPath(pathname) ? CALLBACK_KEYS : []),
    ...ROUTE_PARAMETERS.filter(({ matches }) => matches(segments)).flatMap(
      ({ params }) => params,
    ),
  ];
};
const hasCallbackMarker = (value) => {
  // Error diagnostics can contain a URL rather than be one. Classify its
  // decoded pathname, not the whole message/query, just as for URL fields.
  for (const [raw] of value.matchAll(/(?:https?:\/\/|\/)[^\s<>"']+/gi)) {
    let parsed;
    try {
      parsed = new URL(raw, BASE);
    } catch {
      const namespace = raw.indexOf("/saml2_auth/");
      if (namespace >= 0 && CALLBACK_MARKER.test(raw.slice(namespace))) {
        return true;
      }
      continue;
    }
    const fragment = new URLSearchParams(parsed.hash.slice(1));
    const keys = [...parsed.searchParams.keys(), ...fragment.keys()].map(
      (key) => key.toLowerCase(),
    );
    if (!keys.some((key) => PAGE_KEY_NAMES.has(key))) continue;
    let pathname;
    try {
      pathname = decodeURIComponent(parsed.pathname);
    } catch {
      // Same fail-closed classification as malformed structured URL paths.
      return true;
    }
    const secret = pageSecretKeys(pathname);
    if (keys.some((key) => secret.includes(key))) return true;
  }
  return false;
};

// Some links carry their credential in the path rather than the query: the
// password-reset, invitation and shared-link pages, and the API calls those
// pages make. The credential segments are replaced by a fixed placeholder
// and the rest of the URL is kept. Matching follows the router, which reads
// paths case-insensitively and percent-decoded, so letters may be encoded;
// separators may be encoded too (a path inside another URL's query value).
const UID = ":uid";
const TOKEN = ":token";
// "/", or "/" percent-encoded once or twice (case-insensitive pattern).
const SEPARATOR = "(?:/|%2f|%252f)";
// One credential segment: up to the next separator, query, fragment,
// parameter end, whitespace, quote or bracket. It cannot start or contain a
// separator, so each match is decided in one pass (no nested repeats).
const SEGMENT = "(?:[^/?#&\\s%\"'`<>(),;]|%(?!2f|252f))+";
// Where a page path starts: the start of the value, after a scheme and host
// ("//host"), or after a delimiter in text, a query value or a hash route.
const PATH_START = "(?:^|//[^/?#\\s\"'`<>]*|[\\s\"'`<>(=&?#,])";

// One route word, any letter case, letters and hyphens optionally
// percent-encoded once or twice ("verify", "%76erify", "%2576erify",
// "set%2Dpassword"); the router decodes them before matching.
const routeWord = (word) =>
  Array.from(word, (char) => {
    if (char === "-") return "(?:-|%(?:25)?2d)";
    if (!/[a-z]/i.test(char)) return char;
    const lower = char.toLowerCase().charCodeAt(0).toString(16);
    const upper = char.toUpperCase().charCodeAt(0).toString(16);
    return `(?:${char}|%(?:25)?(?:${lower}|${upper}))`;
  }).join("");

// `path` is the fixed part of the route and `params` the placeholders for
// the segments that follow it. App pages are matched only where a path
// starts, so the same words deeper in another path (a source file such as
// /src/pages/shared/view.js) are left alone. API routes are matched after
// any path prefix, since the API can be served under one; their words do
// not occur in other routes.
const credentialRoute = (start, path, params) => {
  const fixed = path
    .split("/")
    .map((word) => SEPARATOR + routeWord(word))
    .join("");
  const between = `(${SEPARATOR})${SEGMENT}`.repeat(params.length - 1);
  return {
    pattern: new RegExp(
      `(${start}${fixed}${SEPARATOR})${SEGMENT}${between}`,
      "gi",
    ),
    replace: (...groups) =>
      params.map((param, index) => groups[index + 1] + param).join(""),
  };
};
const pageRoute = (path, params) => credentialRoute(PATH_START, path, params);
const apiRoute = (path, params) => credentialRoute("", path, params);

const CREDENTIAL_ROUTES = [
  // App pages (src/routes/sections/auth.jsx and index.jsx).
  pageRoute("auth/jwt/verify", [UID, TOKEN]),
  pageRoute("auth/jwt/invitation/accept", [UID, TOKEN]),
  pageRoute("auth/jwt/invitation/set-password", [UID, TOKEN]),
  pageRoute("shared", [TOKEN]),
  // API routes those pages call, and the e-mailed activation link
  // (accounts/urls.py, tracer/urls.py, simulate/urls.py).
  apiRoute("accounts/password-reset-confirm", [UID, TOKEN]),
  apiRoute("accounts/accept-invitation", [UID, TOKEN]),
  apiRoute("accounts/activate", [UID, TOKEN]),
  apiRoute("tracer/shared", [TOKEN]),
  apiRoute("api/harness/ingress", [TOKEN]),
];

/**
 * Returns `value` with the credential segments of every route in
 * CREDENTIAL_ROUTES replaced by ":uid" / ":token". Works on URL fields and on
 * text that contains a URL; everything else is returned unchanged.
 */
export function scrubCredentialPaths(value) {
  if (typeof value !== "string") return value;
  return CREDENTIAL_ROUTES.reduce(
    (result, { pattern, replace }) => result.replace(pattern, replace),
    value,
  );
}

// Parameters through which the app (and sign-in pages generally) carry the
// page to return to, compared in lower case (returnTo is "returnto"). A
// login link built on a shared-link page holds that page, token included, in
// returnTo; the one AuthGuard builds for the MCP authorization page holds
// its request_id (returnTo=%2Fmcp%2Fauthorize%3Frequest_id%3D...).
const RETURN_PARAMETERS = new Set([
  "returnto",
  "next",
  "redirect",
  "redirect_uri",
  "continue",
]);
// Decoding levels tried per parameter value, nested return parameters
// followed, and values classified in total. Real URLs need one or two of
// each; past a limit the URL counts as a credential URL (Replay stays off).
const DECODE_LEVELS = 4;
const NESTING_LEVELS = 4;
const VALUE_BUDGET = 64;
// One query or fragment parameter, including those of a hash route
// ("#/route?next=..."). The value runs to the next "&" or "#".
const PARAMETER = /[?#&]([^=&#?]*)=([^&#]*)/g;

// The path of a URL or path value: without scheme and host, query and
// fragment.
const pathOf = (value) =>
  value.replace(/^[a-z][a-z0-9+.-]*:\/\/[^/?#]*/i, "").split(/[?#]/, 1)[0];

function classify(value, state, nesting) {
  state.values += 1;
  if (state.values > VALUE_BUDGET || nesting > NESTING_LEVELS) return true;
  // Route patterns on the value as written and after each decoding step, up
  // to DECODE_LEVELS, so a route character escaped more often than the
  // patterns accept ("set%25252Dpassword") still counts.
  let path = value;
  for (let level = 0; level <= DECODE_LEVELS; level += 1) {
    if (scrubCredentialPaths(path) !== path) return true;
    const next = decodeOnce(path);
    if (next === path) break;
    path = next;
  }
  // Names secret on this page (route-scoped SIGN_IN_TOKEN_PARAMETERS).
  const pageKeys = new Set([
    ...pageSecretKeys(pathOf(value)),
    ...pageSecretKeys(decodeOnce(pathOf(value))),
  ]);
  for (const [, rawKey, rawValue] of value.matchAll(PARAMETER)) {
    const key = decodeOnce(rawKey).toLowerCase();
    // A sign-in token in the query or fragment.
    if (isCapabilityKey(key) || pageKeys.has(key)) return true;
    if (!RETURN_PARAMETERS.has(key)) continue;
    // Classify the value as written and after each decoding step, so a page
    // path encoded once, twice or as a full URL ("https%3A%2F%2F...") counts.
    let current = rawValue;
    for (let level = 0; ; level += 1) {
      if (classify(current, state, nesting + 1)) return true;
      const next = decodeOnce(current);
      if (next === current) break;
      // Still encoded after DECODE_LEVELS steps: not classified, so not
      // treated as an ordinary page.
      if (level === DECODE_LEVELS) return true;
      current = next;
    }
  }
  return false;
}

/**
 * True for a page URL (path, query and fragment) that carries a credential:
 * a reset, invitation or shared-link page (see CREDENTIAL_ROUTES), such a
 * page or a page-scoped sign-in parameter in a return parameter
 * (RETURN_PARAMETERS: returnTo, next, redirect, redirect_uri, continue; raw
 * or percent-encoded), or a sign-in token parameter
 * (SIGN_IN_TOKEN_PARAMETERS) or storage signature parameter
 * (STORAGE_SIGNATURE_PREFIXES) in the query or fragment. Replay's Meta event
 * records the full page URL on every full snapshot, and that event never
 * passes through beforeAddRecordingEvent, so Replay must not be recording on
 * these URLs. scrubProtocolUrl uses the same classification for URLs whose
 * return parameter holds such a page.
 */
export const isCredentialUrl = (value) =>
  typeof value === "string" && classify(value, { values: 0 }, 0);

// URLs inside text (error messages, console arguments), and a bare query or
// fragment in text ("?returnTo=..."), which isCredentialUrl classifies by its
// parameters alone. Each match ends at whitespace, a quote or a bracket and
// the next one starts after it, so every character is read by at most one
// match.
const URL_OR_QUERY_IN_TEXT = /(?:https?:\/\/|\/|[?#])[^\s<>"']+/gi;

// Text with a URL that isCredentialUrl accepts after the field scrub below:
// a return parameter holding a page with a credential (the login link
// AuthGuard builds for /mcp/authorize?request_id=...), or a URL past the
// classification limits.
const hasNestedCredential = (value) => {
  for (const [raw] of value.matchAll(URL_OR_QUERY_IN_TEXT)) {
    if (isCredentialUrl(raw)) return true;
  }
  return false;
};

// A URL that still classifies as a credential URL once its own secret
// parameters are removed carries the credential inside a return parameter,
// at any encoding depth the classifier follows. Such a URL keeps only its
// scheme, host and path (the query and fragment are dropped); if even the
// path classifies (a credential path encoded more often than the path
// patterns rewrite), the whole field is replaced.
function pathOnly(prefix, url) {
  const path = url.replace(/[?#][\s\S]*$/, "");
  return isCredentialUrl(path) ? FILTERED : prefix + path;
}

// The user name and password of a URL ("https://user:pass@host/"), in a URL
// field or in text. A user name can hold "@" (the last one ends it); none of
// the parts can hold whitespace, a quote, a bracket or "/", "\", "?" or "#",
// so each match starts at a fixed scheme and reads every character once.
const USERINFO =
  /\b((?:https?|wss?|ftp):\/\/)[^\s/\\?#"'`<>@]*(?:@[^\s/\\?#"'`<>@]*)*@/gi;
// The same in a protocol-relative URL ("//user:pass@host/"), where such a URL
// can start: at the start of the value, or after whitespace, a quote, a
// bracket, "=" or ",".
const RELATIVE_USERINFO =
  /(^|[\s"'`<>([=,])\/\/[^\s/\\?#"'`<>@]*(?:@[^\s/\\?#"'`<>@]*)*@/g;

/** `value` with the user name and password removed from every URL in it. */
export function withoutUserinfo(value) {
  if (typeof value !== "string" || !value.includes("@")) return value;
  return value.replace(USERINFO, "$1").replace(RELATIVE_USERINFO, "$1//");
}

export function scrubProtocolUrl(input) {
  if (typeof input !== "string") return input;
  const value = scrubCredentialPaths(withoutUserinfo(input));
  const marker = hasCapabilityMarker(value) || hasCallbackMarker(value);
  // Text or a value that does not parse as one URL: replaced as a whole
  // when it carries a marker or a URL with a nested credential.
  const asText = () =>
    marker || hasNestedCredential(value) ? FILTERED : value;
  const match = value.match(
    /^(?:(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+)?((?:https?:\/\/|\/|\?|#)[\s\S]*)$/i,
  );
  if (!match) return asText();
  if (value.length > 32768) return FILTERED;
  const prefix = match[1] ? `${match[1]} ` : "";
  const raw = match[2];
  let parsed;
  try {
    parsed = new URL(raw, BASE);
  } catch {
    return asText();
  }
  let pathname;
  try {
    pathname = decodeURIComponent(parsed.pathname);
  } catch {
    // A malformed path cannot be classified; replace the whole field when it
    // carries callback parameters.
    return Array.from(parsed.searchParams.keys()).some((key) =>
      CALLBACK_KEYS.has(key.toLowerCase()),
    )
      ? FILTERED
      : asText();
  }
  const pageKeys = pageSecretKeys(pathname);
  const secretKey = (key) =>
    isCapabilityKey(key) || pageKeys.includes(key.toLowerCase());
  let changed = false;
  for (const key of Array.from(parsed.searchParams.keys())) {
    if (secretKey(key)) {
      parsed.searchParams.delete(key);
      changed = true;
    }
  }
  const fragment = new URL(BASE + "?" + parsed.hash.slice(1)).searchParams;
  if (Array.from(fragment.keys()).some(secretKey)) {
    parsed.hash = "";
    changed = true;
  }
  if (!changed) {
    if (marker) return FILTERED;
    return isCredentialUrl(raw) ? pathOnly(prefix, raw) : value;
  }
  const result =
    /^https?:\/\//i.test(raw) || raw.startsWith("//")
      ? parsed.href
      : parsed.pathname + parsed.search + parsed.hash;
  // A removed key can still appear inside another parameter's value or a
  // fragment route; replace the whole field in that case.
  if (hasCapabilityMarker(result)) return FILTERED;
  return isCredentialUrl(result) ? pathOnly(prefix, result) : prefix + result;
}

// Compared in lower case: request headers arrive as "Referer".
const URL_FIELD_NAMES = new Set(URL_FIELDS.map((key) => key.toLowerCase()));

function urlsIn(data, scrub = scrubProtocolUrl) {
  if (!data || typeof data !== "object" || Array.isArray(data)) return data;
  const result = { ...data };
  for (const key of Object.keys(result)) {
    if (URL_FIELD_NAMES.has(key.toLowerCase())) {
      result[key] = scrub(result[key]);
    }
  }
  return result;
}

// Page URLs (the event request URL and Referer, the URL list of a Replay
// event). Replay's final flush on stop() builds its request URL after the
// app has moved to the new page, so it can name a credential URL, e.g. one
// with a return parameter encoded several times. scrubProtocolUrl itself
// reduces a URL that isCredentialUrl still accepts to its path (pathOnly);
// the check is repeated here so page URLs keep that guarantee on their own.
function scrubPageUrl(value) {
  const scrubbed = scrubProtocolUrl(value);
  if (typeof scrubbed !== "string" || !isCredentialUrl(scrubbed)) {
    return scrubbed;
  }
  return scrubProtocolUrl(scrubbed.replace(/[?#][\s\S]*$/, ""));
}

// Origin reduction, shared by every telemetry URL field (span descriptions of
// requests and loaded resources, http.url, url.full and their query
// attributes, breadcrumb URLs, the event request URL and Referer, Replay
// page URLs and resource timing). A URL keeps its path only on the app's own
// origins (TELEMETRY_OWN_ORIGINS): the page's, and the API host's. Origins
// are compared exactly (scheme, host and port all equal; no subdomain or
// suffix match), so a storage or CDN host is never one of them. A URL on any
// other origin keeps only that origin, which removes a storage or CDN
// signature wherever the provider puts it: S3, GCS, Azure SAS and CloudFront
// query parameters, or a token in the path. An API URL keeps its scrubbed
// path, and of its query only the names in API_QUERY_KEYS.

/**
 * The app's own origins, compared exactly: the page origin
 * (window.location.origin, plus `pages`), and the API host origin (`api`).
 * main.jsx sets `api` from HOST_API (setTelemetryOwnOrigins) before Sentry
 * starts; `pages` stays empty in the app.
 */
const TELEMETRY_OWN_ORIGINS = { api: null, pages: [] };

const originOf = (url) => {
  try {
    const { origin } = new URL(url);
    return origin && origin !== "null" ? origin : null;
  } catch {
    return null;
  }
};

/**
 * Sets TELEMETRY_OWN_ORIGINS: `api` is the API host URL (HOST_API); `pages`
 * lists further origins the app itself is served from. Values that do not
 * parse as URLs are ignored.
 */
export function setTelemetryOwnOrigins({ api, pages = [] } = {}) {
  TELEMETRY_OWN_ORIGINS.api = typeof api === "string" ? originOf(api) : null;
  TELEMETRY_OWN_ORIGINS.pages = (Array.isArray(pages) ? pages : [])
    .map(originOf)
    .filter(Boolean);
}

const pageOrigin = () =>
  typeof window !== "undefined" && window.location
    ? window.location.origin
    : undefined;

const pageHref = () =>
  typeof window !== "undefined" && window.location
    ? window.location.href
    : BASE;

// The base the browser resolves a relative request or resource URL against:
// the document base (a <base href> changes it), else the page address.
const documentBase = () =>
  typeof document !== "undefined" && document.baseURI
    ? document.baseURI
    : pageHref();

// `raw` resolved as the browser resolves it; null when it does not parse.
const resolveUrl = (raw) => {
  try {
    return new URL(raw, documentBase());
  } catch {
    return null;
  }
};

const isPageOrigin = (origin) =>
  origin === pageOrigin() || TELEMETRY_OWN_ORIGINS.pages.includes(origin);

/**
 * True when telemetry can tell the API host from the page: HOST_API is an
 * absolute http(s) URL whose parsed origin is not a page origin (`page`,
 * window.location.origin by default, or one in TELEMETRY_OWN_ORIGINS.pages).
 * A relative HOST_API ("/api"), or an absolute one on the page origin
 * ("https://app.example.com/api" behind a reverse proxy), serves the API from
 * the page origin, where these rules would keep API query values the
 * allowlist is meant to drop, so main.jsx keeps Sentry (and with it Replay)
 * off.
 */
export function hasSeparateApiOrigin(hostApi, page = pageOrigin()) {
  if (typeof hostApi !== "string" || !/^https?:\/\//i.test(hostApi.trim())) {
    return false;
  }
  const origin = originOf(hostApi.trim());
  if (origin === null) return false;
  return (
    origin !== originOf(page ?? "") &&
    !TELEMETRY_OWN_ORIGINS.pages.includes(origin)
  );
}
// The API host, when it is not also a page origin (a same-origin API keeps
// the page rule).
const isApiOrigin = (origin) =>
  origin === TELEMETRY_OWN_ORIGINS.api && !isPageOrigin(origin);
const isAppOrigin = (origin) => isPageOrigin(origin) || isApiOrigin(origin);

/**
 * Query parameter names an API URL (the HOST_API origin) keeps in telemetry,
 * compared in lower case: paging, sorting, record ids and enum-like filters
 * the frontend sends to the API (e.g. ?page=&limit=, ?version=, ?mode=,
 * ?project_id=, ?observation_span_id=, ?custom_eval_config_id=). Every other
 * name, and the fragment, is dropped from API URLs. Free-text values
 * (search, q, query, filter text, email, name, prompt) and anything that can
 * carry a credential (token, key, code, state, request_id) are never listed.
 */
export const API_QUERY_KEYS = Object.freeze([
  "page",
  "page_number",
  "page_size",
  "limit",
  "offset",
  "sort",
  "sort_by",
  "order",
  "order_by",
  "ordering",
  "status",
  "type",
  "kind",
  "mode",
  "tab",
  "view",
  "lang",
  "format",
  "interval",
  "granularity",
  "start_date",
  "end_date",
  "version",
  "environment",
  "project_id",
  "workspace_id",
  "organization_id",
  "dataset",
  "dataset_id",
  "trace_id",
  "span_id",
  "observation_span_id",
  "custom_eval_config_id",
  "run_id",
  "eval_id",
  "experiment_id",
  "prompt_id",
  "template_id",
]);
const API_QUERY_KEY_SET = new Set(API_QUERY_KEYS);
const isApiQueryKey = (name) => API_QUERY_KEY_SET.has(name.toLowerCase());

// `query` (without "?") with only the API_QUERY_KEYS names kept, and each
// URL in a kept value (decoded, as the API reads it) reduced like any other
// (reduceUrlsInText, which also decodes further layers unless `nested`: a
// query inside an already decoded URL); the same string when nothing
// changes.
function allowedApiQuery(query, nested = false) {
  const params = new URLSearchParams(query);
  const kept = new URLSearchParams();
  let changed = false;
  for (const [name, value] of params) {
    if (!isApiQueryKey(name)) {
      changed = true;
      continue;
    }
    const reduced = reduceUrlsInText(value, { nested });
    if (reduced !== value) changed = true;
    kept.append(name, reduced);
  }
  return changed ? kept.toString() : query;
}

// An API URL (`raw`, parsed as `url`): its query reduced to API_QUERY_KEYS
// and its fragment dropped. `raw` itself when nothing changes.
function reduceApiUrl(raw, url, nested = false) {
  if (!url.search && !url.hash) return raw;
  const query = allowedApiQuery(url.search.slice(1), nested);
  if (!url.hash && query === url.search.slice(1)) return raw;
  return withoutQuery(raw) + (query ? `?${query}` : "");
}

/**
 * Query parameter names dropped from URLs on the app's origins (request and
 * page URLs, Referer, navigation breadcrumbs, Replay page URLs), compared in
 * lower case: free text a user types into a search field that the app keeps
 * in the address. API URLs keep only API_QUERY_KEYS, which never lists them.
 */
export const PAGE_FREE_TEXT_QUERY_KEYS = Object.freeze(["search"]);
const isFreeTextQueryKey = (name) =>
  PAGE_FREE_TEXT_QUERY_KEYS.includes(name.toLowerCase());
// One of those names as a parameter: in the query, in the fragment, or in a
// query inside the fragment (a hash route, or the URL Replay builds from
// pathname + hash + search on a reload with a fragment).
const FREE_TEXT_PARAMETER = new RegExp(
  `[?#&](?:${keyPattern(PAGE_FREE_TEXT_QUERY_KEYS)})=`,
  "i",
);

/**
 * True when `value` (a page URL, path or parameter value) has a
 * PAGE_FREE_TEXT_QUERY_KEYS parameter, as written or after up to
 * DECODE_LEVELS percent-decoding steps (so one inside a return parameter,
 * such as the login link AuthGuard builds from a Skills search page, counts
 * too). A value still encoded after those steps counts as well. Replay does
 * not record on such a page (replay-route-guard.js): its Meta event writes
 * window.location.href as it is, outside every hook.
 */
export function hasFreeTextQuery(value) {
  if (typeof value !== "string") return false;
  let current = value;
  for (let level = 0; level <= DECODE_LEVELS; level += 1) {
    if (FREE_TEXT_PARAMETER.test(current)) return true;
    const next = decodeOnce(current);
    if (next === current) return false;
    current = next;
  }
  return true;
}

// `query` (parameters without the leading "?" or "#") without the
// PAGE_FREE_TEXT_QUERY_KEYS names, and with the same names removed from a
// page or URL held in another parameter's value (returnTo=/page?search=...);
// a value that still holds one after that is removed whole. The same string
// when nothing changes.
function withoutFreeTextParameters(query, depth) {
  if (!query || !hasFreeTextQuery(`?${query}`)) return query;
  const params = new URLSearchParams(query);
  const kept = new URLSearchParams();
  let changed = false;
  for (const [name, value] of params) {
    if (isFreeTextQueryKey(name)) {
      changed = true;
      continue;
    }
    let next = value;
    if (hasFreeTextQuery(value)) {
      if (depth < NESTING_LEVELS) next = withoutFreeTextQuery(value, depth + 1);
      if (hasFreeTextQuery(next)) {
        changed = true;
        continue;
      }
    }
    if (next !== value) changed = true;
    kept.append(name, next);
  }
  return changed ? kept.toString() : query;
}

// `rest` (a URL, path or path with query) without the
// PAGE_FREE_TEXT_QUERY_KEYS names in its query, in its fragment, in a query
// inside its fragment, or in a page held in a parameter value; `rest` itself
// when it has none.
function withoutFreeTextQuery(rest, depth = 0) {
  if (!hasFreeTextQuery(rest)) return rest;
  const hash = rest.indexOf("#");
  let head = hash < 0 ? rest : rest.slice(0, hash);
  let fragment = hash < 0 ? "" : rest.slice(hash);
  const start = head.indexOf("?");
  if (start >= 0) {
    const query = head.slice(start + 1);
    const kept = withoutFreeTextParameters(query, depth);
    if (kept !== query) head = head.slice(0, start) + (kept ? `?${kept}` : "");
  }
  if (fragment) {
    const inner = fragment.indexOf("?");
    const begin = inner >= 0 ? inner : fragment.includes("=") ? 0 : -1;
    if (begin >= 0) {
      const query = fragment.slice(begin + 1);
      const kept = withoutFreeTextParameters(query, depth);
      if (kept !== query) {
        fragment =
          inner >= 0
            ? fragment.slice(0, inner) + (kept ? `?${kept}` : "")
            : kept
              ? `#${kept}`
              : "";
      }
    }
  }
  const result = head + fragment;
  // Still there (encoded past the steps followed): query and fragment go.
  return hasFreeTextQuery(result) ? withoutQuery(result) : result;
}

const withoutQuery = (url) => url.replace(/[?#][\s\S]*$/, "");
const REDUCED_PROTOCOLS = ["http:", "https:", "ws:", "wss:"];
// A request method before the URL, as in an http.client span description
// ("GET https://host/path"), and any whitespace around it.
const REQUEST_METHOD = /^\s*((?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+)?/i;

const isWebUrl = (raw) =>
  /^(?:https?|wss?):/i.test(raw) || raw.startsWith("//");

/**
 * Reduces one URL-valued telemetry field (after the URL scrub above):
 * - an absolute, protocol-relative or relative URL is judged as the browser
 *   resolves it (against the document base): on another origin than the
 *   app's it keeps only its origin; a relative one whose resolved form the
 *   URL scrub changes (dot segments: "/docs/../shared/...") is replaced by
 *   that scrubbed form;
 * - an API URL keeps its path, and of its query only API_QUERY_KEYS;
 * - with `resource` (a loaded resource: an image, script, style sheet or
 *   request in resource timing), a URL on the app's origins, or a relative
 *   one, loses its query and fragment;
 * - otherwise a URL on the app's origins loses the
 *   PAGE_FREE_TEXT_QUERY_KEYS names (also inside a return parameter and in
 *   a query inside the fragment), and each URL in a parameter name or value,
 *   or in a query or fragment segment that is not a parameter ("?<URL>",
 *   "&<URL>", "#/route/<URL>"), in any encoding the text reducer decodes, is
 *   reduced the same way (reduceParameterValues, reduceEncodedUrlsInText).
 *   HTML character references in the query and fragment are decoded before
 *   they are split into segments, and a value that holds a URL written as
 *   it is runs to the next "#", so that URL's own query goes with it;
 * - then, unless `nested`, every percent-encoded URL left anywhere in the
 *   result is reduced in place (reduceEncodedUrlTokens), behind the rules
 *   above;
 * - a data: URL keeps only "data:"; other values that are not an http(s) or
 *   ws(s) URL (text, blob: URLs) keep their text with each URL in it
 *   reduced. An absolute URL that does not parse is replaced, and one cut
 *   off before its authority ends (the SDK truncates long values and
 *   appends "...") keeps only its scheme.
 * Absolute and relative app URLs alike are judged on the path the browser
 * resolves (dot segments removed), so a credential path behind "/../" is
 * scrubbed. A leading request method ("GET ") is kept, and a user name and
 * password are removed (withoutUserinfo, and the parsed URL for one the
 * pattern misses, such as one with a line break in it). `nested` marks a URL
 * decoded from another one: its own encoded URLs are not decoded again.
 * `depth` counts URLs nested in parameter values; past NESTING_LEVELS an app
 * URL loses its query and fragment.
 */
function reduceTelemetryUrlBySegments(
  input,
  { resource = false, nested = false, depth = 0 } = {},
) {
  if (typeof input !== "string") return input;
  const value = withoutUserinfo(input);
  const method = value.match(REQUEST_METHOD);
  const prefix = method[1] ?? "";
  // The rest, whitespace included: a URL as an application passed it can
  // hold a space, and the URL parser decides what it is.
  const raw = value.slice(method[0].length).trim();
  if (!raw) return value;
  // A data: URL holds the content itself.
  if (/^data:/i.test(raw)) return `${prefix}data:`;
  // What is left of a cut-off authority may be part of a user name or
  // password: fail closed.
  const cut = raw.match(TRUNCATED_AUTHORITY);
  if (cut) return prefix + (cut[1] || FILTERED);
  const absolute = /^[a-z][a-z0-9+.-]*:/i.test(raw) || raw.startsWith("//");
  const url = resolveUrl(raw);
  if (!url) {
    if (isWebUrl(raw)) return FILTERED;
    if (absolute || !resource) return value;
    const path = withoutQuery(raw);
    return path === raw ? value : prefix + path;
  }
  if (!REDUCED_PROTOCOLS.includes(url.protocol)) {
    return nested ? value : reduceUrlsInText(value, { resource, depth });
  }
  // Without a page (no window), a relative URL cannot be resolved; it is
  // kept as an app URL.
  if (!isAppOrigin(url.origin) && (absolute || pageOrigin())) {
    return prefix + url.origin;
  }
  let rest = raw;
  // A user name or password the pattern did not remove (the URL parser drops
  // a tab or line break inside the authority, the pattern stops there).
  if (absolute && (url.username || url.password)) {
    rest = url.origin + url.pathname + url.search + url.hash;
  }
  // The path as the browser resolves it, for absolute and relative URLs.
  const resolved = url.pathname + url.search + url.hash;
  const scrubbed = scrubProtocolUrl(resolved);
  if (scrubbed === FILTERED) return prefix + FILTERED;
  if (scrubbed !== resolved) rest = absolute ? url.origin + scrubbed : scrubbed;
  let result;
  if (resource || depth > NESTING_LEVELS) {
    result = withoutQuery(rest);
  } else if (isApiOrigin(url.origin)) {
    result = reduceApiUrl(rest, url, nested);
    if (!nested) result = reduceEncodedUrlsOutsideParameters(result, { depth });
  } else {
    result = reduceParameterValues(withoutFreeTextQuery(rest), {
      nested,
      depth,
    });
    if (!nested) result = reduceEncodedUrlsOutsideParameters(result, { depth });
  }
  // Another URL written into this one as it is (a list "app-url,url", or a
  // URL in the path): each is reduced on its own (reduceRawUrlsInText ends a
  // match where the next URL starts, so this one is not read again).
  if (result !== FILTERED && EMBEDDED_URL.test(result)) {
    result =
      depth < NESTING_LEVELS
        ? reduceRawUrlsInText(result, { resource, nested: true, depth: depth + 1 })
        : withoutQuery(result.slice(0, result.search(EMBEDDED_URL) + 1));
  }
  // The scan of the whole string behind the per-segment rules: a URL
  // percent-encoded anywhere in it.
  if (!nested && result !== FILTERED) {
    result = reduceEncodedUrlTokens(result, { resource, depth: depth + 1 });
  }
  return result === raw ? value : prefix + result;
}

/**
 * Reduces one URL-valued telemetry field (URL fields, request and resource
 * span names, page URLs, and the Replay checks that compare a URL with its
 * reduced form) in two ways: the per-segment rule above
 * (reduceTelemetryUrlBySegments) and the whole-value reduction
 * (wholeReduceTelemetryUrl). When both give the same string it is returned;
 * otherwise the whole value is replaced (agreedReduction).
 */
export function reduceTelemetryUrl(input, options = {}) {
  const segment = reduceTelemetryUrlBySegments(input, options);
  return agreedReduction(segment, () =>
    wholeReduceTelemetryUrl(input, options),
  );
}

// A URL that starts inside another value: "scheme://" after the first
// character, or "//" after ",", ";" or "|".
const EMBEDDED_URL = /[\s\S](?:https?|wss?):\/\/|[,;|]\/\//i;

// `rest` (a URL, path or bare query) with a URL hidden in an encoded form
// outside parameter values (which reduceParameterValues and the API query
// rule cover) reduced: in the path ("/proxy/https%3A%2F%2Fhost%2F...") or
// in a fragment that is not parameters ("#%2F%2Fhost%2Fp").
function reduceEncodedUrlsOutsideParameters(rest, options = {}) {
  const cut = rest.search(/[?#]/);
  if (cut < 0) return reduceEncodedUrlsInText(rest, options);
  const head = reduceEncodedUrlsInText(rest.slice(0, cut), options);
  if (head === FILTERED) return FILTERED;
  let tail = rest.slice(cut);
  const hash = tail.indexOf("#");
  if (hash >= 0 && !tail.includes("=", hash)) {
    const fragment = tail.slice(hash + 1);
    const reduced = reduceEncodedUrlsInText(fragment, options);
    if (reduced !== fragment) tail = tail.slice(0, hash + 1) + reduced;
  }
  return head + tail;
}

// An http(s) or ws(s) URL, or a protocol-relative one, whose authority runs
// to the end of the value and ends in the "..." the SDK appends when it
// truncates a value (request.url: maxValueLength, 250 characters).
const TRUNCATED_AUTHORITY = /^((?:https?|wss?):)?\/\/[^/?#\s]*\.\.\.$/i;

// "//", as written or JSON-escaped ("\/\/"), and what may follow the "//"
// of a protocol-relative URL (as in URL_IN_TEXT).
const SLASHES = "(?://|\\\\/\\\\/)";
const AFTER_SLASHES = "(?=[^\\s/<>\"'`\\]])";
// A parameter value, or a segment, that holds a URL written as it is: an
// absolute http(s) or ws(s) URL anywhere in it (its slashes as written or
// JSON-escaped, "https:\/\/"), or a protocol-relative one at its start (also
// JSON-escaped) or where URL_IN_TEXT finds one (after whitespace, a quote, a
// bracket, "=", ",", ";" or "|"). It runs to the next "#", not the next "&":
// that URL's own query ("?token=t&sig=s") goes with it.
const RAW_URL_RUN =
  `(?:${SLASHES}${AFTER_SLASHES}` +
  `|[^&#]*?(?:(?:https?|wss?):${SLASHES}|[\\s"'\`<>([=,;|]//${AFTER_SLASHES}))` +
  "[^#]*";
// One segment of the query and fragment of a URL: after its "?", "#" or
// "&", either a parameter ("name=value"; the name holds no "?") or a
// segment that is not one ("?<URL>", "&<URL>", "#/route/<URL>?x=1"). The
// value, or the segment, runs to the next "&" or "#" (a "?" after the first
// one is data), or to the next "#" when it holds a URL written as it is
// (RAW_URL_RUN).
const URL_SEGMENT = new RegExp(
  `([?#&])(?:([^=&#?]*)=(${RAW_URL_RUN}|[^&#]*)|(${RAW_URL_RUN}|[^&#]*))`,
  "gi",
);

// encodeURIComponent, or the placeholder, encoded, for text it rejects with
// a URIError (a lone surrogate already in the input), so the value is
// replaced instead of the event hook or the render throwing.
const encodeComponent = (text) => {
  try {
    return encodeURIComponent(text);
  } catch {
    return encodeURIComponent(FILTERED);
  }
};

// `text` (a parameter name or value, or a segment, of an app URL) with each
// URL in it reduced: a URL written as it is is reduced in place; one in an
// encoded form (reduceEncodedUrlsInText) is decoded, reduced, and the whole
// text encoded again (encodeComponent), so neither the decoded nor the
// encoded secret is left. The same string when nothing changes.
function reduceUrlsInComponent(text, options) {
  if (!text) return text;
  const plain = reduceRawUrlsInText(text, options);
  if (!options.nested) {
    const decoded = reduceEncodedUrlsInText(plain, options);
    if (decoded !== plain) return encodeComponent(decoded);
  }
  return plain;
}

// `tail` (a query and fragment) with each parameter name and value, and
// each segment that is not a parameter (URL_SEGMENT), reduced
// (reduceUrlsInComponent).
function reduceSegments(tail, options) {
  return tail.replace(URL_SEGMENT, (match, mark, name, value, segment) =>
    name === undefined
      ? mark + reduceUrlsInComponent(segment, options)
      : `${mark}${reduceUrlsInComponent(name, options)}=${reduceUrlsInComponent(value, options)}`,
  );
}

// `tail` with its HTML character references decoded until it is stable, up
// to TEXT_DECODE_ROUNDS layers ("&amp;#x2F;" is two); null when it still
// changes after that.
function decodeReferencesBeforeSplit(tail) {
  if (!tail.includes("&")) return tail;
  let current = tail;
  for (let round = 0; round <= TEXT_DECODE_ROUNDS; round += 1) {
    const next = decodeCharacterReferences(current);
    if (next === current) return current;
    current = next;
  }
  return null;
}

// `rest` (an app URL, path or bare query) with each URL in its query and
// fragment reduced (reduceSegments): in every parameter name and value, and
// in every segment that is not a parameter. HTML character references in
// the query and fragment are decoded before the split into segments
// (decodeReferencesBeforeSplit): "&#x2F;" holds "&" and "#", so the split
// would cut a URL written with them into pieces that show no URL. The
// decoded form is kept when a URL in it is reduced; otherwise the query and
// fragment are read as written. The same string when nothing changes;
// FILTERED when the references still change after TEXT_DECODE_ROUNDS
// layers.
function reduceParameterValues(rest, { nested = false, depth = 0 } = {}) {
  const start = rest.search(/[?#]/);
  if (start < 0) return rest;
  const options = { nested, depth: depth + 1 };
  const tail = rest.slice(start);
  const decoded = decodeReferencesBeforeSplit(tail);
  if (decoded === null) return FILTERED;
  if (decoded !== tail) {
    const fromDecoded = reduceSegments(decoded, options);
    if (fromDecoded !== decoded) return rest.slice(0, start) + fromDecoded;
  }
  const reduced = reduceSegments(tail, options);
  return reduced === tail ? rest : rest.slice(0, start) + reduced;
}

// Every absolute http(s) or ws(s) URL in text (a click breadcrumb's element
// selector keeps an element's title, alt and aria-label; a console message
// can log a URL), and every protocol-relative one ("//host/...") where a URL
// can start: at the start of the text, or after whitespace, a quote, a
// bracket, "=" or ",".
// - The authority may hold an IPv6 literal ("[::1]:8443"), and a tab or line
//   break the URL parser drops ("user:pa\nss@host").
// - The rest ends at whitespace, "<", ">", "]" or a quote that closes the
//   value (one followed by whitespace, punctuation, another quote or bracket,
//   or the end); a quote inside the path ("/a'b?token=") does not end it.
// - A match ends where another URL starts: at "scheme://" anywhere, and at
//   "//" after ",", ";" or "|" (a list of URLs, a URL in a query value
//   written as it is), so the next URL is reduced on its own.
const URL_START = "(?:https?|wss?):\\/\\/";
const AUTHORITY_CHAR = "[^\\s/\\\\?#<>\"'`\\[\\],;|]";
const AUTHORITY = `(?:${AUTHORITY_CHAR}|\\[[0-9a-f:.]*\\]|[\\t\\n\\r]+(?=${AUTHORITY_CHAR}))*`;
const URL_REST =
  `(?:(?!${URL_START})[^\\s<>"'\`\\],;|]` +
  `|[,;|](?!${URL_START}|\\/\\/)` +
  `|["'\`](?![\\s,;:.)}\\]\\["'\`>]|$))*`;
const URL_IN_TEXT = new RegExp(
  `\\b${URL_START}${AUTHORITY}${URL_REST}` +
    `|(^|[\\s"'\`<>([=,;|])(\\/\\/(?=[^\\s/<>"'\`\\]])${AUTHORITY}${URL_REST})`,
  "gi",
);

// Each absolute and protocol-relative URL in `text`, as written, reduced by
// the per-segment rule (reduceTelemetryUrlBySegments).
function reduceRawUrlsInText(text, options = {}) {
  if (!text.includes("//")) return text;
  return text.replace(URL_IN_TEXT, (match, lead, relative) =>
    relative === undefined
      ? reduceTelemetryUrlBySegments(match, options)
      : lead + reduceTelemetryUrlBySegments(relative, options),
  );
}

// Decoding rounds for text, the same limit as for page URL parameters.
const TEXT_DECODE_ROUNDS = DECODE_LEVELS;
const ENTITY_CHARACTERS = Object.freeze({
  amp: "&",
  quot: '"',
  apos: "'",
  lt: "<",
  gt: ">",
  sol: "/",
  bsol: "\\",
  colon: ":",
  quest: "?",
  num: "#",
  equals: "=",
  commat: "@",
  percnt: "%",
  period: ".",
  comma: ",",
  semi: ";",
  lsqb: "[",
  rsqb: "]",
  nbsp: " ",
});
// The character a reference or escape names. A code point in the
// surrogate range (0xD800-0xDFFF), half of a UTF-16 pair on its own, becomes
// U+FFFD, as browsers decode such a reference: decoded text never holds a
// lone surrogate, which encodeURIComponent rejects with a URIError.
const REPLACEMENT_CHARACTER = String.fromCharCode(0xfffd);
const fromCodePoint = (match, code) => {
  if (!Number.isInteger(code) || code <= 0 || code > 0x10ffff) return match;
  return code >= 0xd800 && code <= 0xdfff
    ? REPLACEMENT_CHARACTER
    : String.fromCodePoint(code);
};
// A backslash-u escape of four hex digits; a surrogate pair written as two
// escapes (a high one, D800-DBFF, then a low one, DC00-DFFF) is one
// character.
const JSON_UNICODE_ESCAPE =
  /\\u(d[89ab][0-9a-f]{2})\\u(d[c-f][0-9a-f]{2})|\\u([0-9a-f]{4})/gi;

// One layer of HTML character references ("&#x2F;", "&#47;", "&sol;",
// "&quot;").
function decodeCharacterReferences(value) {
  return value.replace(
    /&(?:#x([0-9a-f]{1,6})|#([0-9]{1,7})|([a-z]{2,8}));/gi,
    (match, hex, decimal, name) => {
      if (hex) return fromCodePoint(match, parseInt(hex, 16));
      if (decimal) return fromCodePoint(match, parseInt(decimal, 10));
      return ENTITY_CHARACTERS[name.toLowerCase()] ?? match;
    },
  );
}

// One layer of each encoding text can carry a URL in: JSON string escapes
// ("https:\/\/", and a backslash-u escape of four hex digits), HTML
// character references (decodeCharacterReferences) and percent-encoding
// ("%2F").
function decodeTextLayer(value) {
  const unescaped = value
    .replace(JSON_UNICODE_ESCAPE, (match, high, low, single) =>
      single === undefined
        ? String.fromCharCode(parseInt(high, 16), parseInt(low, 16))
        : fromCodePoint(match, parseInt(single, 16)),
    )
    .replace(/\\([\\/"'])/g, "$1");
  const referenced = decodeCharacterReferences(unescaped);
  return referenced.replace(/%[0-9a-f]{2}/gi, (escape) =>
    String.fromCharCode(parseInt(escape.slice(1), 16)),
  );
}

const ENCODED_TEXT = /%[0-9a-f]{2}|\\[/u\\]|&#|&[a-z]{2,8};/i;

/**
 * `text` with every URL hidden in an encoded form reduced. The text is
 * decoded one layer at a time (decodeTextLayer: percent-encoded once or
 * several times, JSON escaped, HTML entities, or a mix), and after each
 * layer the URLs it shows are reduced (reduceRawUrlsInText) before the next
 * layer is decoded, so a later layer cannot end a URL early (a "%2520" in
 * its query that becomes a space). When no layer shows a URL that changes,
 * `text` is returned as it is; otherwise the decoded, reduced text, so
 * neither the decoded nor the encoded secret is left. Text still changing
 * after TEXT_DECODE_ROUNDS layers is replaced as a whole, whatever its
 * encodings.
 */
function reduceEncodedUrlsInText(text, options = {}) {
  if (typeof text !== "string" || !ENCODED_TEXT.test(text)) return text;
  const nested = { ...options, nested: true };
  let current = text;
  let reduced = false;
  for (let round = 0; ; round += 1) {
    const next = decodeTextLayer(current);
    if (next === current) break;
    if (round === TEXT_DECODE_ROUNDS) return FILTERED;
    current = reduceRawUrlsInText(next, nested);
    if (current !== next) reduced = true;
  }
  return reduced ? scrubProtocolUrl(current) : text;
}

// A URL percent-encoded once or more, as one run of the characters
// encodeURIComponent keeps and "%" escapes ("https%3A%2F%2Fhost%2Fp%3F...",
// "%2F%2Fhost...", "https%253A%252F%252F..."), after any character (an
// encoded delimiter such as "%22" included). The run holds no "?", "#",
// "&", "=" or "/" as written, so replacing it leaves the URL around it as
// it is.
const ENCODED_URL_TOKEN =
  /(?:(?:https?|wss?)%(?:25)*3a)?(?:%(?:25)*2f){2}[\w.~!*()%+-]*/gi;

// `rest` (a URL, or its query or fragment) with each ENCODED_URL_TOKEN
// decoded and reduced (reduceEncodedUrlsInText) and, when that changes it,
// encoded again (encodeComponent): the scan of the whole string behind the
// per-segment rule (reduceParameterValues). A token the reduction keeps
// stays as written.
function reduceEncodedUrlTokens(rest, options = {}) {
  if (!/%(?:25)*2f/i.test(rest)) return rest;
  return rest.replace(ENCODED_URL_TOKEN, (token) => {
    const reduced = reduceEncodedUrlsInText(token, options);
    return reduced === token ? token : encodeComponent(reduced);
  });
}

/**
 * `text` with each URL in it reduced as reduceTelemetryUrl does: absolute
 * and protocol-relative URLs as written, and (unless `nested`) URLs in an
 * encoded form (reduceEncodedUrlsInText). `resource` reduces each as a
 * loaded resource.
 */
function reduceUrlsInText(text, options = {}) {
  if (typeof text !== "string") return text;
  const result = reduceRawUrlsInText(text, options);
  return options.nested ? result : reduceEncodedUrlsInText(result, options);
}

// Text surfaces get the same check as URL fields and query attributes: the
// per-segment and whole-value text reductions must agree (agreedReduction).
function reduceTextBothWays(text, options = {}) {
  if (typeof text !== "string") return text;
  return agreedReduction(reduceUrlsInText(text, options), () =>
    wholeReduceUrlsInText(text, options),
  );
}

// `segment` (the per-segment result) when the whole-value reduction
// (`whole`, called here) gives the same string; otherwise FILTERED, and
// FILTERED too when the whole-value reduction throws (a URIError from
// encodeURIComponent on a lone surrogate).
function agreedReduction(segment, whole) {
  let other;
  try {
    other = whole();
  } catch {
    return FILTERED;
  }
  return other === segment ? segment : FILTERED;
}

// The whole-value reduction: the reducers as they were before the
// per-segment rule, kept unchanged under their own names so both results
// can be compared (agreedReduction). A parameter value runs to the next "&"
// or "#" (PARAMETER_VALUE); encoded text is decoded until it is stable and
// then reduced once (wholeReduceEncodedUrlsInText); a query or fragment
// attribute is read as text first (wholeQueryAttribute). They call only
// each other and helpers both reductions share (scrubProtocolUrl,
// withoutFreeTextQuery, URL_IN_TEXT, scrubQueryAttributeForPath).

// One query or fragment parameter of a URL ("?name=value", "&name=value",
// "#name=value"); the value runs to the next "&" or "#".
const PARAMETER_VALUE = /([?#&][^=&#?]*=)([^&#]*)/g;

// A URL, or the start of one still encoded.
const URL_TRACE = /\/\/|%(?:25)*(?:2f|3a)/i;

function wholeReduceTelemetryUrl(
  input,
  { resource = false, nested = false, depth = 0 } = {},
) {
  if (typeof input !== "string") return input;
  const value = withoutUserinfo(input);
  const method = value.match(REQUEST_METHOD);
  const prefix = method[1] ?? "";
  const raw = value.slice(method[0].length).trim();
  if (!raw) return value;
  if (/^data:/i.test(raw)) return `${prefix}data:`;
  const cut = raw.match(TRUNCATED_AUTHORITY);
  if (cut) return prefix + (cut[1] || FILTERED);
  const absolute = /^[a-z][a-z0-9+.-]*:/i.test(raw) || raw.startsWith("//");
  const url = resolveUrl(raw);
  if (!url) {
    if (isWebUrl(raw)) return FILTERED;
    if (absolute || !resource) return value;
    const path = withoutQuery(raw);
    return path === raw ? value : prefix + path;
  }
  if (!REDUCED_PROTOCOLS.includes(url.protocol)) {
    return nested ? value : wholeReduceUrlsInText(value, { resource, depth });
  }
  if (!isAppOrigin(url.origin) && (absolute || pageOrigin())) {
    return prefix + url.origin;
  }
  let rest = raw;
  if (absolute && (url.username || url.password)) {
    rest = url.origin + url.pathname + url.search + url.hash;
  }
  const resolved = url.pathname + url.search + url.hash;
  const scrubbed = scrubProtocolUrl(resolved);
  if (scrubbed === FILTERED) return prefix + FILTERED;
  if (scrubbed !== resolved) rest = absolute ? url.origin + scrubbed : scrubbed;
  let result;
  if (resource || depth > NESTING_LEVELS) {
    result = withoutQuery(rest);
  } else if (isApiOrigin(url.origin)) {
    result = wholeReduceApiUrl(rest, url, nested);
    if (!nested) {
      result = wholeReduceEncodedUrlsOutsideParameters(result, { depth });
    }
  } else {
    result = wholeReduceParameterValues(withoutFreeTextQuery(rest), {
      nested,
      depth,
    });
    if (!nested) {
      result = wholeReduceEncodedUrlsOutsideParameters(result, { depth });
    }
  }
  if (result !== FILTERED && EMBEDDED_URL.test(result)) {
    result =
      depth < NESTING_LEVELS
        ? wholeReduceRawUrlsInText(result, {
            resource,
            nested: true,
            depth: depth + 1,
          })
        : withoutQuery(result.slice(0, result.search(EMBEDDED_URL) + 1));
  }
  return result === raw ? value : prefix + result;
}

function wholeAllowedApiQuery(query, nested = false) {
  const params = new URLSearchParams(query);
  const kept = new URLSearchParams();
  let changed = false;
  for (const [name, value] of params) {
    if (!isApiQueryKey(name)) {
      changed = true;
      continue;
    }
    const reduced = wholeReduceUrlsInText(value, { nested });
    if (reduced !== value) changed = true;
    kept.append(name, reduced);
  }
  return changed ? kept.toString() : query;
}

function wholeReduceApiUrl(raw, url, nested = false) {
  if (!url.search && !url.hash) return raw;
  const query = wholeAllowedApiQuery(url.search.slice(1), nested);
  if (!url.hash && query === url.search.slice(1)) return raw;
  return withoutQuery(raw) + (query ? `?${query}` : "");
}

function wholeReduceEncodedUrlsOutsideParameters(rest, options = {}) {
  const cut = rest.search(/[?#]/);
  if (cut < 0) return wholeReduceEncodedUrlsInText(rest, options);
  const head = wholeReduceEncodedUrlsInText(rest.slice(0, cut), options);
  if (head === FILTERED) return FILTERED;
  let tail = rest.slice(cut);
  const hash = tail.indexOf("#");
  if (hash >= 0 && !tail.includes("=", hash)) {
    const fragment = tail.slice(hash + 1);
    const reduced = wholeReduceEncodedUrlsInText(fragment, options);
    if (reduced !== fragment) tail = tail.slice(0, hash + 1) + reduced;
  }
  return head + tail;
}

function wholeReduceParameterValues(rest, { nested = false, depth = 0 } = {}) {
  if (!rest.includes("=")) return rest;
  const options = { nested, depth: depth + 1 };
  return rest.replace(PARAMETER_VALUE, (match, head, value) => {
    if (!value) return match;
    const plain = wholeReduceRawUrlsInText(value, options);
    if (!nested) {
      const decoded = wholeReduceEncodedUrlsInText(plain, options);
      if (decoded !== plain) return head + encodeURIComponent(decoded);
    }
    return plain === value ? match : head + plain;
  });
}

function wholeReduceRawUrlsInText(text, options = {}) {
  if (!text.includes("//")) return text;
  return text.replace(URL_IN_TEXT, (match, lead, relative) =>
    relative === undefined
      ? wholeReduceTelemetryUrl(match, options)
      : lead + wholeReduceTelemetryUrl(relative, options),
  );
}

const wholeFromCodePoint = (match, code) =>
  Number.isInteger(code) && code > 0 && code <= 0x10ffff
    ? String.fromCodePoint(code)
    : match;

function wholeDecodeTextLayer(value) {
  return value
    .replace(/\\u([0-9a-f]{4})/gi, (match, hex) =>
      wholeFromCodePoint(match, parseInt(hex, 16)),
    )
    .replace(/\\([\\/"'])/g, "$1")
    .replace(
      /&(?:#x([0-9a-f]{1,6})|#([0-9]{1,7})|([a-z]{2,8}));/gi,
      (match, hex, decimal, name) => {
        if (hex) return wholeFromCodePoint(match, parseInt(hex, 16));
        if (decimal) return wholeFromCodePoint(match, parseInt(decimal, 10));
        return ENTITY_CHARACTERS[name.toLowerCase()] ?? match;
      },
    )
    .replace(/%[0-9a-f]{2}/gi, (escape) =>
      String.fromCharCode(parseInt(escape.slice(1), 16)),
    );
}

function wholeReduceEncodedUrlsInText(text, options = {}) {
  if (typeof text !== "string" || !ENCODED_TEXT.test(text)) return text;
  let decoded = text;
  let stable = false;
  for (let round = 0; ; round += 1) {
    const next = wholeDecodeTextLayer(decoded);
    if (next === decoded) {
      stable = true;
      break;
    }
    if (round === TEXT_DECODE_ROUNDS) break;
    decoded = next;
  }
  if (!stable && URL_TRACE.test(decoded)) return FILTERED;
  if (decoded === text) return text;
  const reduced = wholeReduceRawUrlsInText(decoded, {
    ...options,
    nested: true,
  });
  return reduced === decoded ? text : scrubProtocolUrl(reduced);
}

function wholeReduceUrlsInText(text, options = {}) {
  if (typeof text !== "string") return text;
  const result = wholeReduceRawUrlsInText(text, options);
  return options.nested
    ? result
    : wholeReduceEncodedUrlsInText(result, options);
}

// Field names whose value is one URL, reduced by reduceTelemetryUrl wherever
// they occur (breadcrumb data, span data and attributes, contexts, extra).
// Script locations (code.filepath, browser.script.invoker) are reduced as a
// loaded resource (SCRIPT_LOCATION_FIELDS): another origin keeps only its
// origin, and an app URL loses its query and fragment.
const REDUCED_URL_FIELDS = new Set([
  "url",
  "href",
  "from",
  "to",
  "previous",
  "referrer",
  "referer",
  "http.url",
  "url.full",
  "url.original",
  "document.referrer",
  "performance.entry.name",
  "lcp.url",
]);
const SCRIPT_LOCATION_FIELDS = new Set([
  "code.filepath",
  "browser.script.invoker",
]);
// A script location is either one URL or path (code.filepath, a script
// invoker given as its source) or text naming an element and its handler, such
// as IMG[src=https://host/path].onload. The first (an http(s) or ws(s) URL, a
// protocol-relative URL or a path) is reduced as a loaded resource; in the
// second, which can start with any word and a colon ("Label: IMG[...]"), each
// URL inside the text is, and the rest is kept.
const SCRIPT_LOCATION_IS_URL = /^\s*(?:(?:https?|wss?):|\/)/i;
function reduceScriptLocation(value) {
  if (SCRIPT_LOCATION_IS_URL.test(value)) {
    return reduceTelemetryUrl(value, { resource: true });
  }
  return reduceTextBothWays(value, { resource: true });
}
// Field names whose value is text that can hold URLs: the selectors of the
// largest-contentful-paint element and of the layout-shift sources
// (cls.source.1, cls.source.2, ...) keep each element's title and alt.
const isReducedTextField = (name) =>
  name === "lcp.element" || name.startsWith("cls.source.");

// The host a request or resource went to (server.address). The browser
// tracing takes it from the whole authority of the URL, so it can start with
// a user name and password ("user:pass@host:8443"); only host[:port] is kept.
function serverAddress(value) {
  const host = value.slice(value.lastIndexOf("@") + 1);
  return host.split(/[\s/\\?#]/, 1)[0];
}

// Page URLs (the event request URL and Referer, Replay URL lists).
const scrubPageField = (value) => reduceTelemetryUrl(scrubPageUrl(value));

// Nested values (console breadcrumb arguments, span attributes, contexts) are
// live application objects of any shape. Every string goes through
// scrubProtocolUrl and then the origin reduction of each URL in the text
// (scrubText), values under URL field names through reduceTelemetryUrl
// (reduceField), and query and fragment attributes (QUERY_ATTRIBUTES)
// through scrubProtocolUrl, the per-segment rule of a URL field and a scan
// of the whole value for URLs written as they are
// (reduceQueryAttributeUrls). Arrays, plain objects and Error instances are walked;
// containers nested deeper than NESTED_DEPTH, and entries visited after
// NESTED_NODES, are replaced by NESTED_PLACEHOLDER instead of being kept
// unchecked. Other objects (DOM nodes, window, URL and class instances) are
// returned as they are, without reading their properties. The input is never
// modified, and a value with nothing to change is returned as the same
// reference.
const NESTED_DEPTH = 8;
const NESTED_NODES = 2000;
const NESTED_PLACEHOLDER = "[Filtered nested value]";
const ERROR_FIELDS = ["name", "message", "stack"];

const isPlainObject = (value) => {
  const prototype = Object.getPrototypeOf(value);
  return prototype === Object.prototype || prototype === null;
};

// Defines rather than assigns, so a "__proto__" key stays an ordinary entry.
const setEntry = (target, key, value) =>
  Object.defineProperty(target, key, {
    value,
    enumerable: true,
    writable: true,
    configurable: true,
  });

// http.client span attributes that hold only the query or the fragment of
// the request URL (@sentry/browser 9.28.1 tracing/request.js and
// @sentry/core fetch.js set http.query and http.fragment next to url and
// http.url; core's OpenTelemetry-style url.query and url.fragment sit next
// to url.full and url.path). Which parameters are secret depends on the
// request path (e.g. request_id on /mcp/oauth/approve-info/), which these
// values lack, so each is scrubbed as part of the URL its sibling names.
const QUERY_ATTRIBUTES = new Map([
  ["http.query", "?"],
  ["url.query", "?"],
  ["http.fragment", "#"],
  ["url.fragment", "#"],
]);
const REQUEST_URL_ATTRIBUTES = ["http.url", "url.full", "url", "url.path"];

// The request path from the first sibling URL attribute; null when there is
// none (or reading it throws).
function requestPath(attributes) {
  for (const name of REQUEST_URL_ATTRIBUTES) {
    let candidate;
    try {
      candidate = attributes[name];
    } catch {
      return null;
    }
    if (typeof candidate === "string") {
      const path = pathOf(candidate);
      return path.startsWith("/") ? path : `/${path}`;
    }
  }
  return null;
}

// Where the request named by the sibling URL attributes goes: "other" when
// one names a URL on another origin than the app's, resolved as the browser
// resolves it (reduceTelemetryUrl keeps only that origin), or an absolute
// one that does not parse; "api" when one names the API host, else "app".
function requestOriginKind(attributes) {
  let kind = "app";
  for (const name of REQUEST_URL_ATTRIBUTES) {
    let value;
    try {
      value = attributes[name];
    } catch {
      return "other";
    }
    if (typeof value !== "string") continue;
    const candidate = value.trim();
    if (!candidate) continue;
    // Another URL written into the request URL ("app-url,https://host/p?..."):
    // its query and fragment may be that URL's, which the URL field reduces
    // to its origin.
    if (EMBEDDED_URL.test(candidate)) return "other";
    const url = resolveUrl(candidate);
    if (!url) {
      if (isWebUrl(candidate)) return "other";
      continue;
    }
    if (!REDUCED_PROTOCOLS.includes(url.protocol)) continue;
    if (!isAppOrigin(url.origin) && (isWebUrl(candidate) || pageOrigin())) {
      return "other";
    }
    if (isApiOrigin(url.origin)) kind = "api";
  }
  return kind;
}

// The query or fragment attribute of an API request: the query keeps only
// API_QUERY_KEYS (as reduceApiUrl), the fragment nothing.
function apiQueryAttribute(key, value) {
  if (typeof value !== "string" || !value || value === FILTERED) return value;
  if (QUERY_ATTRIBUTES.get(key) === "#") return "";
  const hasMark = value.startsWith("?");
  const body = hasMark ? value.slice(1) : value;
  const query = allowedApiQuery(body);
  if (query === body) return value;
  return query && hasMark ? `?${query}` : query;
}

// `raw` is the attribute as recorded and `walked` the result of the URL
// scrub (scrubProtocolUrl). Returns the query or fragment that scrubbing
// the full request URL leaves, in the attribute's own form (with or without its
// leading "?" or "#"); nothing for a request to another origin, and only
// API_QUERY_KEYS for a request to the API host.
function scrubQueryAttribute(attributes, key, raw, walked) {
  if (walked === FILTERED) return walked;
  const kind = raw ? requestOriginKind(attributes) : "app";
  if (kind === "other") return "";
  const scrubbed = scrubQueryAttributeForPath(attributes, key, raw, walked);
  if (kind === "api") return apiQueryAttribute(key, scrubbed);
  return QUERY_ATTRIBUTES.get(key) === "?"
    ? pageQueryAttribute(scrubbed)
    : scrubbed;
}

// The query attribute of a request to the page origin: without the
// PAGE_FREE_TEXT_QUERY_KEYS names, as the request URL itself.
function pageQueryAttribute(value) {
  if (typeof value !== "string" || !value || value === FILTERED) return value;
  const query = value.startsWith("?") ? value : `?${value}`;
  const kept = withoutFreeTextQuery(query);
  if (kept === query) return value;
  return value.startsWith("?") ? kept : kept.slice(1);
}

// A query or fragment attribute (with or without its leading "?" or "#")
// with each URL in it reduced, as in a URL field (reduceParameterValues,
// reduceEncodedUrlsOutsideParameters, then reduceEncodedUrlTokens). Then the
// scan of the whole attribute behind those rules, without decoding: each
// URL written as it is (absolute, or protocol-relative where URL_IN_TEXT
// finds one) is reduced with what follows it across "&" and "#"
// (reduceRawUrlsInText), so a URL the segment rule ended at a "#" of its own
// ("#a=https://host/p#x?token=t&sig=s") keeps only its origin.
function reduceQueryAttributeUrls(value) {
  if (typeof value !== "string" || !value || value === FILTERED) return value;
  const marked = /^[?#]/.test(value) ? value : `?${value}`;
  const reduced = reduceRawUrlsInText(
    reduceEncodedUrlTokens(
      reduceEncodedUrlsOutsideParameters(reduceParameterValues(marked)),
    ),
    { nested: true },
  );
  if (reduced === marked) return value;
  if (reduced === FILTERED || marked === value) return reduced;
  return reduced.slice(1);
}

// The whole-value reduction of a query or fragment attribute (see
// agreedReduction): the attribute read as text and every URL in it reduced
// (wholeScrubText), then scrubbed as part of the request URL its sibling
// names (wholeScrubQueryAttribute), then each URL in a parameter value
// reduced (wholeReduceQueryAttributeUrls).
function wholeQueryAttribute(attributes, key, raw) {
  return wholeReduceQueryAttributeUrls(
    wholeScrubQueryAttribute(attributes, key, raw, wholeScrubText(raw)),
  );
}

const wholeScrubText = (value) =>
  wholeReduceUrlsInText(scrubProtocolUrl(value));

function wholeScrubQueryAttribute(attributes, key, raw, walked) {
  if (walked === FILTERED) return walked;
  const kind = raw ? requestOriginKind(attributes) : "app";
  if (kind === "other") return "";
  const scrubbed = scrubQueryAttributeForPath(attributes, key, raw, walked);
  if (kind === "api") return wholeApiQueryAttribute(key, scrubbed);
  return QUERY_ATTRIBUTES.get(key) === "?"
    ? pageQueryAttribute(scrubbed)
    : scrubbed;
}

function wholeApiQueryAttribute(key, value) {
  if (typeof value !== "string" || !value || value === FILTERED) return value;
  if (QUERY_ATTRIBUTES.get(key) === "#") return "";
  const hasMark = value.startsWith("?");
  const body = hasMark ? value.slice(1) : value;
  const query = wholeAllowedApiQuery(body);
  if (query === body) return value;
  return query && hasMark ? `?${query}` : query;
}

function wholeReduceQueryAttributeUrls(value) {
  if (typeof value !== "string" || !value || value === FILTERED) return value;
  const marked = /^[?#]/.test(value) ? value : `?${value}`;
  const reduced = wholeReduceEncodedUrlsOutsideParameters(
    wholeReduceParameterValues(marked),
  );
  if (reduced === marked) return value;
  if (reduced === FILTERED || marked === value) return reduced;
  return reduced.slice(1);
}

// The page-scoped scrub of a query or fragment attribute, as part of the
// request path its sibling names.
function scrubQueryAttributeForPath(attributes, key, raw, walked) {
  const mark = QUERY_ATTRIBUTES.get(key);
  const hasMark = raw.startsWith(mark);
  const body = hasMark ? raw.slice(1) : raw;
  const path = requestPath(attributes);
  if (path === null) {
    // Without the path, a name that is secret on some page is not kept.
    const names = Array.from(new URLSearchParams(body).keys());
    return names.some((name) => PAGE_KEY_NAMES.has(name.toLowerCase()))
      ? FILTERED
      : walked;
  }
  const full = `${path}${mark}${body}`;
  const scrubbed = scrubProtocolUrl(full);
  if (scrubbed === full) return walked;
  if (typeof scrubbed !== "string" || scrubbed === FILTERED) return FILTERED;
  let parsed;
  try {
    parsed = new URL(scrubbed, BASE);
  } catch {
    return FILTERED;
  }
  const part = mark === "?" ? parsed.search : parsed.hash;
  if (!part) return "";
  return hasMark ? part : part.slice(1);
}

// Reduces a string under a field name that holds a URL (REDUCED_URL_FIELDS),
// a host (server.address) or text with URLs (isReducedTextField); other
// values are returned as they are.
function reduceField(key, value) {
  if (typeof value !== "string") return value;
  const name = key.toLowerCase();
  if (REDUCED_URL_FIELDS.has(name)) return reduceTelemetryUrl(value);
  if (SCRIPT_LOCATION_FIELDS.has(name)) return reduceScriptLocation(value);
  if (name === "server.address") return serverAddress(value);
  if (isReducedTextField(name)) return reduceTextBothWays(value);
  return value;
}

function walkNested(value, state, depth) {
  state.nodes += 1;
  if (typeof value === "string") return state.scrub(value);
  if (!value || typeof value !== "object") return value;
  const isArray = Array.isArray(value);
  const isError = !isArray && value instanceof Error;
  if (!isArray && !isError && !isPlainObject(value)) return value;
  if (depth >= NESTED_DEPTH) return NESTED_PLACEHOLDER;
  if (isArray) {
    let changed = false;
    const result = [];
    for (let index = 0; index < value.length; index += 1) {
      if (state.nodes >= NESTED_NODES) {
        result.push(NESTED_PLACEHOLDER);
        return result;
      }
      const item = walkNested(value[index], state, depth + 1);
      if (item !== value[index]) changed = true;
      result.push(item);
    }
    return changed ? result : value;
  }
  let keys;
  try {
    keys = Object.keys(value);
  } catch {
    return NESTED_PLACEHOLDER;
  }
  // An Error keeps name/message/stack as non-enumerable properties; a changed
  // Error is sent as a plain copy of those and its own entries.
  if (isError) {
    keys = [
      ...ERROR_FIELDS,
      ...keys.filter((key) => !ERROR_FIELDS.includes(key)),
    ];
  }
  let changed = false;
  const result = {};
  for (const key of keys) {
    if (state.nodes >= NESTED_NODES) {
      // Entries past the limit, keys included, are replaced by one entry.
      setEntry(result, NESTED_PLACEHOLDER, NESTED_PLACEHOLDER);
      changed = true;
      break;
    }
    let item;
    try {
      item = value[key];
    } catch {
      setEntry(result, state.scrub(key), NESTED_PLACEHOLDER);
      changed = true;
      continue;
    }
    let next;
    const urlField = REDUCED_URL_FIELDS.has(key.toLowerCase());
    const queryAttribute = QUERY_ATTRIBUTES.has(key);
    if (typeof item === "string" && (urlField || queryAttribute)) {
      // One URL, or the query or fragment of one: the URL scrub, then the
      // origin reduction (reduceField) on the whole value, or the per-segment
      // rule of a URL field (scrubQueryAttribute, reduceQueryAttributeUrls,
      // whose scan of the whole value does not decode), not the reduction
      // of the URLs found in it as text. The text reducer decodes the whole
      // string, so a reduced value would take the next parameter with it
      // ("?dataset=https%3A...%23f&page=2" would become
      // "?dataset=https://host").
      state.nodes += 1;
      next = scrubProtocolUrl(item);
    } else {
      next = walkNested(item, state, depth + 1);
    }
    if (typeof item === "string" && queryAttribute) {
      // The per-segment result, kept only when the whole-value reduction of
      // the attribute gives the same string (agreedReduction).
      next = agreedReduction(
        reduceQueryAttributeUrls(scrubQueryAttribute(value, key, item, next)),
        () => wholeQueryAttribute(value, key, item),
      );
    }
    // The path of a request to another origin goes with the rest of its URL
    // (url.full keeps only the origin).
    if (
      key === "url.path" &&
      typeof item === "string" &&
      requestOriginKind(value) === "other"
    ) {
      next = "";
    }
    next = reduceField(key, next);
    const name = state.scrub(key);
    if (next !== item || name !== key) changed = true;
    setEntry(result, name, next);
  }
  return changed ? result : value;
}

// `scrub` (scrubText) is applied to every string (and key); fields named in
// REDUCED_URL_FIELDS and isReducedTextField are then reduced (reduceField).
function scrubNested(value) {
  return walkNested(value, { nodes: 0, scrub: scrubText }, 0);
}

// Free text that leaves the browser (breadcrumb messages and console
// arguments, a click's element selector, event messages, exception values,
// logentry, transaction names, tags, extra, contexts and span attributes):
// the URL scrub, then every URL in it reduced (reduceUrlsInText).
const scrubText = (value) => reduceTextBothWays(scrubProtocolUrl(value));

// Exception frames: an inline or evaluated script reports the page URL as its
// file name.
function scrubFrame(frame) {
  if (!frame || typeof frame !== "object") return frame;
  return {
    ...frame,
    ...(typeof frame.filename === "string"
      ? { filename: scrubProtocolUrl(frame.filename) }
      : {}),
    ...(typeof frame.abs_path === "string"
      ? { abs_path: scrubProtocolUrl(frame.abs_path) }
      : {}),
  };
}

function scrubStacktrace(stacktrace) {
  if (!Array.isArray(stacktrace?.frames)) return stacktrace;
  return { ...stacktrace, frames: stacktrace.frames.map(scrubFrame) };
}

// The event request: its URL fields, and the Referer header the browser SDK
// adds under request.headers. Both name a page, so they use scrubPageUrl,
// then the origin reduction.
function requestUrlsIn(request) {
  const result = urlsIn(request, scrubPageField);
  if (result?.headers && typeof result.headers === "object") {
    result.headers = urlsIn(result.headers, scrubPageField);
  }
  return result;
}

// Tag values are short strings; a tag can hold the page URL or path.
function tagsIn(tags) {
  if (!tags || typeof tags !== "object" || Array.isArray(tags)) return tags;
  return Object.fromEntries(
    Object.entries(tags).map(([key, value]) => [
      key,
      reduceField(key, scrubText(value)),
    ]),
  );
}

export function scrubSamlBreadcrumb(breadcrumb) {
  if (!breadcrumb || typeof breadcrumb !== "object") return breadcrumb;
  return {
    ...breadcrumb,
    // Console, navigation and click breadcrumbs can carry a URL in their
    // message (a click's element selector keeps title, alt and aria-label).
    ...(typeof breadcrumb.message === "string"
      ? { message: scrubText(breadcrumb.message) }
      : {}),
    // Console breadcrumbs also keep the logged values in data.arguments;
    // fetch, xhr and navigation breadcrumbs keep url, from and to.
    data: scrubNested(breadcrumb.data),
  };
}

// The span operation: `op`, or the sentry.op attribute of a standalone span.
function spanOp(span) {
  if (typeof span.op === "string") return span.op;
  for (const container of [span.data, span.attributes]) {
    if (container && typeof container === "object") {
      const op = container["sentry.op"];
      if (typeof op === "string") return op;
    }
  }
  return "";
}

// A resource span's description as the browser tracing writes it: the entry
// URL with the page origin cut out (resourceUrl.replace(location.origin,
// "")). For a URL on the page's host at another port, or on a host whose
// name starts with the page's, that leaves ":8443/path" or "x.host/path",
// which no longer reads as a URL; such a description is rebuilt into the
// URL it came from. A path, an absolute URL, and data: and blob: URLs are
// returned as they are.
const RESOURCE_URL_OR_PATH = /^\s*(?:(?:https?|wss?):\/\/|\/|data:|blob:)/i;
function resourceUrl(description) {
  if (!description.trim() || RESOURCE_URL_OR_PATH.test(description)) {
    return description;
  }
  const origin = pageOrigin();
  return origin ? origin + description.trim() : description;
}

// The name the SDK gives a request span for a data: URL: it parses
// "data:text/plain;base64,..." as a relative URL and names the span from its
// pathname, "GET text/plain;base64,..." (core fetch.js getSpanStartOptions,
// url.js parseStringToURLObject), so the document travels without its
// "data:" scheme. A media type (or none) up to the first comma, after the
// method, is such a body. Each ";" parameter holds no ";" itself, so a run
// of them without a comma is read once (no backtracking over the ways to
// split it).
const DATA_URL_BODY =
  /^(\s*(?:(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+)?)(?:[a-z][\w.+-]*\/[\w.+-]+)?(?:;[^,;\s/]*)*,/i;
const dataUrlSpanName = (description) => {
  const match = description.match(DATA_URL_BODY);
  return match ? `${match[1]}data:` : description;
};

export function scrubSamlSpan(span) {
  if (!span || typeof span !== "object") return span;
  // Top-level strings (description and similar), then every attribute value:
  // a web-vital span, for one, names the page path in its 'transaction'.
  const result = { ...span };
  for (const [key, value] of Object.entries(span)) {
    if (typeof value === "string") result[key] = scrubText(value);
  }
  // The description of a request ("GET https://host/path") or a loaded
  // resource names its URL; that of an interaction is an element selector.
  const op = spanOp(span);
  if (typeof result.description === "string") {
    if (op.startsWith("resource.")) {
      result.description = reduceTelemetryUrl(
        resourceUrl(result.description),
        { resource: true },
      );
    } else if (op.startsWith("http.")) {
      result.description = reduceTelemetryUrl(
        dataUrlSpanName(result.description),
      );
    } else if (op.startsWith("ui.")) {
      result.description = reduceTextBothWays(result.description);
    }
  }
  if (span.data) result.data = scrubNested(span.data);
  if (span.attributes) result.attributes = scrubNested(span.attributes);
  return result;
}

export function scrubSamlTelemetryEvent(event) {
  if (!event || typeof event !== "object") return event;
  return {
    ...event,
    ...(event.request ? { request: requestUrlsIn(event.request) } : {}),
    ...(event.tags ? { tags: tagsIn(event.tags) } : {}),
    ...(typeof event.message === "string"
      ? { message: scrubText(event.message) }
      : {}),
    ...(event.logentry
      ? {
          logentry: {
            ...event.logentry,
            ...(typeof event.logentry.message === "string"
              ? { message: scrubText(event.logentry.message) }
              : {}),
            ...(typeof event.logentry.formatted === "string"
              ? { formatted: scrubText(event.logentry.formatted) }
              : {}),
            // Parameterized captureMessage keeps the template in message and
            // the interpolated values, such as a URL, in params.
            ...(Array.isArray(event.logentry.params)
              ? { params: event.logentry.params.map(scrubText) }
              : {}),
          },
        }
      : {}),
    ...(Array.isArray(event.exception?.values)
      ? {
          exception: {
            ...event.exception,
            values: event.exception.values.map((value) => ({
              ...value,
              value: scrubText(value.value),
              ...(value?.stacktrace
                ? { stacktrace: scrubStacktrace(value.stacktrace) }
                : {}),
            })),
          },
        }
      : {}),
    ...(typeof event.transaction === "string"
      ? { transaction: scrubText(event.transaction) }
      : {}),
    ...(Array.isArray(event.breadcrumbs)
      ? { breadcrumbs: event.breadcrumbs.map(scrubSamlBreadcrumb) }
      : {}),
    ...(Array.isArray(event.spans)
      ? { spans: event.spans.map(scrubSamlSpan) }
      : {}),
    // Replay events list the page URLs the recording covers.
    ...(Array.isArray(event.urls)
      ? { urls: event.urls.map(scrubPageField) }
      : {}),
    // captureMessage(..., { extra }) from the logger: logged values of any
    // shape, walked like contexts.
    ...(event.extra ? { extra: scrubNested(event.extra) } : {}),
    ...(event.contexts
      ? {
          contexts: Object.fromEntries(
            Object.entries(event.contexts).map(([key, value]) => [
              key,
              scrubNested(value),
            ]),
          ),
        }
      : {}),
  };
}

export function scrubSamlEnvelopeHeaders(headers) {
  if (typeof headers?.trace?.transaction !== "string") return headers;
  const transaction = scrubText(headers.trace.transaction);
  if (transaction === headers.trace.transaction) return headers;
  // DSC can be cached/shared with other spans. Project this outgoing header
  // without changing the SDK's source object or unrelated sampling metadata.
  return { ...headers, trace: { ...headers.trace, transaction } };
}

export function samlUrlPrivacyIntegration() {
  return {
    name: "SamlUrlPrivacy",
    setup(client) {
      // Standalone span DSC is built before beforeSendSpan. The public hook
      // runs synchronously before transport serialization for every envelope.
      client.on("beforeEnvelope", (envelope) => {
        envelope[0] = scrubSamlEnvelopeHeaders(envelope[0]);
      });
    },
    // The SDK truncates request.url to maxValueLength (250 characters, with
    // "..." appended: @sentry/core 9.28.1 prepareEvent.js applyClientOptions)
    // before any event processor or beforeSend runs; a cut inside the
    // authority could leave part of a user name as what reads as the host.
    // preprocessEvent runs before that, after the default HttpContext
    // integration (registered first) has set request.url and Referer from
    // the page address, so the request URLs are reduced while still whole.
    // reduceTelemetryUrl also keeps only the scheme of a URL cut off inside
    // its authority, for anything that reaches it truncated.
    preprocessEvent(event) {
      if (event?.request && typeof event.request === "object") {
        try {
          event.request = requestUrlsIn(event.request);
        } catch {
          // A request the scrub cannot read is not sent (an error here
          // would reach the code that captured the event).
          delete event.request;
        }
      }
    },
    // Replay metadata does not use beforeSend/Transaction in SDK9.47. Its public
    // event-processor path still covers replay_event.urls before transport.
    processEvent: scrubSamlTelemetryEvent,
  };
}

// URL-bearing attributes in Replay's serialized (rrweb) DOM. Only these are
// read; other attributes, text and media stay with Replay's own masking.
// Defence in depth; in production the replay library passes only custom
// (type 5) events to this hook, so recorded DOM attributes are not covered
// by this code. What covers them is described in sentry-replay.ts.
const REPLAY_URL_ATTRIBUTES = new Set([
  "href",
  "src",
  "srcset",
  "action",
  "formaction",
  "xlink:href",
  "poster",
  "cite",
  "ping",
  "background",
  "data",
  "content",
]);
// Past this element depth the children are dropped rather than sent unchecked.
const REPLAY_DOM_DEPTH = 1024;

// Maps `items` with `scrub`, returning `items` itself when nothing changed.
function mapChanged(items, scrub) {
  let result = items;
  items.forEach((item, index) => {
    const next = scrub(item);
    if (next === item) return;
    if (result === items) result = items.slice();
    result[index] = next;
  });
  return result;
}

function scrubReplayAttributes(attributes) {
  if (
    !attributes ||
    typeof attributes !== "object" ||
    Array.isArray(attributes)
  ) {
    return attributes;
  }
  let result = attributes;
  for (const [key, value] of Object.entries(attributes)) {
    if (typeof value !== "string") continue;
    if (!REPLAY_URL_ATTRIBUTES.has(key.toLowerCase())) continue;
    const next = scrubProtocolUrl(value);
    if (next === value) continue;
    if (result === attributes) result = { ...attributes };
    result[key] = next;
  }
  return result;
}

// Copy-on-write: an unchanged node (or subtree) is returned as the same
// reference, so recordings without such a URL are not copied.
function scrubReplayNode(node, depth = 0) {
  if (!node || typeof node !== "object") return node;
  const attributes = scrubReplayAttributes(node.attributes);
  let childNodes = node.childNodes;
  if (Array.isArray(childNodes) && childNodes.length) {
    childNodes =
      depth >= REPLAY_DOM_DEPTH
        ? []
        : mapChanged(childNodes, (child) => scrubReplayNode(child, depth + 1));
  }
  if (attributes === node.attributes && childNodes === node.childNodes) {
    return node;
  }
  return {
    ...node,
    ...(attributes !== node.attributes ? { attributes } : {}),
    ...(childNodes !== node.childNodes ? { childNodes } : {}),
  };
}

function scrubReplayMutation(data) {
  const adds = Array.isArray(data.adds)
    ? mapChanged(data.adds, (add) => {
        if (!add || typeof add !== "object") return add;
        const node = scrubReplayNode(add.node);
        return node === add.node ? add : { ...add, node };
      })
    : data.adds;
  const attributes = Array.isArray(data.attributes)
    ? mapChanged(data.attributes, (change) => {
        if (!change || typeof change !== "object") return change;
        const next = scrubReplayAttributes(change.attributes);
        return next === change.attributes
          ? change
          : { ...change, attributes: next };
      })
    : data.attributes;
  if (adds === data.adds && attributes === data.attributes) return data;
  return { ...data, adds, attributes };
}

// Replay records each resource the page loads (an image, script or style
// sheet; "resource.img", "resource.script", ...) and each request
// ("resource.fetch", "resource.xhr") as a performanceSpan whose description
// is the URL, and blocking the element does not remove that entry. The
// description is reduced as a resource URL (reduceTelemetryUrl): a URL on
// another origin keeps only its origin (whatever carries its signature), and
// an app URL loses its query and fragment. Other performance spans
// (navigation) keep the URL scrub, with the same origin reduction.
function scrubPerformanceSpan(payload) {
  if (!payload || typeof payload !== "object") return payload;
  const { op, description } = payload;
  if (typeof description !== "string") return payload;
  const resource = typeof op === "string" && op.startsWith("resource.");
  const next = reduceTelemetryUrl(
    resource ? resourceUrl(description) : description,
    { resource },
  );
  return next === description ? payload : { ...payload, description: next };
}

export function scrubSamlRecordingEvent(event) {
  if (!event || typeof event !== "object") return event;
  if (!event.data || typeof event.data !== "object") return event;
  // Used as Replay's beforeAddRecordingEvent. The type 2/3/4 branches below
  // are defence in depth; in production the replay library passes only custom
  // (type 5) events to this hook. They are not what keeps the recorded DOM or
  // the Meta href free of credential paths (see sentry-replay.ts and
  // replay-route-guard.js).
  // rrweb FullSnapshot (2) and Mutation (3, source 0) carry the serialized
  // DOM, where a link's href can hold the page path. Only URL-bearing
  // attributes are rewritten, and an unchanged event is returned as is.
  if (event.type === 2) {
    const node = scrubReplayNode(event.data.node);
    return node === event.data.node
      ? event
      : { ...event, data: { ...event.data, node } };
  }
  if (event.type === 3 && event.data.source === 0) {
    const data = scrubReplayMutation(event.data);
    return data === event.data ? event : { ...event, data };
  }
  // rrweb Meta (4) has data.href, the page URL (defence in depth, as above:
  // the Meta event the recorder writes does not pass through this hook, so
  // Replay does not start on a page whose address carries a user name or
  // password, see isCredentialLocation). Its user name and password, query
  // and fragment are dropped, so a page carried in a parameter value
  // (returnTo=...) is not kept even in a form the path patterns do not
  // match, and a page on another origin keeps only that origin.
  // Sentry Custom events (5) include navigation, click and console
  // breadcrumbs and performance spans in data.payload; their text is handled
  // as in scrubSamlBreadcrumb.
  if (event.type === 4) {
    const data = scrubNested(event.data);
    if (!data || typeof data !== "object" || typeof data.href !== "string") {
      return { ...event, data };
    }
    const href = withoutQuery(withoutUserinfo(data.href));
    return { ...event, data: { ...data, href: reduceTelemetryUrl(href) } };
  }
  if (event.type === 5) {
    const { tag } = event.data;
    const payload = scrubNested(event.data.payload);
    return {
      ...event,
      data: {
        ...event.data,
        payload:
          tag === "performanceSpan" ? scrubPerformanceSpan(payload) : payload,
      },
    };
  }
  return event;
}
