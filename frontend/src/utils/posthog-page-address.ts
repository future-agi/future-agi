import type { CaptureResult, PostHog, Properties } from "posthog-js";
import type { RouteObject } from "react-router-dom";
import { pageViewPath } from "src/utils/analytics-url";
import { getAnalyticsRoutes } from "src/utils/analyticsRouteRegistry";
import { analyticsRouteTemplate } from "src/utils/analyticsRouteSegments";

// PostHog receives page addresses as origin + route template: the query
// string and the fragment are dropped, because screens keep their state there
// (filters, graph selections, search text), and path values (IDs, a user ID
// that can be an email, a trace ID) are replaced by the route's placeholders,
// as the GA4 page views do. Paths that carry a one-time code are reported by
// their analyticsUrl pattern ("/shared/:token"), as Mixpanel does.
//
// A path is reported only when it matches a registered route tree
// (analyticsRouteRegistry): the router's committed tree, or before that the
// startup tree PostHog was initialised with. Without one, and for addresses
// on another origin, only the origin is sent.
//
// The projection fails closed: an address is sent only when it can be rebuilt
// from its origin and route template (or from its origin alone, or its scheme
// alone for a link such as "mailto:"); text that cannot be read that way is
// sent as "".

const PARSE_BASE = "https://page-address.invalid";

const currentOrigin = (): string | undefined => {
  try {
    return window.location.origin;
  } catch {
    return undefined;
  }
};

const routeTemplate = (
  routes: RouteObject[] | undefined,
  pathname: string,
): string => {
  if (!routes) return "";
  try {
    return analyticsRouteTemplate(routes, pathname) ?? "";
  } catch {
    return "";
  }
};

// Matching a path against the app's full route tree costs about a
// millisecond, and one event repeats the same few paths, so results are kept
// per registered tree.
const CACHE_SIZE = 500;
const NO_ROUTES: RouteObject[] = [];
const projectedPaths = new WeakMap<RouteObject[], Map<string, string>>();

const cacheFor = (routes: RouteObject[]): Map<string, string> => {
  let cache = projectedPaths.get(routes);
  if (!cache) {
    cache = new Map();
    projectedPaths.set(routes, cache);
  }
  return cache;
};

/**
 * Returns the path PostHog may receive for a path on this app's origin: its
 * one-time-code pattern or its route template ("/dashboard/users/:id"), or
 * "" when no registered route matches it.
 */
export const projectPathname = (pathname: string): string => {
  const routes = getAnalyticsRoutes();
  const cache = cacheFor(routes ?? NO_ROUTES);
  const cached = cache.get(pathname);
  if (cached !== undefined) return cached;
  const pattern = pageViewPath(pathname);
  const projected =
    pattern !== pathname ? pattern : routeTemplate(routes, pathname);
  if (cache.size >= CACHE_SIZE) cache.clear();
  cache.set(pathname, projected);
  return projected;
};

// The URL parser ignores leading and trailing C0 controls and spaces, and
// removes tabs and line breaks anywhere in the text. Addresses are read the
// same way, so that what is projected is what the browser would resolve.
const normaliseAddress = (address: string): string => {
  let start = 0;
  let end = address.length;
  while (start < end && address.charCodeAt(start) <= 0x20) start += 1;
  while (end > start && address.charCodeAt(end - 1) <= 0x20) end -= 1;
  return address.slice(start, end).replace(/[\t\n\r]/g, "");
};

// "//host/..." (http(s) URLs read a backslash as a slash).
const SCHEME_RELATIVE = /^[\\/]{2}/;
// "https://host/..." and "http://host/...".
const HTTP_ABSOLUTE = /^https?:[\\/]{2}/i;
// A path on this origin: one "/" that is not followed by a slash.
const ORIGIN_PATH = /^\/(?![\\/])/;
// The referrer the SDK sends when there is none.
const NO_REFERRER = "$direct";

const isHttp = (url: URL): boolean =>
  url.protocol === "http:" || url.protocol === "https:";

// An http(s) address written with its host ("https://host/...") or
// protocol-relative ("//host/..."); anything else, or an address that does
// not parse, gives undefined.
const parseHttpUrl = (address: string): URL | undefined => {
  const text = normaliseAddress(address);
  let absolute: string;
  if (SCHEME_RELATIVE.test(text)) {
    absolute = `${window.location.protocol}${text}`;
  } else if (HTTP_ABSOLUTE.test(text)) {
    absolute = text;
  } else {
    return undefined;
  }
  try {
    const url = new URL(absolute);
    return isHttp(url) ? url : undefined;
  } catch {
    return undefined;
  }
};

