import {
  isOneTimeParam,
  MAX_DEPTH,
  nestedUrl,
  ONE_TIME_PARAM_PREFIXES,
  ONE_TIME_PARAMS,
  PAGE_PARAMS,
  pageParamEntries,
  TOKEN_PAGE_PATTERNS,
} from "./analytics-url";
import { isMandatoryReplayBlockedPath } from "./sessionReplayPolicy";

// Normalizes sign-in callback URLs in the Sentry URL fields listed below. It
// does not rewrite other strings or DOM content; normal diagnostics and the
// Replay text/media masking are unchanged. The same fields, and URLs in
// error text, also leave out each page's own one-time names, one-time path
// codes, a user name and password, and search text (scrubProtocolUrl below),
// and drop the Skills library's file-text search (FILE_SEARCH_KEY).
const FILTERED = "[Filtered protocol URL]";
const REDACTED_SEGMENT = "[redacted]";
const TOKEN_PATH_TWO_SEG =
  /(\/(?:auth\/jwt\/(?:invitation\/(?:accept|set-password)|verify)|accounts\/(?:accept-invitation|password-reset-confirm)))\/([^/]+)\/([^/]+)(?=\/|$)/i;
const TOKEN_PATH_SHARED = /^(\/shared)\/([^/]+)(?=\/|$)/i;
const CAPABILITY_KEYS = new Set([
  "saml_code",
  "oauth_code",
  "sso_code",
  "sso_token",
  "access_token",
  "refresh_token",
  "samlresponse",
  "samlrequest",
  "relaystate",
  // Marketplace hand-off codes: main.jsx strips aws_link_code early, but
  // navigation timing, Long Animation Frame and Replay keep the arrival URL.
  "aws_link_code",
  "onboarding_token",
  "onboarding_gcp_token",
]);
// The library's file-text search (useSkillsList contentSearch). The user types
// it and it can quote private file content, so like a capability parameter it
// is dropped on every path.
const FILE_SEARCH_KEY = "content_search";
const isFileSearchKey = (name) =>
  typeof name === "string" && name.toLowerCase() === FILE_SEARCH_KEY;
const CALLBACK_KEYS = new Set(["c", "code", "state"]);
// Query names that sign a storage link: every X-Amz-* and X-Goog-* name (S3
// and GCS signed URLs), and the names below (the older S3 and GCS form,
// CloudFront and Azure). Whoever holds the whole link can read the file
// until it expires. Compared in lower case.
const STORAGE_SIGNATURE_PREFIXES = Object.freeze(["x-amz-", "x-goog-"]);
const STORAGE_SIGNATURE_PARAMS = Object.freeze([
  "signature",
  "sig",
  "awsaccesskeyid",
  "googleaccessid",
  "key-pair-id",
]);
const isStorageSignatureParam = (name) => {
  const lower = name.toLowerCase();
  return (
    STORAGE_SIGNATURE_PARAMS.includes(lower) ||
    STORAGE_SIGNATURE_PREFIXES.some((prefix) => lower.startsWith(prefix))
  );
};
// Also removed on every page, beside CAPABILITY_KEYS: the one-time names
// analytics remove (ONE_TIME_PARAMS, and any name starting with one of
// ONE_TIME_PARAM_PREFIXES, in analytics-url.js) and the storage signature
// names.
const isOneTimeKey = (name) =>
  isOneTimeParam(name) || isStorageSignatureParam(name);
