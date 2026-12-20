// Sentry privacy for Insights. Insights pages and their API calls carry report
// content (questions, topic and model names, split values) in URLs, element
// titles and labels. While an Insights page is open, and for every request to
// an Insights API, these hooks keep URL queries and element text out of
// Sentry. Telemetry from other pages is unchanged.
//
// Every scrubber returns an object, overwrites fields instead of deleting
// them, and on any error returns a copy with every string cut at its first
// "?" or "#".

import { isEmbedFramePath } from "src/sections/omega/embed/telemetry/guard";
import { isSamlCallbackPath } from "./saml-telemetry-urls";

const UNPARSED = "[unparsed]";
const MAX_DEPTH = 8;

// The Insights API namespaces: the same list as the backend's Insights paths
// (futureagi/tfc/telemetry/private_paths.py).
export const INSIGHTS_API_PREFIXES = Object.freeze([
  "/tracer/insights/",
  "/tracer/internal/insights/",
  "/tracer/instant-eval/",
  "/tracer/why/",
  "/tracer/topics/",
]);

// Routes that render Insights (routes/sections/dashboard.jsx): the hub and
// everything under it, and an Observe project's Insights and Ask tabs.
// ":name" stands for one path segment, "**" for any number of them.
export const INSIGHTS_PAGE_PATTERNS = Object.freeze([
  "/dashboard/insights/**",
  "/dashboard/topics/**",
  "/dashboard/observe/:observeId/insights/**",
  "/dashboard/observe/:observeId/ask/**",
]);

// Transaction names for Insights pages. A literal segment is listed before a
// parameter in the same place, so /dashboard/insights/ask is not a project.
const INSIGHTS_ROUTE_NAMES = [
  "/dashboard/topics",
  "/dashboard/topics/:observeId",
  "/dashboard/topics/:observeId/topic/:lens/:topicId",
  "/dashboard/topics/:observeId/changes",
  "/dashboard/topics/:observeId/changes/:explanationId",
  "/dashboard/insights",
  "/dashboard/insights/ask",
  "/dashboard/insights/reports",
  "/dashboard/insights/:observeId",
  "/dashboard/insights/:observeId/ask",
  "/dashboard/insights/:observeId/reports",
  "/dashboard/insights/:observeId/topics/:lens/:topicId",
  "/dashboard/observe/:observeId/insights",
  "/dashboard/observe/:observeId/ask",
];

// Replay records an element with this attribute as an empty box of the same
// size, and nothing inside it. The selector is also in Replay's block option.
export const INSIGHTS_REPLAY_BLOCK_PROPS = Object.freeze({
  "data-sentry-block": "",
});
export const INSIGHTS_REPLAY_BLOCK_SELECTOR = "[data-sentry-block]";

// Fields that hold a URL in Sentry breadcrumbs, events, spans and Replay
// frames.
const URL_KEYS = new Set([
  "url",
  "href",
  "from",
  "to",
  "previous",
  "referrer",
  "referer",
  "Referer",
  "location",
  "Location",
  "http.response.header.location",
  "http.url",
  "url.full",
  "url.original",
  "http.target",
  "http.referrer",
  "document.referrer",
  "performance.entry.name",
  "browser.script.invoker",
  "code.filepath",
  "lcp.url",
]);
// Fields that hold only a query or a fragment.
const QUERY_KEYS = new Set([
  "http.query",
  "http.fragment",
  "url.query",
  "url.fragment",
  "query_string",
]);
// Span attributes that name an element by its selector.
const isSelectorKey = (key) =>
  key === "lcp.element" || /^cls\.source\.\d+$/.test(key);

const isObject = (value) =>
  Boolean(value) && typeof value === "object" && !Array.isArray(value);

