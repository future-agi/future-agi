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

const parseHttpUrl = (address: string): URL | undefined => {
  let url: URL;
  try {
    url = address.startsWith("//")
      ? new URL(`${window.location.protocol}${address}`)
      : new URL(address);
  } catch {
    return undefined;
  }
  return url.protocol === "http:" || url.protocol === "https:"
    ? url
    : undefined;
};

const pathOf = (path: string): string => {
  try {
    return new URL(path, PARSE_BASE).pathname;
  } catch {
    return "";
  }
};

// A pathname value taken literally, so that "//a/b" stays the path "//a/b"
// instead of being read as the host "a".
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

// Text that claims to be an http(s) or protocol-relative address. When it
// cannot be parsed, nothing of it is sent.
const HTTP_ADDRESS = /^(?:https?:|\/\/)/i;

/**
 * Returns a pathname value (such as $pathname or $prev_pageview_pathname) as
 * PostHog may receive it: its route template, or "" when it is not a path or
 * matches no registered route.
 */
export const projectPathnameValue = (pathname: string): string =>
  pathname.startsWith("/") ? projectPathname(literalPathOf(pathname)) : "";

/**
 * Returns a page address as PostHog may receive it:
 * "<this origin>/dashboard/users/a%40b.c?x=1#y" -> "<this origin>/dashboard/users/:id",
 * "/dashboard/users/a%40b.c?x=1" -> "/dashboard/users/:id",
 * "https://other.example/a?b" -> "https://other.example".
 * Without a matching registered route the path is dropped ("<this origin>",
 * or "" for a path). An http(s) or "//" address that cannot be parsed is
 * dropped (""). Other text that is not an address (such as "$direct") is
 * returned unchanged.
 */
export const projectPageAddress = (address: string): string => {
  if (address.startsWith("/") && !address.startsWith("//")) {
    return projectPathname(pathOf(address));
  }
  const url = parseHttpUrl(address);
  if (!url) return HTTP_ADDRESS.test(address) ? "" : address;
  const path = reportedPath(url);
  return address.startsWith("//")
    ? `//${url.host}${path}`
    : `${url.origin}${path}`;
};

const LINK_SCHEME = /^([a-z][a-z\d+.-]*):/i;

// A link target. Paths and http(s) URLs are projected as page addresses;
// other schemes ("mailto:a@b?subject=") keep only the scheme; a relative
// reference ("?tab=2", "#top", "child") is reported as the path it points to.
const projectLinkAddress = (href: string): string => {
  const scheme = LINK_SCHEME.exec(href)?.[1];
  if (scheme && !/^https?$/i.test(scheme)) return `${scheme}:`;
  if (scheme || href.startsWith("/")) return projectPageAddress(href);
  if (!href) return href;
  try {
    const url = new URL(href, window.location.href);
    return url.origin === currentOrigin() ? projectPathname(url.pathname) : "";
  } catch {
    return "";
  }
};

// Properties holding a page address: $current_url, $referrer, $pathname,
// $initial_current_url, $session_entry_url, $prev_pageview_pathname,
// $external_click_url, and the same names inside $set / $set_once.
const ADDRESS_KEY = /(?:^|[$_])(?:url|referrer|pathname)$/i;
// The pathname-only keys among them, always projected as a path.
const PATHNAME_KEY = /(?:^|[$_])pathname$/i;
// Link targets in autocapture element data: href and attr__href.
const LINK_KEY = /(?:^|_)href$/i;
// href="..." and attr__href="..." in $elements_chain, where quotes inside a
// value are written as \". An attribute follows the ":" after the element's
// tag and classes, or the closing quote of the attribute before it.
const CHAIN_HREF = /(?<=^|[:"])((?:attr__)?href=")((?:\\.|[^"\\])*)"/g;
const MAX_DEPTH = 12;

const isPlainObject = (value: unknown): value is Record<string, unknown> => {
  if (value === null || typeof value !== "object") return false;
  const proto = Object.getPrototypeOf(value);
  return proto === Object.prototype || proto === null;
};

const projectElementsChain = (chain: string): string =>
  chain.replace(CHAIN_HREF, (_match, name: string, value: string) => {
    const href = projectLinkAddress(value.replace(/\\"/g, '"'));
    return `${name}${href.replace(/"/g, '\\"')}"`;
  });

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
const RECORDING_ADDRESS_TAGS = new Set(["$pageview", "$url_changed"]);
const NETWORK_PLUGIN = "rrweb/network@1";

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

// Session replay batches: the page address in Meta records, in the
// $pageview / $url_changed custom records the SDK adds, and in the navigation
// timing of the network plugin. Other records (page snapshots, mutations,
// resource and API timings) are left as recorded.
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
  if (
    record.type === RRWEB_CUSTOM &&
    typeof data.tag === "string" &&
    RECORDING_ADDRESS_TAGS.has(data.tag) &&
    isPlainObject(data.payload) &&
    typeof data.payload.href === "string"
  ) {
    return {
      ...record,
      data: {
        ...data,
        payload: {
          ...data.payload,
          href: projectPageAddress(data.payload.href),
        },
      },
    };
  }
  return record;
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
 * addresses) is sent as origin + route template. Event names and other
 * values are unchanged.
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