// The pathname of a path on this origin, taken literally, so that "//a/b"
// stays the path "//a/b" instead of being read as the host "a".
const literalPathOf = (path: string): string => {
  try {
    return new URL(`${PARSE_BASE}${path}`).pathname;
  } catch {
    return "";
  }
};

// The reported path of an http(s) address: a template on this origin, ""
// on any other origin.
const reportedPath = (url: URL): string =>
  url.origin === currentOrigin() ? projectPathname(url.pathname) : "";

/**
 * Returns a pathname value (such as $pathname or $prev_pageview_pathname) as
 * PostHog may receive it: its route template, or "" when it is not a path or
 * matches no registered route.
 */
export const projectPathnameValue = (pathname: string): string =>
  pathname.startsWith("/") ? projectPathname(literalPathOf(pathname)) : "";

/**
 * Returns a page address as PostHog may receive it, rebuilt from its origin
 * and route template (never from user info, query or fragment):
 * "<this origin>/dashboard/users/a%40b.c?x=1#y" -> "<this origin>/dashboard/users/:id",
 * "/dashboard/users/a%40b.c?x=1" -> "/dashboard/users/:id",
 * "https://other.example/a?b" -> "https://other.example",
 * "//other.example/a?b" -> "//other.example".
 * Without a matching registered route the path is dropped ("<this origin>",
 * or "" for a path). "" and "$direct" are kept; any other text, and any
 * address that cannot be parsed, is sent as "".
 */
export const projectPageAddress = (address: string): string => {
  if (address === "" || address === NO_REFERRER) return address;
  const text = normaliseAddress(address);
  if (ORIGIN_PATH.test(text)) return projectPathname(literalPathOf(text));
  const url = parseHttpUrl(text);
  if (!url) return "";
  const path = reportedPath(url);
  return SCHEME_RELATIVE.test(text)
    ? `//${url.host}${path}`
    : `${url.origin}${path}`;
};

// The schemes a link is reported by when it is not an http(s) link
// ("mailto:a@b?subject=" -> "mailto:"). Any other text before a colon
// ("trace-7f3a9:span", "user.123:edit") is part of a relative reference or an
// app's own value, not a scheme to report, and the link is sent as "". The
// script scheme is written in two parts for the no-script-url lint rule.
const LINK_SCHEMES = new Set([
  "mailto:",
  "tel:",
  "sms:",
  "java" + "script:",
  "data:",
  "blob:",
  "about:",
  "file:",
  "ftp:",
  "ws:",
  "wss:",
]);

/**
 * Returns a link target as PostHog may receive it, resolved against this
 * page as the browser resolves it. "https://..." and "//..." targets keep
 * that form (this origin: its template; another origin: its origin). A path
 * or relative reference ("/a", "?tab=2", "child", "http:child" on an http
 * page) is reported as the template of the path it points to on this
 * origin; when it points to another origin (a "scheme:path" link on the
 * other scheme, "https:user-123/profile" on an http page) it is sent as "",
 * because that "host" is text from the link, not a site it was written to
 * open. Allowlisted schemes ("mailto:a@b?subject=") keep only the scheme;
 * any other scheme, and a target that does not resolve, is sent as "".
 */
export const projectLinkAddress = (href: string): string => {
  const text = normaliseAddress(href);
  if (!text) return "";
  let url: URL;
  try {
    url = new URL(text, window.location.href);
  } catch {
    return "";
  }
  if (!isHttp(url)) return LINK_SCHEMES.has(url.protocol) ? url.protocol : "";
  const path = reportedPath(url);
  if (SCHEME_RELATIVE.test(text)) return `//${url.host}${path}`;
  if (HTTP_ABSOLUTE.test(text)) return `${url.origin}${path}`;
  return url.origin === currentOrigin() ? path : "";
};

// Properties holding a page address: $current_url, $referrer, $pathname,
// $initial_current_url, $session_entry_url, $prev_pageview_pathname,
// $external_click_url, and the same names inside $set / $set_once.
const ADDRESS_KEY = /(?:^|[$_])(?:url|referrer|pathname)$/i;
// The pathname-only keys among them, always projected as a path.
const PATHNAME_KEY = /(?:^|[$_])pathname$/i;
// Link targets in autocapture element data: href, attr__href,
// attr__xlink:href.
const LINK_KEY = /href$/i;
const MAX_DEPTH = 12;