const URL_FIELDS = [
  "url",
  "href",
  "from",
  "to",
  "previous",
  "referrer",
  "referer",
  // The headers in an event's request.headers or response.headers.
  "Referer",
  "location",
  "Location",
  "http.response.header.location",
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
  // The largest image of a page load, often a signed storage link.
  "lcp.url",
];
const MARKER =
  /[?#&](?:saml_code|oauth_code|sso_code|sso_token|access_token|refresh_token|samlresponse|samlrequest|relaystate|aws_link_code|onboarding_token|onboarding_gcp_token)=/i;
const escapeText = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
const alternatives = (names) => names.map(escapeText).join("|");
const ONE_TIME_NAMES = alternatives([
  ...ONE_TIME_PARAMS,
  ...STORAGE_SIGNATURE_PARAMS,
]);
const ONE_TIME_PREFIXES = alternatives([
  ...ONE_TIME_PARAM_PREFIXES,
  ...STORAGE_SIGNATURE_PREFIXES,
]);
// An isOneTimeKey name as a parameter. A name after a prefix ends at the
// next =, ?, &, # or white space, so each one is read once.
const ONE_TIME_MARKER = new RegExp(
  `[?#&](?:${ONE_TIME_NAMES}|(?:${ONE_TIME_PREFIXES})[^=?&#\\s]*)=`,
  "i",
);
// Capability parameter names are recognized on any path. Error text can carry
// them percent-encoded (`?%73aml_code=`), so also scan one decoding level, the
// same level URLSearchParams applies to structured URL fields. Ordinary
// c/code/state handling stays limited to callback paths below.
const decodeOnce = (value) =>
  value.replace(/%[0-9a-f]{2}/gi, (escape) =>
    String.fromCharCode(parseInt(escape.slice(1), 16)),
  );
const FILE_SEARCH_MARKER = /[?#&]content_search=/i;
const hasMarker = (text) =>
  MARKER.test(text) ||
  ONE_TIME_MARKER.test(text) ||
  FILE_SEARCH_MARKER.test(text);
const hasCapabilityMarker = (value) =>
  hasMarker(value) || (value.includes("%") && hasMarker(decodeOnce(value)));
// A file-text search, as written or one decoding level deep.
const hasFileSearchMarker = (value) =>
  typeof value === "string" &&
  (FILE_SEARCH_MARKER.test(value) ||
    (value.includes("%") && FILE_SEARCH_MARKER.test(decodeOnce(value))));
const BASE = "https://protocol-url.invalid/";
const isCallbackPath = (pathname) =>
  pathname === "/saml2_auth" || pathname.includes("/saml2_auth/");
// Shared with the Sentry Replay route rule (sentry-replay-routes.js).
export const isSamlCallbackPath = isCallbackPath;
// A URL in error text, and a URL field (a URL or path, after a request
// method in a span description).
const URL_IN_TEXT = /(?:https?:\/\/|\/)[^\s<>"']+/gi;
const URL_VALUE =
  /^(?:(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+)?((?:https?:\/\/|\/|\?|#)[\s\S]*)$/i;
const hasCallbackMarker = (value) => {
  // Error diagnostics can contain a URL rather than be one. Classify its
  // decoded pathname, not the whole message/query, just as for URL fields.
  for (const [raw] of value.matchAll(URL_IN_TEXT)) {
    let parsed;
    try {
      parsed = new URL(raw, BASE);
    } catch {
      const namespace = raw.indexOf("/saml2_auth/");
      if (
        namespace >= 0 &&
        /[?&](?:c|code|state|token)=/i.test(raw.slice(namespace))
      ) {
        return true;
      }
      continue;
    }
    const fragment = new URLSearchParams(parsed.hash.slice(1));
    if (
      ![...parsed.searchParams.keys(), ...fragment.keys()].some((key) =>
        CALLBACK_KEYS.has(key.toLowerCase()),
      )
    ) {
      continue;
    }
    try {
      if (isCallbackPath(decodeURIComponent(parsed.pathname))) return true;
    } catch {
      // Same fail-closed classification as malformed structured URL paths.
      return true;
    }
  }
  return false;
};

const isUnredactedTokenPathname = (pathname) => {
  if (typeof pathname !== "string") return false;
  const check = (candidate) => {
    const twoSeg = candidate.match(TOKEN_PATH_TWO_SEG);
    if (
      twoSeg &&
      (twoSeg[2] !== REDACTED_SEGMENT || twoSeg[3] !== REDACTED_SEGMENT)
    ) {
      return true;
    }
    const shared = candidate.match(TOKEN_PATH_SHARED);
    if (shared && shared[2] !== REDACTED_SEGMENT) {
      return true;
    }
    return false;
  };
  if (check(decodeOnce(pathname))) return true;
  return (
    /%2f/i.test(pathname) && check(decodeOnce(pathname.replace(/%2f/gi, "_")))
  );
};

const redactTokenPathname = (pathname) => {
  if (!isUnredactedTokenPathname(pathname)) return null;
  const normalized = /%2f/i.test(pathname)
    ? decodeOnce(pathname.replace(/%2f/gi, "_"))
    : decodeOnce(pathname);
  const redacted = normalized
    .replace(TOKEN_PATH_TWO_SEG, `$1/${REDACTED_SEGMENT}/${REDACTED_SEGMENT}`)
    .replace(TOKEN_PATH_SHARED, `$1/${REDACTED_SEGMENT}`);
  return redacted === pathname ? null : redacted;
};

const hasTokenPathMarker = (value) => {
  const candidates = value.includes("%") ? [value, decodeOnce(value)] : [value];
  for (const text of candidates) {
    for (const [raw] of text.matchAll(/(?:https?:\/\/|\/)[^\s<>"']+/gi)) {
      let parsed;
      try {
        parsed = new URL(raw, BASE);
      } catch {
        if (isUnredactedTokenPathname(raw)) return true;
        continue;
      }
      if (isUnredactedTokenPathname(parsed.pathname)) return true;
      for (const paramValue of parsed.searchParams.values()) {
        if (isUnredactedTokenPathname(paramValue)) return true;
        try {
          if (isUnredactedTokenPathname(new URL(paramValue, BASE).pathname)) {
            return true;
          }
        } catch {
          // Ignore non-URL parameter values.
        }
      }
      if (parsed.hash && isUnredactedTokenPathname(parsed.hash.slice(1))) {
        return true;
      }
    }
  }
  return false;
};

const isFragmentSecretKey = (key, baseCheck) =>
  baseCheck(key) || key.toLowerCase() === "k";

// Removes only the secret parameters from a URL fragment (keeping non-secret
// fragment parameters), returning { hash, changed }. When no parameters remain,
// hash becomes "".
function scrubFragmentParams(rawHash, isRemoved) {
  if (!rawHash || rawHash.length <= 1) return { hash: rawHash, changed: false };
  const body = rawHash.slice(1);
  // Hash routes ("#/path?query") are not simple key=value parameter lists.
  if (body.startsWith("/") || body.startsWith("!/")) {
    const fragment = new URL(BASE + "?" + body).searchParams;
    if (
      Array.from(fragment.keys()).some((key) =>
        isFragmentSecretKey(key, isRemoved),
      )
    ) {
      return { hash: "", changed: true };
    }
    return { hash: rawHash, changed: false };
  }
  if (!body.includes("=")) return { hash: rawHash, changed: false };
  const params = new URLSearchParams(body);
  const kept = new URLSearchParams();
  let changed = false;
  for (const [key, val] of params) {
    if (isFragmentSecretKey(key, isRemoved)) {
      changed = true;
      continue;
    }
    kept.append(key, val);
  }
  if (!changed) return { hash: rawHash, changed: false };
  const next = kept.toString();
  return { hash: next ? `#${next}` : "", changed: true };
}

// Removes capability and callback parameters (the first step of
// scrubProtocolUrl below).
function scrubSignInUrl(value) {
  if (typeof value !== "string") return value;
  const marker =
    hasCapabilityMarker(value) ||
    hasCallbackMarker(value) ||
    hasTokenPathMarker(value);
  const match = value.match(URL_VALUE);
  if (!match) return marker ? FILTERED : value;
  if (value.length > 32768) return FILTERED;
  const prefix = match[1] ? `${match[1]} ` : "";
  const raw = match[2];
  let parsed;
  try {
    parsed = new URL(raw, BASE);
  } catch {
    return marker ? FILTERED : value;
  }
  let pathname;
  try {
    pathname = decodeURIComponent(parsed.pathname);
  } catch {
    // A malformed path cannot be classified; replace the whole field when it
    // carries callback parameters.
    return marker ||
      Array.from(parsed.searchParams.keys()).some((key) =>
        CALLBACK_KEYS.has(key.toLowerCase()),
      )
      ? FILTERED
      : value;
  }
  const callback = isCallbackPath(pathname);
  const secretKey = (key) =>
    CAPABILITY_KEYS.has(key.toLowerCase()) ||
    isFileSearchKey(key) ||
    isOneTimeKey(key) ||
    (callback && CALLBACK_KEYS.has(key.toLowerCase()));
  let changed = false;
  let outputPathname = parsed.pathname;
  const redactedPathname = redactTokenPathname(parsed.pathname);
  if (redactedPathname !== null) {
    outputPathname = redactedPathname;
    changed = true;
  }
  const kept = new URLSearchParams();
  for (const [key, paramVal] of parsed.searchParams) {
    if (secretKey(key)) {
      changed = true;
      continue;
    }
    // Unencoded nested URL carrying a storage signature parameter (e.g.
    // ?url=https://files.example/doc?sig=...) — strip only the signature
    // parameter from the nested URL while keeping the outer URL intact.
    if (
      /^https?:\/\//i.test(paramVal) &&
      /[?#&]/.test(paramVal) &&
      !MARKER.test(paramVal) &&
      !hasTokenPathMarker(paramVal)
    ) {
      const cleanedNested = withoutPageParams(paramVal, 1);
      if (cleanedNested !== paramVal) {
        kept.append(key, cleanedNested);
        changed = true;
        continue;
      }
    }
    kept.append(key, paramVal);
  }
  if (changed) {
    parsed.search = kept.toString();
  }
  const scrubbedFragment = scrubFragmentParams(parsed.hash, secretKey);
  if (scrubbedFragment.changed) {
    parsed.hash = scrubbedFragment.hash;
    changed = true;
  }
  if (!changed) return marker ? FILTERED : value;
  const result =
    /^https?:\/\//i.test(raw) || raw.startsWith("//")
      ? `${parsed.origin}${outputPathname}${parsed.search}${parsed.hash}`
      : outputPathname + parsed.search + parsed.hash;
  // A removed key or token path can still appear inside another parameter's
  // value or a fragment route; replace the whole field in that case.
  if (hasCapabilityMarker(result) || hasTokenPathMarker(result)) {
    return FILTERED;
  }
  return prefix + result;
}

// Names that hold a one-time value only on the page that receives them
// (PAGE_PARAMS in analytics-url.js), such as request_id, code and state on
// the MCP authorization routes, access, refresh and code on /sos, and code and
// state on connector callbacks and the GitHub install return. The same
// names on other pages are kept. Sign-in callbacks keep their own path rule
// (isCallbackPath and CALLBACK_KEYS above); `callback` adds the other names
// of their entry.
const SSO_CALLBACK_ID = "sso-callback";
const SSO_CALLBACK_PARAMS =
  PAGE_PARAMS.find(({ id }) => id === SSO_CALLBACK_ID)?.params ?? [];
const isInviteAcceptApiPath = (pathname) => {
  if (typeof pathname !== "string") return false;
  let decoded = pathname;
  try {
    decoded = decodeURIComponent(pathname);
  } catch {
    decoded = decodeOnce(pathname);
  }
  const segments = decoded.toLowerCase().split("/").filter(Boolean);
  return (
    segments.length >= 4 &&
    segments[segments.length - 4] === "accounts" &&
    segments[segments.length - 3] === "organization" &&
    segments[segments.length - 2] === "invite" &&
    segments[segments.length - 1] === "accept"
  );
};

const pageKeys = (pathname, callback) =>
  new Set([
    ...pageParamEntries(pathname)
      .filter(({ id }) => id !== SSO_CALLBACK_ID)
      .flatMap(({ params }) => params),
    ...(callback ? SSO_CALLBACK_PARAMS : []),
    ...(isInviteAcceptApiPath(pathname) ? ["token"] : []),
  ]);

// `url` (a URL or path) without its page's own names (pageKeys) and the
// names removed on every page (CAPABILITY_KEYS and isOneTimeKey) in the
// query, without a fragment that holds one, and with each URL in a
// parameter value (nestedUrl, such as a sign-in returnTo, also when encoded
// twice) cleaned the same way, down to MAX_DEPTH levels as analytics-url.js
// cleans them; a URL value deeper than that is removed. `url` itself when
// nothing changes.
function withoutPageParams(url, depth) {
  let parsed;
  try {
    parsed = new URL(url, BASE);
  } catch {
    return url;
  }
  let callback;
  try {
    callback = isCallbackPath(decodeURIComponent(parsed.pathname));
  } catch {
    // A malformed path cannot be classified; its callback names go too.
    callback = true;
  }
  const names = pageKeys(parsed.pathname, callback);
  const isRemoved = (name) =>
    names.has(name.toLowerCase()) ||
    CAPABILITY_KEYS.has(name.toLowerCase()) ||
    isOneTimeKey(name);
  const kept = new URLSearchParams();
  let changed = false;
  for (const [name, value] of parsed.searchParams) {
    const nested = nestedUrl(value);
    if (isRemoved(name) || (nested && depth >= MAX_DEPTH)) {
      changed = true;
      continue;
    }
    const cleaned = nested && withoutPageParams(nested.url, depth + 1);
    if (!nested || cleaned === nested.url) {
      kept.append(name, value);
      continue;
    }
    changed = true;
    kept.append(
      name,
      nested.encodedAgain ? encodeURIComponent(cleaned) : cleaned,
    );
  }
  const scrubbedFragment = scrubFragmentParams(parsed.hash, isRemoved);
  if (scrubbedFragment.changed) {
    parsed.hash = scrubbedFragment.hash;
    changed = true;
  }
  if (!changed) return url;
  parsed.search = kept.toString();
  return /^https?:\/\//i.test(url) || url.startsWith("//")
    ? parsed.href
    : parsed.pathname + parsed.search + parsed.hash;
}

// A URL field without the names withoutPageParams removes. In error text, a
// URL with one replaces the whole text, as callback names do.
function scrubPageParams(value) {
  const match = value.match(URL_VALUE);
  if (!match) {
    for (const [raw] of value.matchAll(URL_IN_TEXT)) {
      if (withoutPageParams(raw, 0) !== raw) return FILTERED;
    }
    return value;
  }
  const cleaned = withoutPageParams(match[2], 0);
  if (cleaned === match[2]) return value;
  return (match[1] ? `${match[1]} ` : "") + cleaned;
}

// Some addresses carry a one-time code or name a person outside those
// parameters. In a URL field, and in any text that holds an address (an
// error message), scrubProtocolUrl also replaces:
// - the code segments of a token route (TOKEN_ROUTES) with "[redacted]";
// - a user name and password before a host ("https://name:pw@host");
// - the text of a search parameter (?search=...), in the query or fragment.
// An address percent-encoded once or twice inside another URL's parameter
// (a sign-in returnTo) is matched in that encoding. The rest of the text is
// kept as it is. Each pattern reads each part of the text a bounded number
// of times, and the patterns ignore letter case.

// "/" at each encoding level: as written (0), and percent-encoded once (1)
// or twice (2), as in a path inside another URL's parameter.
const SEPARATORS = ["/", "%2f", "%252f"];
const SEPARATOR = "(?:/|%(?:25)?2f)";
// Characters that end a path segment in text: /, ?, #, &, white space, a
// quote, an angle bracket, a backslash or a backtick.
const SEGMENT_END = "/?#&\\s\"'<>\\\\\\x60";
// One path parameter at an encoding level. As written, it runs to the next
// "/" or a character above, and an encoded character stays inside it, as the
// router reads it ("/auth/jwt/verify/a%2Fb/..." has the parameter "a%2Fb").
// Encoded, it also ends at an encoded /, ?, # or & of its own level or an
// outer one (where the parameter holding the address ends).
const segmentAt = (level) =>
  level
    ? `(?:(?!%(?:25){0,${level - 1}}(?:2f|3f|23|26))[^${SEGMENT_END}])+`
    : `[^${SEGMENT_END}]+`;
// Where a path starts: the start of the text, after "//" and a host (also
// encoded), or after a character that ends a word, a name or a value in
// text, a query or a fragment (also encoded). A relative path ("./shared/",
// "../shared/", as in a module name) does not start one.
const PATH_START = [
  "^",
  `${SEPARATOR}{2}(?:(?!%(?:25)?2f)[^${SEGMENT_END}])*`,
  "[\\s\"'<>(\\[,;=?&#]",
  "%(?:25)?(?:3d|3f|26|23)",
].join("|");

// One character of a route word: as written, or percent-encoded once or
// twice in either letter case (the router decodes "/%73hared/x").
const routeCharacter = (character) => {
  const codes = new Set(
    [character.toLowerCase(), character.toUpperCase()].map((form) =>
      form.charCodeAt(0).toString(16),
    ),
  );
  const encoded = `%(?:25)?(?:${[...codes].join("|")})`;
  return `(?:${escapeText(character)}|${encoded})`;
};
const routeText = (text) => Array.from(text, routeCharacter).join("");

// The same placeholder as the sign-in step above (REDACTED_SEGMENT), so a
// path it already replaced reads as replaced.
const UID = REDACTED_SEGMENT;
const TOKEN = REDACTED_SEGMENT;
// The API routes whose path holds a one-time code: those the token pages
// call (src/utils/axios.js) and the account activation link. TOKEN_PATH
// below lists the first two for Replay.
const API_TOKEN_PATTERNS = [
  "/accounts/accept-invitation/:uid/:token",
  "/accounts/password-reset-confirm/:uid/:token",
  "/accounts/activate/:uid/:token",
  "/tracer/shared/:token",
  "/model-hub/review-links/:token",
];

// A route pattern (its words, then one or two parameters) as an expression
// and its replacement, one per encoding level. A route of one word
// (/shared/:token) is matched only where a path starts, so the same word
// deeper in another path (a source file such as /src/pages/shared/x.js) is
// left alone; longer routes are matched after any path prefix, as the app
// and the API can be served under one. A link cut off after its first
// parameter has that one replaced.
const tokenRoutes = (pattern) => {
  const segments = pattern.split("/").filter(Boolean);
  const words = segments
    .filter((segment) => !segment.startsWith(":"))
    .map(routeText);
  const params = segments
    .filter((segment) => segment.startsWith(":"))
    .map((segment) => (/^:uu?id$/.test(segment) ? UID : TOKEN));
  const start = words.length > 1 ? "" : `(?:${PATH_START})`;
  return SEPARATORS.map((separator, level) => {
    const segment = segmentAt(level);
    const head = `${start}${separator}${words.join(separator)}${separator}`;
    const second = params.length > 1 ? `(?:(${separator})${segment})?` : "";
    return {
      pattern: new RegExp(`(${head})${segment}${second}`, "gi"),
      replace: (_match, kept, between) => {
        const hasSecond = params.length > 1 && between !== undefined;
        return kept + params[0] + (hasSecond ? between + params[1] : "");
      },
    };
  });
};

// The pages in TOKEN_PAGE_PATTERNS (analytics-url.js) and the API routes.
const TOKEN_PATTERNS = [...TOKEN_PAGE_PATTERNS, ...API_TOKEN_PATTERNS];
const TOKEN_ROUTES = TOKEN_PATTERNS.flatMap(tokenRoutes);

// A user name and password: from a scheme's "//" to the last "@" before the
// host ends. Also covers JSON-escaped "@", percent-encoded "@" after a scheme,
// and percent-encoded URLs (once or twice) inside parameter values.
const USER_INFO = /(^|[^a-z0-9+.-])([a-z][a-z0-9+.-]*:\/\/)[^\s/?#"'<>\\]*@/gi;
const USER_INFO_JSON_AT =
  /(^|[^a-z0-9+.-])([a-z][a-z0-9+.-]*:\/\/)[^\s/?#"'<>\\]*\\u0040/gi;
const USER_INFO_PERCENT_AT =
  /(^|[^a-z0-9+.-])([a-z][a-z0-9+.-]*:\/\/)(?:(?!%(?:2f|3f|23))[^\s/?#"'<>\\])*%40/gi;
const USER_INFO_ENCODED_1 =
  /(^|[^a-z0-9+.-])([a-z][a-z0-9+.-]*%3a%2f%2f)(?:(?!%(?:2f|3f|23|26))[^\s/?#&"'<>\\])*(?:%40|@)/gi;
const USER_INFO_ENCODED_2 =
  /(^|[^a-z0-9+.-])([a-z][a-z0-9+.-]*%253a%252f%252f)(?:(?!%25(?:2f|3f|23|26)|%(?:2f|3f|23|26))[^\s/?#&"'<>\\])*(?:%2540|%40|@)/gi;

// `?search=` and `?dataset=` as written, and encoded once or twice inside
// another URL's parameter (a sign-in returnTo). Their value ends where that
// level's parameter ends (an & or #, as written or at that level's encoding;
// an & inside the value is encoded one level deeper), or at white space, a
// double quote, an angle bracket, a backslash or a backtick.
const SEARCH_CHARACTER = '[^&#\\s"<>\\\\\\x60]';
const emptyValuePatterns = (paramName) => {
  const encodedName = routeText(paramName);
  return [0, 1, 2].map((level) => {
    const percent = level ? `%${"25".repeat(level - 1)}` : "";
    const start = level ? `${percent}(?:3f|26|23)` : "[?&#]";
    const equals = level ? `${percent}3d` : "=";
    const end = level ? `(?!%(?:25){0,${level - 1}}(?:26|23))` : "";
    return new RegExp(
      `(${start}${encodedName}${equals})(?:${end}${SEARCH_CHARACTER})*`,
      "gi",
    );
  });
};
const SEARCH_VALUES = emptyValuePatterns("search");
const DATASET_VALUES = emptyValuePatterns("dataset");

// Leftover `sig=` or `#k=` in `\u`-escaped or percent-encoded nested URLs
// (e.g. `\u003fsig\u003d...`, `\u0023k\u003d...`, `%23k%3D...`).
const UNICODE_ESCAPED_SIG =
  /((?:\\u003f|\\u0026|%5cu003f|%5cu0026))(?:sig|signature)(?:=|\\u003d|%5cu003d)(?:(?!\\u0026|\\u0023|%5cu0026|%5cu0023)[^&#\s"'<>\\])*/gi;
const FRAGMENT_K_LEFTOVER =
  /(?:#|%23|%2523|\\u0023|%5cu0023)k(?:=|%3d|%253d|\\u003d|%5cu003d)(?:(?!\\u0026|%5cu0026|%(?:25)?26)[^&#\s"'<>\\])*/gi;

// Decode numeric HTML character references (decimal `&#63` / `&#63;` and
// hexadecimal `&#x3f` / `&#x3f;`), including forms without a trailing `;`,
// for printable ASCII characters so obfuscated URL delimiters (`?`, `&`, `/`,
// `#`, `=`, `@`, `%`) are normalized before URL/token reduction.
const NUMERIC_HTML_ENTITY = /&#(?:x([0-9a-f]+)|(\d+));?/gi;

function decodeNumericHtmlEntities(value) {
  if (typeof value !== "string" || !value.includes("&#")) return value;
  return value.replace(NUMERIC_HTML_ENTITY, (match, hex, dec) => {
    const code = hex ? parseInt(hex, 16) : parseInt(dec, 10);
    if (!Number.isFinite(code) || code < 0x20 || code > 0x7e) return match;
    return String.fromCharCode(code);
  });
}

// A `data:` URL (including media type parameters with optional whitespace
// such as `; charset=utf-8` or `; base64`) can carry inline user payloads in
// span descriptions, breadcrumbs, or error text. Replace the full `data:` URL
// with FILTERED while preserving any leading HTTP method or surrounding text.
const DATA_URL_IN_TEXT =
  /\bdata:(?:[a-z0-9!#$&^_.+-]+\/[a-z0-9!#$&^_.+-]+)?(?:\s*;\s*[a-z0-9!#$&^_.+-]+(?:=[^\s,;'"`()]*)?)*\s*,[^\s"'`]*/gi;

const scrubAddressParts = (text) => {
  let result = text
    .replace(DATA_URL_IN_TEXT, FILTERED)
    .replace(USER_INFO, "$1$2")
    .replace(USER_INFO_JSON_AT, "$1$2")
    .replace(USER_INFO_PERCENT_AT, "$1$2")
    .replace(USER_INFO_ENCODED_1, "$1$2")
    .replace(USER_INFO_ENCODED_2, "$1$2");
  for (const { pattern, replace } of TOKEN_ROUTES) {
    result = result.replace(pattern, replace);
  }
  for (const pattern of SEARCH_VALUES) result = result.replace(pattern, "$1");
  for (const pattern of DATASET_VALUES) result = result.replace(pattern, "$1");
  result = result
    .replace(UNICODE_ESCAPED_SIG, "")
    .replace(FRAGMENT_K_LEFTOVER, "");
  return result;
};

/**
 * Returns `value` as error reports record it: capability parameters,
 * callback parameters on callback paths and each page's own names removed
 * (or the whole value replaced when one cannot be removed), then token path
 * codes, a user name and password, and search text replaced. One-time values
 * are not recorded. A value that is not a string is returned unchanged.
 */
export function scrubProtocolUrl(value) {
  if (typeof value !== "string") return value;
  const normalized = value.includes("&#")
    ? decodeNumericHtmlEntities(value)
    : value;
  const result = scrubSignInUrl(normalized);
  if (typeof result !== "string" || result === FILTERED) return result;
  return scrubAddressParts(scrubPageParams(result));
}

// Invitation and reset URLs can include a deployment prefix. The public
// shared-resource viewer and the outside review page also use a path segment as
// a bearer credential.
const TOKEN_PATH =
  /(?:\/(?:auth\/jwt\/(?:invitation\/(?:accept|set-password)|verify)|accounts\/(?:accept-invitation|password-reset-confirm))\/[^/]+\/[^/]+|\/auth\/jwt\/invitation\/accept-existing\/[^/]+|^\/(?:shared|review)\/[^/]+)(?:\/|$)/i;

function isTokenReplayPath(pathname) {
  if (typeof pathname !== "string") return false;
  if (TOKEN_PATH.test(decodeOnce(pathname))) return true;
  // The router also accepts an encoded slash inside a single path parameter.
  return (
    /%2f/i.test(pathname) &&
    TOKEN_PATH.test(decodeOnce(pathname.replace(/%2f/gi, "_")))
  );
}

function replayUrlPathname(value) {
  if (typeof value !== "string") return null;
  // Performance span descriptions may include the request method before the URL.
  const raw = value.replace(
    /^(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+/i,
    "",
  );
  try {
    return new URL(raw, BASE).pathname;
  } catch {
    return null;
  }
}

function isBlockedReplayUrl(value) {
  const pathname = replayUrlPathname(value);
  return (
    pathname !== null &&
    (isMandatoryReplayBlockedPath(pathname) || isTokenReplayPath(pathname))
  );
}

// Recording frames need not carry their page URL. Only a new document can
// establish that no frame in a segment came from a token-bearing page.
let visitedTokenPath = false;

export function noteSentryReplayPath(pathname) {
  if (!visitedTokenPath && isTokenReplayPath(pathname)) visitedTokenPath = true;
}

// PostHog replay also stays off for the rest of a page load that showed one.
export function hasVisitedTokenReplayPath() {
  return visitedTokenPath;
}

// Fields that hold only a query ("?a=1", or "a=1") or a fragment, such as
// http.query on a request span.
const QUERY_FIELDS = [
  "http.query",
  "http.fragment",
  "url.query",
  "url.fragment",
  "query_string",
];
// Sentry can record a request's query apart from its URL: as text in
// url.query, http.query or query_string, or as [key, value] pairs or a
// dictionary in query_string or http.query_params. A query with the file-text
// search is dropped whole rather than cleaned.
const FILE_SEARCH_QUERY_FIELDS = [
  "url.query",
  "http.query",
  "query_string",
  "http.query_params",
];

// Text is read the way error text is, one decoding level deep, so the search
// counts even inside another parameter's value.
function queryHasFileSearch(query) {
  if (typeof query === "string") return hasFileSearchMarker(`?${query}`);
  let names = [];
  if (Array.isArray(query)) {
    names = query.map((entry) => entry?.[0]);
  } else if (query && typeof query === "object") {
    names = Object.keys(query);
  }
  return names.some(isFileSearchKey);
}

// The request URL fields a query field belongs with.
const REQUEST_URLS = ["url", "http.url", "url.full"];

// The path of the request URL in a span's or breadcrumb's fields; "/"
// without one.
const requestPath = (data) => {
  const key = REQUEST_URLS.find((name) => typeof data[name] === "string");
  return (key && replayUrlPathname(data[key])) || "/";
};

// Narrow reduction for a query/fragment attribute when whole-URL scrubbing
// would otherwise drop the entire attribute because of an encoded nested URL.
// Removes only the sensitive parameters/nested parts and keeps non-sensitive
// parameters intact; falls back to FILTERED if a secret marker still survives.
function narrowScrubQueryField(value, path) {
  const isFragment = value.startsWith("#");
  const hasPrefix = /^[?#]/.test(value);
  const body = hasPrefix ? value.slice(1) : value;
  if (!body || !body.includes("=")) return FILTERED;
  let callback = false;
  try {
    callback = isCallbackPath(decodeURIComponent(path));
  } catch {
    callback = true;
  }
  const names = pageKeys(path, callback);
  const isRemoved = (name) =>
    names.has(name.toLowerCase()) ||
    CAPABILITY_KEYS.has(name.toLowerCase()) ||
    isOneTimeKey(name) ||
    (isFragment && name.toLowerCase() === "k");
  const params = new URLSearchParams(body);
  const kept = new URLSearchParams();
  for (const [name, paramVal] of params) {
    if (isRemoved(name)) continue;
    const lower = name.toLowerCase();
    if (lower === "search" || lower === "dataset") {
      kept.append(name, "");
      continue;
    }
    const nested = nestedUrl(paramVal);
    if (nested) {
      const cleaned = scrubProtocolUrl(nested.url);
      if (cleaned !== FILTERED) {
        kept.append(
          name,
          nested.encodedAgain ? encodeURIComponent(cleaned) : cleaned,
        );
      }
      continue;
    }
    const scrubbedVal = scrubAddressParts(paramVal);
    if (!hasCapabilityMarker(scrubbedVal) && !hasTokenPathMarker(scrubbedVal)) {
      kept.append(name, scrubbedVal);
    }
  }
  const next = kept.toString();
  if (hasCapabilityMarker(next) || hasTokenPathMarker(next)) return FILTERED;
  if (!next) return "";
  return hasPrefix ? `${value[0]}${next}` : next;
}

// A query or fragment field, cleaned as the query or fragment of `path`, so
// that page's own names go too.
function scrubQueryField(value, path) {
  if (typeof value !== "string" || !value) return value;
  const query = /^[?#]/.test(value) ? value : `?${value}`;
  const result = scrubProtocolUrl(path + query);
  if (result === FILTERED) return narrowScrubQueryField(value, path);
  if (result === path + query) return value;
  const start = result.search(/[?#]/);
  const rest = start < 0 ? "" : result.slice(start);
  return query === value ? rest : rest.replace(/^\?/, "");
}

function scrubHeaders(headers) {
  if (!headers || typeof headers !== "object" || Array.isArray(headers)) {
    return headers;
  }
  const result = urlsIn(headers);
  for (const key of Object.keys(result)) {
    const lower = key.toLowerCase();
    if (
      (lower === "location" || lower === "referer" || lower === "referrer") &&
      typeof result[key] === "string"
    ) {
      result[key] = scrubProtocolUrl(result[key]);
    }
  }
  return result;
}

function urlsIn(data) {
  if (!data || typeof data !== "object" || Array.isArray(data)) return data;
  const result = { ...data };
  // A query recorded beside a URL with the file-text search holds the same
  // search, so it is dropped with it.
  const fileSearchUrl = URL_FIELDS.some((key) =>
    hasFileSearchMarker(result[key]),
  );
  for (const key of URL_FIELDS) {
    if (key in result) result[key] = scrubProtocolUrl(result[key]);
  }
  for (const key of FILE_SEARCH_QUERY_FIELDS) {
    if (key in result && (fileSearchUrl || queryHasFileSearch(result[key]))) {
      delete result[key];
    }
  }
  for (const key of Object.keys(result)) {
    if (isFileSearchKey(key)) delete result[key];
  }
  if (QUERY_FIELDS.some((key) => key in result)) {
    const path = requestPath(data);
    for (const key of QUERY_FIELDS) {
      if (key in result) result[key] = scrubQueryField(result[key], path);
    }
  }
  if (
    result.headers &&
    typeof result.headers === "object" &&
    !Array.isArray(result.headers)
  ) {
    result.headers = scrubHeaders(result.headers);
  }
  return result;
}

// An event's request: its URL fields and its headers (Referer is the page a
// full page load came from, Location is a redirect target).
function requestUrls(request) {
  return urlsIn(request);
}

export function scrubSamlBreadcrumb(breadcrumb) {
  if (!breadcrumb || typeof breadcrumb !== "object") return breadcrumb;
  const safe = { ...breadcrumb, data: urlsIn(breadcrumb.data) };
  // Console and network breadcrumbs can name a request URL in their message.
  if (typeof safe.message === "string") {
    safe.message = scrubProtocolUrl(safe.message);
  }
  return safe;
}

// A span's data or attributes: its URL fields, and `transaction`, where web
// vital and interaction spans name their page.
function spanFields(fields) {
  const result = urlsIn(fields);
  if (typeof result?.transaction !== "string") return result;
  return { ...result, transaction: scrubProtocolUrl(result.transaction) };
}

export function scrubSamlSpan(span) {
  if (!span || typeof span !== "object") return span;
  return {
    ...span,
    ...(typeof span.description === "string"
      ? { description: scrubProtocolUrl(span.description) }
      : {}),
    ...(span.data ? { data: spanFields(span.data) } : {}),
    ...(span.attributes ? { attributes: spanFields(span.attributes) } : {}),
  };
}

const isPlainObject = (value) => {
  const prototype = Object.getPrototypeOf(value);
  return prototype === Object.prototype || prototype === null;
};

// An event's extra data, which can name the page (such as a slow lazy import
// reporting location.pathname): every string in it, in plain objects and
// arrays down to MAX_DEPTH levels, cleaned as a URL field or error text is.
// Other values are kept as they are.
function extraStrings(value, depth) {
  if (typeof value === "string") return scrubProtocolUrl(value);
  if (!value || typeof value !== "object" || depth >= MAX_DEPTH) return value;
  if (Array.isArray(value)) {
    return value.map((item) => extraStrings(item, depth + 1));
  }
  if (!isPlainObject(value)) return value;
  return Object.fromEntries(
    Object.entries(value).map(([key, item]) => [
      key,
      extraStrings(item, depth + 1),
    ]),
  );
}

function scrubExceptionFrame(frame) {
  if (!frame || typeof frame !== "object") return frame;
  const next = { ...frame };
  if (typeof next.filename === "string") {
    next.filename = scrubProtocolUrl(next.filename);
  }
  if (typeof next.abs_path === "string") {
    next.abs_path = scrubProtocolUrl(next.abs_path);
  }
  return next;
}

export function scrubSamlTelemetryEvent(event) {
  if (!event || typeof event !== "object") return event;
  // rrweb Meta frames bypass beforeAddRecordingEvent. Drop the whole segment
  // before projecting URLs: Replay 9.28.1 index.js:8103–8110 skips the send on null.
  if (event.type === "replay_event") {
    // A flush can also observe the URL before the router commits it.
    noteSentryReplayPath(globalThis.window?.location?.pathname);
    if (visitedTokenPath) return null;
    // Replay can observe a visit the router missed. Only visited URLs count,
    // not a request or referrer pointing at a token-bearing page.
    let blockedHistory = false;
    if (Array.isArray(event.urls)) {
      for (const url of event.urls) {
        const pathname = replayUrlPathname(url);
        noteSentryReplayPath(pathname);
        if (visitedTokenPath) return null;
        if (isMandatoryReplayBlockedPath(pathname)) blockedHistory = true;
      }
    }
    // Non-token auth pages use these URL checks and default input masking;
    // mixed segments without an auth URL rely on the Sentry project setting.
    if (
      blockedHistory ||
      isBlockedReplayUrl(event.request?.url) ||
      isBlockedReplayUrl(event.request?.headers?.Referer)
    ) {
      return null;
    }
  }
  return {
    ...event,
    ...(event.request ? { request: requestUrls(event.request) } : {}),
    ...(event.extra ? { extra: extraStrings(event.extra, 0) } : {}),
    ...(typeof event.message === "string"
      ? { message: scrubProtocolUrl(event.message) }
      : {}),
    ...(event.logentry
      ? {
          logentry: {
            ...event.logentry,
            ...(typeof event.logentry.message === "string"
              ? { message: scrubProtocolUrl(event.logentry.message) }
              : {}),
            ...(typeof event.logentry.formatted === "string"
              ? { formatted: scrubProtocolUrl(event.logentry.formatted) }
              : {}),
            // Parameterized captureMessage keeps the template in message and
            // the interpolated values, such as a URL, in params.
            ...(Array.isArray(event.logentry.params)
              ? { params: event.logentry.params.map(scrubProtocolUrl) }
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
              value: scrubProtocolUrl(value.value),
              ...(Array.isArray(value?.stacktrace?.frames)
                ? {
                    stacktrace: {
                      ...value.stacktrace,
                      frames: value.stacktrace.frames.map(scrubExceptionFrame),
                    },
                  }
                : {}),
            })),
          },
        }
      : {}),
    ...(typeof event.transaction === "string"
      ? { transaction: scrubProtocolUrl(event.transaction) }
      : {}),
    ...(Array.isArray(event.breadcrumbs)
      ? { breadcrumbs: event.breadcrumbs.map(scrubSamlBreadcrumb) }
      : {}),
    ...(Array.isArray(event.spans)
      ? { spans: event.spans.map(scrubSamlSpan) }
      : {}),
    ...(Array.isArray(event.urls)
      ? { urls: event.urls.map(scrubProtocolUrl) }
      : {}),
    ...(event.contexts
      ? {
          contexts: Object.fromEntries(
            Object.entries(event.contexts).map(([key, value]) => [
              key,
              scrubSamlSpan(urlsIn(value)),
            ]),
          ),
        }
      : {}),
  };
}

export function scrubSamlEnvelopeHeaders(headers) {
  if (typeof headers?.trace?.transaction !== "string") return headers;
  const transaction = scrubProtocolUrl(headers.trace.transaction);
  if (transaction === headers.trace.transaction) return headers;
  // DSC can be cached/shared with other spans. Project this outgoing header
  // without changing the SDK's source object or unrelated sampling metadata.
  return { ...headers, trace: { ...headers.trace, transaction } };
}

export function samlUrlPrivacyIntegration() {
  noteSentryReplayPath(globalThis.window?.location?.pathname);
  return {
    name: "SamlUrlPrivacy",
    setup(client) {
      // Standalone span DSC is built before beforeSendSpan. The public hook
      // runs synchronously before transport serialization for every envelope.
      client.on("beforeEnvelope", (envelope) => {
        envelope[0] = scrubSamlEnvelopeHeaders(envelope[0]);
      });
    },
    // Replay 9.28.1 index.js:8091–8104 sends urls through prepareReplayEvent;
    // it runs event processors (8026–8039), not beforeSend.
    processEvent: scrubSamlTelemetryEvent,
  };
}

const REPLAY_URL_FIELDS = [
  ...URL_FIELDS,
  "description",
  "route",
  "src",
  "action",
];
const CONSOLE_STRING_LIMIT = 4096;
// Console formatting can join URLs without whitespace. Stop at list/query
// delimiters or a new scheme rather than parsing the list as a single URL.
// Keep `[` and `]` inside path filenames so a bracketed filename does not
// truncate the URL match early.
const CONSOLE_URL =
  /(?:https?:\/\/|\/)(?:(?!https?:\/\/)[^\s"'<>`,;|(){}?#&=])*/gi;

function shouldDropConsoleString(value) {
  if (typeof value !== "string") return false;
  if (value.length > CONSOLE_STRING_LIMIT) return true;
  const normalized = value.includes("&#")
    ? decodeNumericHtmlEntities(value)
    : value;
  if (isBlockedReplayUrl(normalized)) return true;
  let candidates = 0;
  for (const [url] of normalized.matchAll(CONSOLE_URL)) {
    if (++candidates > 20 || isBlockedReplayUrl(url)) return true;
    // Without a delimiter a second root-relative path is ambiguous.
    if (/\/(?:auth(?:\/|$)|shared\/[^/])/i.test(decodeOnce(url))) return true;
  }
  return false;
}

function shouldDropConsoleArguments(args) {
  let remaining = 200;
  function visit(value, depth) {
    remaining--;
    if (typeof value === "string") return shouldDropConsoleString(value);
    if (!value || typeof value !== "object") return false;
    for (const key in value) {
      if (!Object.hasOwn(value, key)) continue;
      // Inspect one key per visited child, within the same traversal budget.
      if (
        depth === 0 ||
        remaining === 0 ||
        shouldDropConsoleString(key) ||
        visit(value[key], depth - 1)
      ) {
        return true;
      }
    }
    return false;
  }
  return visit(args, 4);
}

export function filterReplayRecordingEvent(event) {
  const data = event?.data;
  const payload = data?.payload;
  // In navigation.push spans, description is the destination and data.previous
  // is the source. Breadcrumbs can also carry URLs on clicked elements.
  const fields = [
    data,
    payload,
    payload?.data,
    payload?.attributes,
    payload?.data?.node?.attributes,
  ];
  const isConsole = payload?.category === "console";
  const blocked = isConsole ? shouldDropConsoleString : isBlockedReplayUrl;
  if (
    fields.some(
      (field) => field && REPLAY_URL_FIELDS.some((key) => blocked(field[key])),
    ) ||
    (isConsole &&
      (shouldDropConsoleString(payload.message) ||
        shouldDropConsoleArguments(payload.data?.arguments)))
  ) {
    return null;
  }
  return scrubSamlRecordingEvent(event);
}

export function scrubSamlRecordingEvent(event) {
  if (!event || typeof event !== "object") return event;
  // rrweb Meta has data.href; Sentry Custom events include navigation
  // breadcrumbs and performance spans in data.payload. Do not rewrite DOM
  // snapshots, mutation text, or arbitrary recorded application objects.
  if (event.type === 4) return { ...event, data: urlsIn(event.data) };
  if (event.type === 5 && event.data && typeof event.data === "object") {
    return {
      ...event,
      data: {
        ...event.data,
        payload: scrubSamlSpan(scrubSamlBreadcrumb(urlsIn(event.data.payload))),
      },
    };
  }
  return event;
}
