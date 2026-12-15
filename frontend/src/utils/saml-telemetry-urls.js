import { isMandatoryReplayBlockedPath } from "./sessionReplayPolicy";

// Normalizes sign-in callback URLs and drops the Skills library's file-text
// search in the Sentry URL fields listed below. It does not rewrite other
// strings or DOM content; normal diagnostics and the Replay text/media
// masking are unchanged.
const FILTERED = "[Filtered protocol URL]";
const CAPABILITY_KEYS = new Set([
  "saml_code",
  "oauth_code",
  "sso_token",
  "access_token",
  "refresh_token",
  "handoff",
  "samlresponse",
  "samlrequest",
  "relaystate",
]);
// The library's file-text search (useSkillsList contentSearch). The user types
// it and it can quote private file content, so like a capability parameter it
// is dropped on every path.
const FILE_SEARCH_KEY = "content_search";
const CALLBACK_KEYS = new Set(["c", "code", "state"]);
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
const MARKER =
  /[?#&](?:saml_code|oauth_code|sso_token|access_token|refresh_token|handoff|samlresponse|samlrequest|relaystate)=/i;
const FILE_SEARCH_MARKER = /[?#&]content_search=/i;
// Capability parameter names are recognized on any path. Error text can carry
// them percent-encoded (`?%73aml_code=`), so also scan one decoding level, the
// same level URLSearchParams applies to structured URL fields. Ordinary
// c/code/state handling stays limited to callback paths below.
const decodeOnce = (value) =>
  value.replace(/%[0-9a-f]{2}/gi, (escape) =>
    String.fromCharCode(parseInt(escape.slice(1), 16)),
  );
const hasMarker = (pattern, value) =>
  pattern.test(value) ||
  (value.includes("%") && pattern.test(decodeOnce(value)));
const hasCapabilityMarker = (value) =>
  hasMarker(MARKER, value) || hasMarker(FILE_SEARCH_MARKER, value);
const BASE = "https://protocol-url.invalid/";
const isCallbackPath = (pathname) =>
  pathname === "/saml2_auth" || pathname.includes("/saml2_auth/");
// Shared with the Sentry Replay route rule (sentry-replay-routes.js).
export const isSamlCallbackPath = isCallbackPath;
const hasCallbackMarker = (value) => {
  // Error diagnostics can contain a URL rather than be one. Classify its
  // decoded pathname, not the whole message/query, just as for URL fields.
  for (const [raw] of value.matchAll(/(?:https?:\/\/|\/)[^\s<>"']+/gi)) {
    let parsed;
    try {
      parsed = new URL(raw, BASE);
    } catch {
      const namespace = raw.indexOf("/saml2_auth/");
      if (
        namespace >= 0 &&
        /[?&](?:c|code|state)=/i.test(raw.slice(namespace))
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

export function scrubProtocolUrl(value) {
  if (typeof value !== "string") return value;
  const marker = hasCapabilityMarker(value) || hasCallbackMarker(value);
  const match = value.match(
    /^(?:(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+)?((?:https?:\/\/|\/|\?|#)[\s\S]*)$/i,
  );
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
    key.toLowerCase() === FILE_SEARCH_KEY ||
    (callback && CALLBACK_KEYS.has(key.toLowerCase()));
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
  if (!changed) return marker ? FILTERED : value;
  const result =
    /^https?:\/\//i.test(raw) || raw.startsWith("//")
      ? parsed.href
      : parsed.pathname + parsed.search + parsed.hash;
  // A removed key can still appear inside another parameter's value or a
  // fragment route; replace the whole field in that case.
  if (hasCapabilityMarker(result)) return FILTERED;
  return prefix + result;
}

// Invitation and reset URLs can include a deployment prefix. The public
// shared-resource viewer also uses a path segment as a bearer credential.
const TOKEN_PATH =
  /(?:\/(?:auth\/jwt\/(?:invitation\/(?:accept|set-password)|verify)|accounts\/(?:accept-invitation|password-reset-confirm))\/[^/]+\/[^/]+|^\/shared\/[^/]+)(?:\/|$)/i;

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

// Sentry can record a request's query apart from its URL: as text in
// url.query, http.query or query_string, or as [key, value] pairs or a
// dictionary in query_string.
const QUERY_FIELDS = [
  "url.query",
  "http.query",
  "query_string",
  "http.query_params",
];

// Text is read the way error text is, one decoding level deep, so the search
// counts even inside another parameter's value.
function queryHasFileSearch(query) {
  if (typeof query === "string") {
    return hasMarker(FILE_SEARCH_MARKER, `?${query}`);
  }
  let names = [];
  if (Array.isArray(query)) {
    names = query.map((entry) => entry?.[0]);
  } else if (query && typeof query === "object") {
    names = Object.keys(query);
  }
  return names.some(
    (name) =>
      typeof name === "string" && name.toLowerCase() === FILE_SEARCH_KEY,
  );
}

function urlsIn(data) {
  if (!data || typeof data !== "object" || Array.isArray(data)) return data;
  const result = { ...data };
  // Once a URL field loses a parameter, a query recorded beside that URL holds
  // the same parameter, so the query is dropped as well.
  let urlScrubbed = false;
  for (const field of URL_FIELDS) {
    if (!(field in result)) continue;
    result[field] = scrubProtocolUrl(data[field]);
    if (result[field] !== data[field]) urlScrubbed = true;
  }
  const dropQuery = (field) =>
    field in result && (urlScrubbed || queryHasFileSearch(result[field]));
  for (const field of QUERY_FIELDS.filter(dropQuery)) delete result[field];
  delete result[FILE_SEARCH_KEY];
  return result;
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

export function scrubSamlSpan(span) {
  if (!span || typeof span !== "object") return span;
  return {
    ...span,
    ...(typeof span.description === "string"
      ? { description: scrubProtocolUrl(span.description) }
      : {}),
    ...(span.data ? { data: urlsIn(span.data) } : {}),
    ...(span.attributes ? { attributes: urlsIn(span.attributes) } : {}),
  };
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
    ...(event.request ? { request: urlsIn(event.request) } : {}),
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
const CONSOLE_URL =
  /(?:https?:\/\/|\/)(?:(?!https?:\/\/)[^\s"'<>`,;|()[\]{}?#&=])*/gi;

function shouldDropConsoleString(value) {
  if (typeof value !== "string") return false;
  if (value.length > CONSOLE_STRING_LIMIT) return true;
  if (isBlockedReplayUrl(value)) return true;
  let candidates = 0;
  for (const [url] of value.matchAll(CONSOLE_URL)) {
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