const isPlainObject = (value: unknown): value is Record<string, unknown> => {
  if (value === null || typeof value !== "object") return false;
  const proto = Object.getPrototypeOf(value);
  return proto === Object.prototype || proto === null;
};

// $elements_chain is written by the SDK as
//   tag.class:key="value"key="value";tag:key="value"
// A quote inside a value is written as \" and a backslash is written as it
// is, so every quote inside a value has a backslash before it. The quote that
// ends a value has one only when the value itself ends with a backslash, and
// then the text after it is the next key (key="), a ";" or the end. A quote
// with a backslash before it that is followed by such text could be either
// one, and the chain cannot be read from there. The chain is read one value
// at a time and, where it cannot be read, a link target is never guessed at:
// from the first link target on, nothing is kept.
const HREF_OPENING = /href="/i;
const KEY_THEN_QUOTE = /^[^"=]+="/;
const UNCLOSED = -1;
const AMBIGUOUS = -2;

// The index of the quote that ends the value starting at start, UNCLOSED when
// the chain ends first (it was cut short), or AMBIGUOUS.
const valueEnd = (chain: string, start: number): number => {
  let from = start;
  for (;;) {
    const quote = chain.indexOf('"', from);
    if (quote < 0) return UNCLOSED;
    if (chain[quote - 1] !== "\\") return quote;
    const next = chain.slice(quote + 1);
    if (next === "" || next.startsWith(";") || KEY_THEN_QUOTE.test(next)) {
      return AMBIGUOUS;
    }
    from = quote + 1;
  }
};

// A kept key or value that ends with href= (a tag name or attribute written
// as 'x="y:attr__href="'), or a key that holds a quote, would make the
// text after it read as a link target. Such an element cannot be read: the
// chain is kept only up to that key (where the element ends cannot be told
// either, so the rest of the chain is dropped too).
const HREF_TAIL = /href=$/i;
const unreadableAttribute = (key: string, value: string): boolean =>
  HREF_TAIL.test(key) || key.includes('"') || HREF_TAIL.test(value);

// Text that cannot be read as attributes: kept only up to the first link
// target (with the target emptied); the rest of the chain is dropped.
const chainUpToLinks = (text: string): string => {
  const link = HREF_OPENING.exec(text);
  return link ? `${text.slice(0, link.index + link[0].length)}"` : text;
};

const projectElementsChain = (chain: string): string => {
  let projected = "";
  let from = 0;
  while (from < chain.length) {
    const open = chain.indexOf('"', from);
    if (open < 0) return projected + chain.slice(from);
    if (chain[open - 1] !== "=") {
      return projected + chainUpToLinks(chain.slice(from));
    }
    const isLink = LINK_KEY.test(chain.slice(from, open - 1));
    const end = valueEnd(chain, open + 1);
    if (end === AMBIGUOUS) {
      return (
        projected +
        (isLink
          ? `${chain.slice(from, open + 1)}"`
          : chainUpToLinks(chain.slice(from)))
      );
    }
    if (end === UNCLOSED) {
      return (
        projected +
        (isLink ? `${chain.slice(from, open + 1)}"` : chain.slice(from))
      );
    }
    const value = chain.slice(open + 1, end);
    if (!isLink && unreadableAttribute(chain.slice(from, open - 1), value)) {
      return projected;
    }
    projected += chain.slice(from, open + 1);
    projected += isLink
      ? projectLinkAddress(value.replace(/\\"/g, '"')).replace(/"/g, '\\"')
      : value;
    projected += '"';
    from = end + 1;
  }
  return projected;
};

// $$heatmap events group clicks by the page address they happened on.
const projectHeatmapData = (
  data: Record<string, unknown>,
): Record<string, unknown> => {
  const projected: Record<string, unknown> = {};
  Object.entries(data).forEach(([address, points]) => {
    const key = projectPageAddress(address);
    const existing = projected[key];
    projected[key] =
      Array.isArray(existing) && Array.isArray(points)
        ? [...existing, ...points]
        : points;
  });
  return projected;
};

// rrweb record types (from @rrweb/types): 4 = Meta, 5 = Custom, 6 = Plugin.
const RRWEB_META = 4;
const RRWEB_CUSTOM = 5;
const RRWEB_PLUGIN = 6;
const NETWORK_PLUGIN = "rrweb/network@1";
// Keys of custom record payloads that hold a page address: href in the
// $pageview and $url_changed records, matchedUrl in the $recording_started
// record the recorder adds when a URL trigger matches, and the same names in
// any other custom record.
const CUSTOM_ADDRESS_KEY = /(?:url|href|referrer)$/i;

type RecordingEvent = Record<string, unknown> & {
  data: Record<string, unknown>;
};

// The network timings the recorder adds when performance capture is on. The
// document's own navigation timing is named after the page address.
const isNetworkRecord = (record: RecordingEvent): boolean =>
  record.type === RRWEB_PLUGIN &&
  record.data.plugin === NETWORK_PLUGIN &&
  isPlainObject(record.data.payload) &&
  Array.isArray(record.data.payload.requests);

const projectNetworkRequest = (request: unknown): unknown =>
  isPlainObject(request) &&
  typeof request.name === "string" &&
  (request.entryType === "navigation" || request.initiatorType === "navigation")
    ? { ...request, name: projectPageAddress(request.name) }
    : request;

const projectNetworkRecord = (record: RecordingEvent): RecordingEvent => {
  const payload = record.data.payload as Record<string, unknown>;
  return {
    ...record,
    data: {
      ...record.data,
      payload: {
        ...payload,
        requests: (payload.requests as unknown[]).map(projectNetworkRequest),
      },
    },
  };
};

// A custom record payload with every text under a page address key
// (CUSTOM_ADDRESS_KEY) sent as origin + route template, in nested objects and
// arrays too, down to MAX_DEPTH levels. Other values are kept as they are.
const projectCustomPayload = (
  key: string,
  value: unknown,
  depth: number,
): unknown => {
  if (typeof value === "string") {
    return CUSTOM_ADDRESS_KEY.test(key) ? projectPageAddress(value) : value;
  }
  if (depth >= MAX_DEPTH) return value;
  if (Array.isArray(value)) {
    return value.map((item) => projectCustomPayload(key, item, depth + 1));
  }
  if (isPlainObject(value)) {
    const projected: Record<string, unknown> = {};
    Object.entries(value).forEach(([name, item]) => {
      projected[name] = projectCustomPayload(name, item, depth + 1);
    });
    return projected;
  }
  return value;
};

// Session replay batches: the page address in Meta records, in every custom
// record the SDK or the app adds ($pageview, $url_changed,
// $recording_started, ...), and in the navigation timing of the network
// plugin. Other records (page snapshots, mutations, console output, resource
// and API timings) are left as recorded.
const projectRecordingEvent = (record: unknown): unknown => {
  if (!isPlainObject(record) || !isPlainObject(record.data)) return record;
  const recording = record as RecordingEvent;
  const { data } = recording;
  if (isNetworkRecord(recording)) return projectNetworkRecord(recording);
  if (record.type === RRWEB_META && typeof data.href === "string") {
    return {
      ...record,
      data: { ...data, href: projectPageAddress(data.href) },
    };
  }
  if (record.type === RRWEB_CUSTOM && isPlainObject(data.payload)) {
    return {
      ...record,
      data: { ...data, payload: projectCustomPayload("", data.payload, 0) },
    };
  }
  return record;
};

// Exception stack frames name the script each frame ran in. A frame in an
// inline script names the document itself, with its query and fragment; only
// such a frame (an http(s) address with this page's origin and path) is sent
// as origin + route template. Script files keep their address.
const FRAME_ADDRESS_KEYS = ["filename", "abs_path"];

const isThisDocument = (address: string): boolean => {
  const url = parseHttpUrl(address);
  if (!url) return false;
  try {
    return (
      url.origin === window.location.origin &&
      url.pathname === window.location.pathname
    );
  } catch {
    return false;
  }
};

const projectFrame = (frame: unknown): unknown => {
  if (!isPlainObject(frame)) return frame;
  const projected: Record<string, unknown> = { ...frame };
  FRAME_ADDRESS_KEYS.forEach((key) => {
    const value = frame[key];
    if (typeof value === "string" && isThisDocument(value)) {
      projected[key] = projectPageAddress(value);
    }
  });
  return projected;
};

// $exception_list: [{ type, value, stacktrace: { type, frames: [...] } }].
const projectException = (exception: unknown): unknown => {
  if (
    !isPlainObject(exception) ||
    !isPlainObject(exception.stacktrace) ||
    !Array.isArray(exception.stacktrace.frames)
  ) {
    return exception;
  }
  return {
    ...exception,
    stacktrace: {
      ...exception.stacktrace,
      frames: exception.stacktrace.frames.map(projectFrame),
    },
  };
};

const projectRecording = (snapshot: unknown): unknown =>
  Array.isArray(snapshot)
    ? snapshot.map(projectRecordingEvent)
    : projectRecordingEvent(snapshot);

const projectValue = (key: string, value: unknown, depth: number): unknown => {
  if (typeof value === "string") {
    if (key === "$elements_chain") return projectElementsChain(value);
    if (LINK_KEY.test(key)) return projectLinkAddress(value);
    if (PATHNAME_KEY.test(key)) return projectPathnameValue(value);
    if (ADDRESS_KEY.test(key)) return projectPageAddress(value);
    return value;
  }
  if (depth >= MAX_DEPTH) return value;
  if (key === "$snapshot_data") return projectRecording(value);
  if (key === "$heatmap_data" && isPlainObject(value)) {
    return projectHeatmapData(value);
  }
  if (key === "$exception_list" && Array.isArray(value)) {
    return value
      .map((item) => projectValue(key, item, depth + 1))
      .map(projectException);
  }
  if (Array.isArray(value)) {
    return value.map((item) => projectValue(key, item, depth + 1));
  }
  if (isPlainObject(value)) {
    return projectProperties(value, depth + 1);
  }
  return value;
};

function projectProperties<T extends Record<string, unknown>>(
  properties: T,
  depth = 0,
): T {
  const projected: Record<string, unknown> = {};
  Object.entries(properties).forEach(([key, value]) => {
    projected[key] = projectValue(key, value, depth);
  });
  return projected as T;
}

/**
 * PostHog before_send hook: every page address in the event (properties,
 * $set, $set_once, autocapture element data, heatmap and replay page
 * addresses, exception frames in an inline script) is sent as origin + route
 * template. Event names and other values are unchanged.
 */
export const projectEventPageAddresses = (
  event: CaptureResult | null,
): CaptureResult | null => {
  if (!event) return event;
  const projected: CaptureResult = {
    ...event,
    properties: projectProperties(event.properties ?? {}),
  };
  if (event.$set) projected.$set = projectProperties(event.$set);
  if (event.$set_once) projected.$set_once = projectProperties(event.$set_once);
  return projected;
};

// The SDK keeps the first page address and referrer it saw for this browser
// and sends them, outside of any event, as $initial_* person properties with
// each feature flag request. Person properties set for flags are sent after
// (and so replace) those values.
type FlagPersonProperties = Pick<
  PostHog,
  "get_property" | "setPersonPropertiesForFlags"
>;

const INITIAL_PERSON_INFO = "$initial_person_info";
const LEGACY_INITIAL_REFERRER_INFO = "$initial_referrer_info";
const STORED_PERSON_PROPERTIES = "$stored_person_properties";

const initialAddresses = (ph: FlagPersonProperties): Properties => {
  const addresses: Properties = {};
  const legacy = ph.get_property(LEGACY_INITIAL_REFERRER_INFO);
  if (isPlainObject(legacy) && typeof legacy.$referrer === "string") {
    addresses.$initial_referrer = projectPageAddress(legacy.$referrer);
  }
  const info = ph.get_property(INITIAL_PERSON_INFO);
  if (isPlainObject(info)) {
    if (typeof info.r === "string") {
      addresses.$initial_referrer = projectPageAddress(info.r);
    }
    if (typeof info.u === "string") {
      addresses.$initial_current_url = projectPageAddress(info.u);
      const url = parseHttpUrl(info.u);
      // Not a URL: the SDK sends no $initial_pathname for it either.
      if (url) addresses.$initial_pathname = reportedPath(url);
    }
  }
  return addresses;
};

/**
 * Makes the feature flag requests send the stored first page address and
 * referrer as origin + route template too. Updates the SDK's flag person
 * properties only when they differ, and never reloads flags itself.
 */
export const projectFlagPersonAddresses = (ph: FlagPersonProperties): void => {
  const addresses = initialAddresses(ph);
  const stored = ph.get_property(STORED_PERSON_PROPERTIES);
  const current = isPlainObject(stored) ? stored : {};
  const changed = Object.entries(addresses).some(
    ([key, value]) => current[key] !== value,
  );
  if (changed) ph.setPersonPropertiesForFlags(addresses, false);
};