function cutAtQuery(value) {
  const cut = value.search(/[?#]/);
  return cut < 0 ? value : value.slice(0, cut);
}

/**
 * The value up to its first "?" or "#", by string, so a URL that does not
 * parse is cut too. Anything that is not a string becomes a placeholder.
 */
export function stripQuery(value) {
  if (typeof value !== "string") return UNPARSED;
  return cutAtQuery(value);
}

function decodeSegment(segment) {
  try {
    return decodeURIComponent(segment);
  } catch {
    return segment;
  }
}

// The decoded, lowercased path segments of a page path, a full URL, a
// location, or a span description such as "GET https://host/path?query".
function pathSegments(value) {
  const raw = typeof value === "string" ? value : value?.pathname;
  if (typeof raw !== "string") return [];
  let path = cutAtQuery(raw).trim();
  const space = path.lastIndexOf(" ");
  if (space >= 0) path = path.slice(space + 1);
  path = path.replace(/^(?:[a-z][a-z0-9+.-]*:)?\/\/[^/]*/i, "");
  return path
    .split("/")
    .filter(Boolean)
    .map((segment) => decodeSegment(segment).toLowerCase());
}

const splitPattern = (pattern) => pattern.split("/").filter(Boolean);

const partsMatch = (parts, segments, offset = 0) =>
  parts.every((part, index) =>
    part.startsWith(":")
      ? Boolean(segments[offset + index])
      : part === segments[offset + index],
  );

function matchesPagePattern(segments, pattern) {
  const parts = splitPattern(pattern);
  const anyTail = parts[parts.length - 1] === "**";
  const fixed = anyTail ? parts.slice(0, -1) : parts;
  if (segments.length < fixed.length) return false;
  if (!anyTail && segments.length !== fixed.length) return false;
  return partsMatch(fixed, segments);
}

/**
 * Whether a page path or URL is an Insights page. Matching ignores case, the
 * query, the hash and a trailing slash, as the router does.
 */
export function isInsightsPage(location) {
  const segments = pathSegments(location);
  return INSIGHTS_PAGE_PATTERNS.some((pattern) =>
    matchesPagePattern(segments, pattern),
  );
}

const API_PREFIX_PARTS = INSIGHTS_API_PREFIXES.map(splitPattern);

/**
 * Whether a request URL is to an Insights API, matched per path segment: with
 * or without a trailing slash, a format suffix, a query, or a path prefix in
 * front of the API root.
 */
export function isInsightsApi(url) {
  const segments = pathSegments(url);
  return API_PREFIX_PARTS.some((parts) => {
    for (let start = 0; start + parts.length <= segments.length; start += 1) {
      const found = parts.every((part, index) => {
        const segment = segments[start + index];
        return (
          segment === part ||
          (index === parts.length - 1 && segment.startsWith(`${part}.`))
        );
      });
      if (found) return true;
    }
    return false;
  });
}

// The last time (ms) a hook ran while an Insights page was open; null until
// one has been.
let insightsPageSeenAt = null;

function onInsightsPage() {
  let onPage;
  try {
    onPage = isInsightsPage(globalThis.location?.pathname);
  } catch {
    onPage = true;
  }
  if (onPage) insightsPageSeenAt = Date.now();
  return onPage;
}

// Replay writes slow and repeated clicks seconds after the click, with the
// click's own time (ms). A Replay frame no later than the last time an
// Insights page was open counts as made on that page; so does one without a
// time, once an Insights page has been open.
function madeOnInsightsPage(frame) {
  return insightsPageSeenAt !== null && !(frame.timestamp > insightsPageSeenAt);
}

const isInsightsUrl = (value) =>
  typeof value === "string" && (isInsightsPage(value) || isInsightsApi(value));

/** Whether the current page is Insights or the URL is an Insights API. */
export function isInsightsContext(url) {
  return onInsightsPage() || isInsightsApi(url);
}

/**
 * The name of the Insights route a page path matches, such as
 * "/dashboard/observe/:observeId/ask"; deeper paths end in "/*".
 */
export function insightsRouteName(path) {
  const segments = pathSegments(path);
  let name = "/dashboard/insights";
  let length = 0;
  for (const route of INSIGHTS_ROUTE_NAMES) {
    const parts = splitPattern(route);
    if (
      parts.length > length &&
      parts.length <= segments.length &&
      partsMatch(parts, segments)
    ) {
      name = route;
      length = parts.length;
    }
  }
  return length < segments.length ? `${name}/*` : name;
}

// HTML and SVG tag names a selector keeps. Anything else, such as text that
// only looks like a tag, becomes "element".
const TAGS = new Set(
  [
    "a abbr article aside audio b blockquote body br button canvas caption",
    "circle code col dd details dialog div dl dt ellipse em fieldset figure",
    "footer foreignobject form g h1 h2 h3 h4 h5 h6 header hr html i iframe",
    "image img input label legend li line main mark nav ol optgroup option p",
    "path polygon polyline pre rect section select small span strong sub",
    "summary sup svg table tbody td text textarea tfoot th thead tr tspan u",
    "ul use video",
  ]
    .join(" ")
    .split(" "),
);
const TEST_ID = /^[\w.:-]{1,100}$/;

function selectorOf(tag, testId) {
  const lower = typeof tag === "string" ? tag.toLowerCase() : "";
  const name = TAGS.has(lower) ? lower : "element";
  return typeof testId === "string" && TEST_ID.test(testId)
    ? `${name}[data-testid="${testId}"]`
    : name;
}

// The last element of a Sentry selector path ("div.a > button[title=…]").
// A separator inside a quoted attribute value does not count.
function lastSelectorPart(selector) {
  let start = 0;
  let quoted = false;
  for (let index = 0; index < selector.length; index += 1) {
    if (selector[index] === '"') quoted = !quoted;
    else if (!quoted && selector.startsWith(" > ", index)) start = index + 3;
  }
  return selector.slice(start);
}

/**
 * An element named by its tag and data-testid only. Takes a DOM element, a
 * Replay node record ({ tagName, attributes }) or a Sentry selector string.
 */
export function insightsSelector(target) {
  if (typeof target === "string") {
    // Sentry writes key attributes straight after the tag, before the id,
    // classes, title and aria-label, so a test id further on is not used.
    const match = lastSelectorPart(target).match(
      /^([a-z][a-z0-9]*)(?:\[data-testid="([^"]*)"\])?/i,
    );
    return match ? selectorOf(match[1], match[2]) : "element";
  }
  if (!target || typeof target !== "object") return "element";
  const testId =
    typeof target.getAttribute === "function"
      ? target.getAttribute("data-testid")
      : target.attributes?.["data-testid"];
  return selectorOf(target.tagName, testId);
}

const URL_START =
  /^\s*(?:(?:GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+)?(?:[a-z][a-z0-9+.-]*:\/\/|\/|\?)/i;
const EMBEDDED_QUERY =
  /((?:[a-z][a-z0-9+.-]*:\/\/|\/)[^\s?#"'<>]*)[?#][^\s"'<>]*/gi;

// A URL is cut at its query; other text keeps everything but the queries of
// the URLs inside it.
function scrubText(text) {
  return URL_START.test(text)
    ? cutAtQuery(text)
    : text.replace(EMBEDDED_QUERY, "$1");
}

const isPlainObject = (value) => {
  const proto = Object.getPrototypeOf(value);
  return proto === Object.prototype || proto === null;
};

// Logged values: strings scrubbed, plain objects, arrays and errors copied
// with their strings scrubbed, any other object replaced.
function scrubLogged(value, depth = 0) {
  if (typeof value === "string") return scrubText(value);
  if (!value || typeof value !== "object") return value;
  if (depth >= MAX_DEPTH) return UNPARSED;
  if (Array.isArray(value)) {
    return value.map((item) => scrubLogged(item, depth + 1));
  }
  const error = value instanceof Error;
  if (!error && !isPlainObject(value)) return UNPARSED;
  const result = error
    ? { name: value.name, message: scrubText(String(value.message)) }
    : {};
  for (const [key, item] of Object.entries(value)) {
    if (key === "params" || QUERY_KEYS.has(key)) {
      // A request's query parameters, as a logged request config holds them.
      result[key] = UNPARSED;
    } else if (URL_KEYS.has(key) && typeof item === "string") {
      result[key] = cutAtQuery(item);
    } else {
      result[key] = scrubLogged(item, depth + 1);
    }
  }
  return result;
}

// URL fields cut when `cut` is set or when they point at Insights; query and
// fragment fields overwritten when `cut` is set.
function scrubFields(fields, cut) {
  const result = { ...fields };
  for (const key of Object.keys(result)) {
    const value = result[key];
    if (value === undefined || value === null) continue;
    if (QUERY_KEYS.has(key)) {
      if (cut) result[key] = "";
    } else if (URL_KEYS.has(key)) {
      if (typeof value === "string") {
        if (cut || isInsightsUrl(value)) result[key] = cutAtQuery(value);
      } else if (cut && typeof value === "object") {
        result[key] = UNPARSED;
      }
    }
  }
  return result;
}

function scrubBreadcrumbFields(breadcrumb, onPage, target) {
  const result = { ...breadcrumb };
  const ui =
    typeof result.category === "string" && result.category.startsWith("ui.");
  if (onPage && ui) {
    // Focus and blur breadcrumbs name no element and keep no message.
    const source = target ?? result.data?.node ?? result.message;
    if (source !== undefined) result.message = insightsSelector(source);
  } else if (onPage && typeof result.message === "string") {
    result.message = scrubText(result.message);
  }
  if (isObject(result.data)) {
    const data = scrubFields(result.data, onPage);
    if (onPage && Array.isArray(data.arguments)) {
      data.arguments = data.arguments.map((item) => scrubLogged(item));
    }
    if (onPage && ui && isObject(data.node)) {
      data.node = { ...data.node, attributes: {}, textContent: "" };
    }
    result.data = data;
  }
  return result;
}

const SPAN_FIELDS = ["data", "attributes"];

function spanTouchesInsights(span) {
  if (isInsightsUrl(span.description) || isInsightsUrl(span.name)) {
    return true;
  }
  return SPAN_FIELDS.some(
    (field) =>
      isObject(span[field]) &&
      Object.entries(span[field]).some(
        ([key, value]) => URL_KEYS.has(key) && isInsightsUrl(value),
      ),
  );
}

// A span recorded on an Insights page, or a request to an Insights API: its
// URL fields path-only, its query fields empty, and on an Insights page its
// element selectors reduced to tag and test id.
function scrubSpanFields(span, onPage) {
  if (!onPage && !spanTouchesInsights(span)) return span;
  const result = { ...span };
  const op = String(result.op ?? result.data?.["sentry.op"] ?? "");
  const interaction = onPage && op.startsWith("ui.interaction");
  if (typeof result.description === "string") {
    result.description = interaction
      ? insightsSelector(result.description)
      : cutAtQuery(result.description);
  }
  if (typeof result.name === "string") {
    result.name = cutAtQuery(result.name);
  }
  for (const field of SPAN_FIELDS) {
    if (!isObject(result[field])) continue;
    const fields = scrubFields(result[field], true);
    if (onPage) {
      for (const key of Object.keys(fields)) {
        if (!isSelectorKey(key)) continue;
        fields[key] =
          typeof fields[key] === "string"
            ? insightsSelector(fields[key])
            : UNPARSED;
      }
    }
    result[field] = fields;
  }
  return result;
}

function scrubRequest(request, onPage) {
  const result = scrubFields(request, onPage);
  if (isObject(result.headers)) {
    result.headers = scrubFields(result.headers, onPage);
  }
  return result;
}

const safeGet = (object, key) => {
  try {
    return object[key];
  } catch {
    return undefined;
  }
};

// The copy returned when a scrubber fails. Each field is read once, inside a
// try: strings are cut at their first "?" or "#", element selectors and text
// are replaced, and a field that cannot be read is overwritten.
function cutCopy(value, depth = 0) {
  if (typeof value === "string") return cutAtQuery(value);
  if (!value || typeof value !== "object") return value;
  if (depth >= MAX_DEPTH) return UNPARSED;
  let keys;
  try {
    keys = Object.keys(value);
  } catch {
    return UNPARSED;
  }
  const category = safeGet(value, "category");
  const op = safeGet(value, "op");
  const ui = typeof category === "string" && category.startsWith("ui.");
  const interaction = typeof op === "string" && op.startsWith("ui.interaction");
  const node = typeof safeGet(value, "tagName") === "string";
  const result = Array.isArray(value) ? [] : {};
  for (const key of keys) {
    let item;
    try {
      item = value[key];
    } catch {
      result[key] = UNPARSED;
      continue;
    }
    const selector =
      isSelectorKey(key) ||
      key === "textContent" ||
      (key === "message" && ui) ||
      (key === "description" && interaction) ||
      (key === "attributes" && node);
    result[key] = selector ? UNPARSED : cutCopy(item, depth + 1);
  }
  return result;
}

function failClosedCopy(value) {
  try {
    const copy = cutCopy(value);
    return isObject(copy) ? copy : {};
  } catch {
    return {};
  }
}

/**
 * Wraps a scrubber so it always returns an object: its result, or when it
 * throws or returns no object, a copy of its input with every string cut at
 * the first "?" or "#". The SDK sends a span unchanged when beforeSendSpan
 * returns nothing, so no scrubber may return null.
 */
export function failClosed(scrub) {
  return (value, ...rest) => {
    try {
      if (isObject(value)) {
        const result = scrub(value, ...rest);
        if (isObject(result)) return result;
      }
    } catch {
      // Fall through to the cut copy.
    }
    return failClosedCopy(value);
  };
}

/** beforeBreadcrumb, after the SAML scrubber. */
export const scrubInsightsBreadcrumb = failClosed((breadcrumb, hint) => {
  const element = hint?.event?.target;
  return scrubBreadcrumbFields(
    breadcrumb,
    onInsightsPage(),
    element && typeof element.tagName === "string" ? element : undefined,
  );
});

/** beforeSendSpan, after the SAML scrubber. */
export const scrubInsightsSpan = failClosed((span) => {
  const fields = isObject(span.data) ? span.data : span.attributes;
  // A web vital span names its page in `transaction`; a transaction's root
  // span is described by the page path.
  const onPage =
    onInsightsPage() ||
    isInsightsPage(fields?.transaction) ||
    isInsightsPage(span.description);
  return scrubSpanFields(span, onPage);
});

/**
 * beforeSend and beforeSendTransaction, after the SAML scrubber. The event's
 * page decides for its request URL, its root span and its child spans.
 */
export const scrubInsightsEvent = failClosed((event) => {
  const onPage =
    onInsightsPage() ||
    isInsightsPage(event.transaction) ||
    isInsightsPage(event.request?.url);
  const result = { ...event };
  if (isObject(result.request)) {
    result.request = scrubRequest(result.request, onPage);
  }
  if (
    typeof result.transaction === "string" &&
    isInsightsPage(result.transaction)
  ) {
    result.transaction = insightsRouteName(result.transaction);
    if (isObject(result.transaction_info)) {
      result.transaction_info = { ...result.transaction_info, source: "route" };
    }
  }
  if (isObject(result.contexts) && isObject(result.contexts.trace)) {
    result.contexts = {
      ...result.contexts,
      trace: scrubSpanFields(result.contexts.trace, onPage),
    };
  }
  if (Array.isArray(result.spans)) {
    result.spans = result.spans.map((span) =>
      isObject(span) ? scrubSpanFields(span, onPage) : span,
    );
  }
  // Each breadcrumb was scrubbed for its own page when it was recorded.
  if (Array.isArray(result.breadcrumbs)) {
    result.breadcrumbs = result.breadcrumbs.map((breadcrumb) =>
      isObject(breadcrumb)
        ? scrubBreadcrumbFields(breadcrumb, false)
        : breadcrumb,
    );
  }
  return result;
});

/**
 * Replay's beforeAddRecordingEvent, after the SAML scrubber: the page URL in
 * meta frames, Replay's own click and key breadcrumbs (built from the live
 * element, with its title and label), and navigation and network spans.
 */
export const scrubInsightsRecordingEvent = failClosed((event) => {
  const onPage = onInsightsPage();
  if (event.type === 4 && isObject(event.data)) {
    return { ...event, data: scrubFields(event.data, onPage) };
  }
  if (
    event.type !== 5 ||
    !isObject(event.data) ||
    !isObject(event.data.payload)
  ) {
    return event;
  }
  const { tag, payload } = event.data;
  if (tag === "breadcrumb") {
    // Replay's own click and key breadcrumbs are judged by the page they were
    // made on, which may not be the page open when they are written.
    const ui =
      typeof payload.category === "string" &&
      payload.category.startsWith("ui.");
    return {
      ...event,
      data: {
        ...event.data,
        payload: scrubBreadcrumbFields(
          payload,
          onPage || (ui && madeOnInsightsPage(event)),
        ),
      },
    };
  }
  if (tag === "performanceSpan") {
    return {
      ...event,
      data: { ...event.data, payload: scrubSpanFields(payload, onPage) },
    };
  }
  return event;
});

// Replay metadata does not pass through beforeSend; an event processor sees
// its page list and request before transport.
const scrubInsightsReplayEvent = failClosed((event) => {
  if (event.type !== "replay_event") return event;
  const result = { ...event };
  if (Array.isArray(result.urls)) {
    result.urls = result.urls.map((url) =>
      typeof url === "string" && isInsightsPage(url) ? cutAtQuery(url) : url,
    );
  }
  if (isObject(result.request)) {
    result.request = scrubRequest(result.request, onInsightsPage());
  }
  return result;
});

/**
 * Pages where Sentry Replay records nothing at all: Insights pages, which show
 * text from the customer's own traces, the sign-in protocol paths, and pages
 * that frame an Omega surface (Studio, the Console). This is
 * the one list used by the Replay route rule, its recording filter and the
 * segment drop below. Takes a path, a URL or a location. PostHog keeps its own
 * replay settings.
 */
export function isReplayExcludedPath(location) {
  const raw =
    typeof location === "string" ? location : location?.pathname ?? null;
  if (typeof raw !== "string") return false;
  const pathname = raw
    .split(/[?#]/, 1)[0]
    .replace(/^(?:[a-z][a-z0-9+.-]*:)?\/\/[^/]*/i, "")
    .toLowerCase();
  return (
    isInsightsPage(pathname) ||
    isSamlCallbackPath(pathname) ||
    isEmbedFramePath(pathname)
  );
}

// rrweb Meta and DOM snapshot frames never pass through beforeAddRecordingEvent,
// so a segment recorded while an excluded page was open (for example in the
// moment before the route rule stops Replay on a first load), or that lists
// one, is dropped whole here. This check sits outside failClosed, which would
// turn null into {}.
function isExcludedReplaySegment(event) {
  if (!isObject(event) || event.type !== "replay_event") return false;
  try {
    if (onInsightsPage()) return true;
    if (isReplayExcludedPath(globalThis.location?.pathname)) return true;
    if (Array.isArray(event.urls) && event.urls.some(isReplayExcludedPath)) {
      return true;
    }
    return isReplayExcludedPath(event.request?.url);
  } catch {
    return true;
  }
}

export function processInsightsReplayEvent(event, hint) {
  if (isExcludedReplaySegment(event)) return null;
  return scrubInsightsReplayEvent(event, hint);
}

export function insightsUrlPrivacyIntegration() {
  return {
    name: "InsightsUrlPrivacy",
    processEvent: processInsightsReplayEvent,
  };
}
