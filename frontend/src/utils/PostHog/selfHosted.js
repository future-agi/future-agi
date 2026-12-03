import { analyticsUrl } from "src/utils/analytics-url";

// Product analytics on a self-hosted install. The hosted service builds the
// app with VITE_POSTHOG_KEY; a self-hosted image has none and asks the server
// instead: GET /api/deployment-info/ returns `analytics` ({ enabled, key,
// host }), decided by futureagi/analytics/self_hosted.py from the server's own
// settings (FUTURE_AGI_TELEMETRY_DISABLED, POSTHOG_API_KEY, POSTHOG_HOST).
// Nothing is sent unless that answer says so: a failed request, a missing
// field or anything but a phc_ project key means off.

/**
 * The PostHog project to send to, from the server's answer: { key, host },
 * key null when nothing is to be sent.
 */
export const resolveSelfHostedPostHog = (analytics) => {
  const key = typeof analytics?.key === "string" ? analytics.key.trim() : "";
  const host = typeof analytics?.host === "string" ? analytics.host.trim() : "";
  if (analytics?.enabled !== true || !key.startsWith("phc_") || !host) {
    return { key: null, host: null };
  }
  return { key, host };
};

// --- Addresses --------------------------------------------------------------

// Property names that hold an address of this install, as a full URL or as a
// path: $current_url, $referrer, $pathname, $session_entry_url,
// $initial_pathname, $prev_pageview_pathname, $external_click_url, ...
const ADDRESS_NAME = /(url|href|pathname|referrer)$/i;

// analyticsUrl cleans full URLs and paths alike (route pattern for link
// pages, one-time parameters removed); other text is left as it is.
const cleanAddress = (value) =>
  typeof value === "string" &&
  (/^https?:\/\//i.test(value) || value.startsWith("/"))
    ? analyticsUrl(value)
    : value;

// href="..." inside autocapture's $elements_chain.
const cleanElementsChain = (chain) =>
  typeof chain === "string"
    ? chain.replace(
        /(href=")((?:[^"\\]|\\.)*)(")/g,
        (_, open, href, close) => `${open}${cleanAddress(href)}${close}`,
      )
    : chain;

const isPlainObject = (value) =>
  Object.prototype.toString.call(value) === "[object Object]";

// Clean every address-valued field, at any depth (web vitals carry their own
// $current_url; $elements carry attr__href). Returns a new value.
const cleanAddresses = (value, depth = 0) => {
  if (depth > 6) return value;
  if (Array.isArray(value)) {
    return value.map((item) => cleanAddresses(item, depth + 1));
  }
  if (!isPlainObject(value)) return value;
  const cleaned = {};
  Object.entries(value).forEach(([name, item]) => {
    if (name === "$elements_chain") {
      cleaned[name] = cleanElementsChain(item);
    } else if (typeof item === "string" && ADDRESS_NAME.test(name)) {
      cleaned[name] = cleanAddress(item);
    } else {
      cleaned[name] = cleanAddresses(item, depth + 1);
    }
  });
  return cleaned;
};

// Page titles can name a dataset, an agent or an end user.
const DROPPED_PROPERTIES = ["title", "$title"];

/**
 * posthog-js before_send hook: every address in the event, its $set and its
 * $set_once is sent without one-time link codes or sign-in parameters, and
 * page titles are not sent. Returns a new event; the input is not changed.
 */
export const cleanSelfHostedEvent = (event) => {
  if (!event || typeof event !== "object") return event;
  const properties = cleanAddresses(event.properties || {});
  DROPPED_PROPERTIES.forEach((name) => delete properties[name]);
  const cleaned = { ...event, properties };
  if (event.$set) cleaned.$set = cleanAddresses(event.$set);
  if (event.$set_once) cleaned.$set_once = cleanAddresses(event.$set_once);
  return cleaned;
};

/**
 * Session replay's record of a network request: its address without a query
 * string, link codes or sign-in parameters.
 */
export const maskReplayRequest = (request) => {
  if (!request || typeof request.name !== "string") return request;
  const name = cleanAddress(request.name.split(/[?#]/, 1)[0]);
  return { ...request, name };
};

// --- Options ----------------------------------------------------------------

/**
 * posthog.init options on a self-hosted install. Same instrumentation as
 * the hosted service, except:
 * - session replay masks every input and all text on the page, never records
 *   elements marked ph-no-capture or images inlined as data: URLs, and never
 *   records request headers, bodies, network timing, canvas or the console;
 * - autocapture sends clicks without element text or attribute values;
 * - addresses are sent without link codes or sign-in parameters, and page
 *   titles are not sent;
 * - features a PostHog project could switch on remotely (heatmaps, dead
 *   clicks, exception capture, surveys, web experiments) are pinned off;
 * - no futureagi.com cookie domain, Do Not Track is honoured, no debug output.
 */
export const selfHostedPostHogOptions = ({ host }) => ({
  api_host: host,
  autocapture: true,
  mask_all_text: true,
  mask_all_element_attributes: true,
  session_recording: {
    maskAllInputs: true,
    maskInputOptions: { password: true },
    maskTextSelector: "*",
    blockClass: "ph-no-capture",
    blockSelector: "img[src^='data:'], [data-ph-no-capture]",
    recordHeaders: false,
    recordBody: false,
    captureCanvas: { recordCanvas: false },
    maskCapturedNetworkRequestFn: maskReplayRequest,
  },
  enable_recording_console_log: false,
  disable_session_recording: false,
  capture_performance: { web_vitals: true, network_timing: false },
  capture_pageleave: true,
  capture_pageview: "history_change",
  capture_heatmaps: false,
  capture_dead_clicks: false,
  capture_exceptions: false,
  disable_surveys: true,
  disable_web_experiments: true,
  advanced_disable_feature_flags: false,
  persistence: "localStorage+cookie",
  respect_dnt: true,
  before_send: cleanSelfHostedEvent,
  loaded: (ph) => {
    ph.register({ deploy: "oss" });
  },
});

// --- Pages session replay never records --------------------------------------

/**
 * Pause session replay on blocked pages (sessionReplayPolicy.js) and resume
 * it elsewhere. posthog-js takes its URL blocklist only from the project's
 * remote settings, so the app enforces its own list. Returns a function that
 * applies the rule for a path.
 */
export const replayPathGuard = (ph, isBlockedPath) => (pathname) => {
  if (isBlockedPath(pathname)) {
    if (ph.sessionRecordingStarted?.()) ph.stopSessionRecording();
  } else if (!ph.sessionRecordingStarted?.()) {
    ph.startSessionRecording();
  }
};
