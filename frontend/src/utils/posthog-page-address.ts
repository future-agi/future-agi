import type { CaptureResult, PostHog, Properties } from "posthog-js";
import { pageViewPath } from "src/utils/analytics-url";

// PostHog receives page addresses as origin + path only: the query string
// and the fragment are dropped, because screens keep their state there
// (filters, graph selections, search text). Paths that carry a one-time code
// are reported by their route pattern, as analyticsUrl does for Mixpanel.

const PARSE_BASE = "https://page-address.invalid";

/**
 * Returns a page address as origin + path:
 * "https://app.example/a/b?x=1#y" -> "https://app.example/a/b",
 * "/a/b?x=1" -> "/a/b", "/shared/<code>" -> "/shared/:token".
 * Text that is not an http(s) URL or a path (such as "$direct") is returned
 * unchanged.
 */
export const projectPageAddress = (address: string): string => {
  if (address.startsWith("/")) {
    let url: URL;
    try {
      url = new URL(address, PARSE_BASE);
    } catch {
      return address;
    }
    const path = pageViewPath(url.pathname);
    return address.startsWith("//") ? `//${url.host}${path}` : path;
  }
  let url: URL;
  try {
    url = new URL(address);
  } catch {
    return address;
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") return address;
  return `${url.origin}${pageViewPath(url.pathname)}`;
};

// A link target. Paths and http(s) URLs are projected as page addresses;
// any other reference ("?tab=2", "#top", "child?x", "mailto:a@b?subject=")
// keeps only the part before its query or fragment.
const projectLinkAddress = (href: string): string => {
  if (href.startsWith("/") || /^https?:/i.test(href)) {
    return projectPageAddress(href);
  }
  const end = href.search(/[?#]/);
  return end === -1 ? href : href.slice(0, end);
};

// Properties holding a page address: $current_url, $referrer, $pathname,
// $initial_current_url, $session_entry_url, $prev_pageview_pathname,
// $external_click_url, and the same names inside $set / $set_once.
const ADDRESS_KEY = /(?:^|[$_])(?:url|referrer|pathname)$/i;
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

// rrweb record types (from @rrweb/types): 4 = Meta, 5 = Custom.
const RRWEB_META = 4;
const RRWEB_CUSTOM = 5;
const RECORDING_ADDRESS_TAGS = new Set(["$pageview", "$url_changed"]);

// Session replay batches: the page address in Meta records and in the
// $pageview / $url_changed custom records the SDK adds. Other records (page
// snapshots, mutations, network timings) are left as recorded.
const projectRecordingEvent = (record: unknown): unknown => {
  if (!isPlainObject(record) || !isPlainObject(record.data)) return record;
  const { data } = record;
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
 * addresses) is sent as origin + path. Event names and other values are
 * unchanged.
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
      try {
        addresses.$initial_pathname = projectPageAddress(
          new URL(info.u).pathname,
        );
      } catch {
        // Not a URL: the SDK sends no $initial_pathname for it either.
      }
    }
  }
  return addresses;
};

/**
 * Makes the feature flag requests send the stored first page address and
 * referrer as origin + path too. Updates the SDK's flag person properties
 * only when they differ, and never reloads flags itself.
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
