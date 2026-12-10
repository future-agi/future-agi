// Normalizes sign-in callback URLs and drops the Skills library's file-text
// search and search box text in the Sentry URL fields listed below, also when
// a library URL sits in another URL's parameter, such as the sign-in page's
// returnTo. Error and console text that names such a library URL is replaced
// with the filtered marker. Other strings and DOM content are not rewritten;
// normal diagnostics and the Replay text/media masking are unchanged.
const FILTERED = "[Filtered protocol URL]";
const CAPABILITY_KEYS = new Set([
  "saml_code",
  "oauth_code",
  "sso_token",
  "access_token",
  "refresh_token",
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
  /[?#&](?:saml_code|oauth_code|sso_token|access_token|refresh_token|samlresponse|samlrequest|relaystate)=/i;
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
// A library URL with the search box text named anywhere in the value counts
// too (hasLibrarySearchMarker below).
const hasCapabilityMarker = (value) =>
  hasMarker(MARKER, value) ||
  hasMarker(FILE_SEARCH_MARKER, value) ||
  hasLibrarySearchMarker(value);
const BASE = "https://protocol-url.invalid/";
const isCallbackPath = (pathname) =>
  pathname === "/saml2_auth" || pathname.includes("/saml2_auth/");
// `search` holds text typed into the Skills library's search box only on the
// library page and the library list API (behind any deployment path prefix).
// On every other path it is kept.
const LIBRARY_SEARCH_KEY = "search";
const isLibraryPath = (pathname) =>
  /\/(?:model-hub|dashboard)\/skills\/?$/.test(pathname);
// Whether a URL or path to the library carries `search` in its query or
// fragment. With `nested`, a URL with such a library URL as a parameter value
// counts too: a library link opened while signed out reaches the sign-in page
// as ?returnTo=%2Fdashboard%2Fskills%3Fsearch%3D... Nesting is read one level
// deep.
function hasLibrarySearch(value, nested) {
  if (typeof value !== "string" || !/[?#]/.test(value)) return false;
  let parsed;
  try {
    parsed = new URL(value, BASE);
  } catch {
    return false;
  }
  // A malformed escape in the outer path must not hide a nested library URL.
  let library;
  try {
    library = isLibraryPath(decodeURIComponent(parsed.pathname));
  } catch {
    library = isLibraryPath(parsed.pathname);
  }
  const params = [
    ...parsed.searchParams,
    ...new URLSearchParams(parsed.hash.slice(1)),
  ];
  return params.some(
    ([key, inner]) =>
      (library && key.toLowerCase() === LIBRARY_SEARCH_KEY) ||
      (nested && hasLibrarySearch(inner, false)),
  );
}
// Error and console text can name such a URL among other words. It is read
// as written and one decoding level deep, like the parameter names above.
const libraryUrlIn = (text) =>
  Array.from(text.matchAll(/(?:https?:\/\/|\/)[^\s<>"']+/gi)).some(([raw]) =>
    hasLibrarySearch(raw, true),
  );
const hasLibrarySearchMarker = (value) =>
  libraryUrlIn(value) ||
  (value.includes("%") && libraryUrlIn(decodeOnce(value)));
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
  const library = isLibraryPath(pathname);
  // On any path, a parameter whose value is a library URL with `search`, like
  // the sign-in page's returnTo, is dropped as a whole.
  const nestedSearch = new Set(
    Array.from(parsed.searchParams)
      .filter(([, inner]) => hasLibrarySearch(inner, false))
      .map(([key]) => key),
  );
  const secretKey = (key) =>
    CAPABILITY_KEYS.has(key.toLowerCase()) ||
    key.toLowerCase() === FILE_SEARCH_KEY ||
    (library && key.toLowerCase() === LIBRARY_SEARCH_KEY) ||
    nestedSearch.has(key) ||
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

// Sentry can record a request's query apart from its URL: as text in
// url.query, http.query or query_string, or as [key, value] pairs or a
// dictionary in query_string.
const QUERY_FIELDS = [
  "url.query",
  "http.query",
  "query_string",
  "http.query_params",
];

// Whether such a query holds the parameter `key` (lower case). Text is read
// the way error text is, one decoding level deep, so the key counts even
// inside another parameter's value.
function queryHasKey(query, key) {
  if (typeof query === "string") {
    return hasMarker(new RegExp(`[?#&]${key}=`, "i"), `?${query}`);
  }
  let names = [];
  if (Array.isArray(query)) {
    names = query.map((entry) => entry?.[0]);
  } else if (query && typeof query === "object") {
    names = Object.keys(query);
  }
  return names.some(
    (name) => typeof name === "string" && name.toLowerCase() === key,
  );
}

// Whether such a query holds a parameter whose value is a library URL with
// `search`, as the sign-in page's returnTo can.
function queryHasLibrarySearch(query) {
  let values = [];
  if (typeof query === "string") {
    values = Array.from(new URLSearchParams(query).values());
  } else if (Array.isArray(query)) {
    values = query.map((entry) => entry?.[1]);
  } else if (query && typeof query === "object") {
    values = Object.values(query);
  }
  return values.some((value) => hasLibrarySearch(value, false));
}

// Whether a URL field, with or without a leading HTTP method, points at the
// library page or the library list API.
function isLibraryUrl(value) {
  if (typeof value !== "string") return false;
  const raw = value.replace(
    /^(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+/i,
    "",
  );
  try {
    return isLibraryPath(decodeURIComponent(new URL(raw, BASE).pathname));
  } catch {
    return false;
  }
}

function urlsIn(data) {
  if (!data || typeof data !== "object" || Array.isArray(data)) return data;
  const result = { ...data };
  // Once a URL field loses a parameter, a query recorded beside that URL holds
  // the same parameter, so the query is dropped as well. Beside a library URL
  // a query that names `search` is dropped too, even when the URL has none,
  // and on any path so is a query holding a library URL with `search`.
  let urlScrubbed = false;
  let libraryUrl = false;
  for (const field of URL_FIELDS) {
    if (!(field in result)) continue;
    result[field] = scrubProtocolUrl(data[field]);
    if (result[field] !== data[field]) urlScrubbed = true;
    if (isLibraryUrl(data[field])) libraryUrl = true;
  }
  const dropQuery = (field) =>
    field in result &&
    (urlScrubbed ||
      queryHasKey(result[field], FILE_SEARCH_KEY) ||
      (libraryUrl && queryHasKey(result[field], LIBRARY_SEARCH_KEY)) ||
      queryHasLibrarySearch(result[field]));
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
  return {
    name: "SamlUrlPrivacy",
    setup(client) {
      // Standalone span DSC is built before beforeSendSpan. The public hook
      // runs synchronously before transport serialization for every envelope.
      client.on("beforeEnvelope", (envelope) => {
        envelope[0] = scrubSamlEnvelopeHeaders(envelope[0]);
      });
    },
    // Replay metadata does not use beforeSend/Transaction in SDK9.47. Its public
    // event-processor path still covers replay_event.urls before transport.
    processEvent: scrubSamlTelemetryEvent,
  };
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
