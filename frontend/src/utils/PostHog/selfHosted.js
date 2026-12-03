import { analyticsUrl, pageViewPath } from "src/utils/analytics-url";

// Product analytics on a self-hosted install. The hosted service builds the
// app with VITE_POSTHOG_KEY; a self-hosted image has none and reads these
// settings at runtime from config.js (frontend/docker-entrypoint.sh), so the
// server's settings decide for the browser too:
//
// - FUTURE_AGI_TELEMETRY_DISABLED set: nothing is sent, whatever else is set.
// - POSTHOG_API_KEY set (a phc_ project key): the install's own project, at
//   POSTHOG_HOST.
// - Otherwise: SELF_HOSTED_POSTHOG_KEY at SELF_HOSTED_POSTHOG_HOST. While that
//   key is empty, nothing is sent.
//
// The server applies the same rules (futureagi/analytics/self_hosted.py);
// futureagi/analytics/tests/test_self_hosted_posthog.py checks that the two
// carry the same key and host.

export const SELF_HOSTED_POSTHOG_KEY = "";
export const SELF_HOSTED_POSTHOG_HOST = "https://us.i.posthog.com";
const DEFAULT_POSTHOG_HOST = "https://us.i.posthog.com";

const TRUE_VALUES = new Set(["1", "true", "yes", "on"]);

const setting = (config, name) => String(config?.[name] ?? "").trim();

export const telemetryDisabled = (config) =>
  TRUE_VALUES.has(setting(config, "FUTURE_AGI_TELEMETRY_DISABLED").toLowerCase());

/**
 * The PostHog project a self-hosted browser sends to: { key, host }, with
 * key null when nothing is to be sent.
 */
export const resolveSelfHostedPostHog = (config) => {
  if (telemetryDisabled(config)) return { key: null, host: null };
  const ownKey = setting(config, "POSTHOG_API_KEY");
  if (ownKey.startsWith("phc_")) {
    return {
      key: ownKey,
      host: setting(config, "POSTHOG_HOST") || DEFAULT_POSTHOG_HOST,
    };
  }
  return {
    key: SELF_HOSTED_POSTHOG_KEY.trim() || null,
    host: SELF_HOSTED_POSTHOG_HOST,
  };
};

// Properties that hold an address of this install, as a full URL or as a
// path. Link codes and sign-in parameters are taken out, as analyticsUrl and
// pageViewPath do for the app's own events. PostHog puts them on the event
// and, for a person's first visit, in $set / $set_once.
const URL_PROPERTIES = [
  "$current_url",
  "$referrer",
  "$initial_current_url",
  "$initial_referrer",
];
const PATH_PROPERTIES = ["$pathname", "$initial_pathname"];

const cleanAddresses = (properties) => {
  if (!properties || typeof properties !== "object") return properties;
  const cleaned = { ...properties };
  URL_PROPERTIES.forEach((name) => {
    if (typeof cleaned[name] === "string") {
      cleaned[name] = analyticsUrl(cleaned[name]);
    }
  });
  PATH_PROPERTIES.forEach((name) => {
    if (typeof cleaned[name] === "string") {
      cleaned[name] = pageViewPath(cleaned[name]);
    }
  });
  return cleaned;
};

/**
 * posthog-js before_send hook: report addresses without one-time codes.
 * Returns a new event; the input is not changed.
 */
export const cleanSelfHostedEvent = (event) => {
  if (!event || typeof event !== "object") return event;
  const cleaned = { ...event, properties: cleanAddresses(event.properties || {}) };
  if (event.$set) cleaned.$set = cleanAddresses(event.$set);
  if (event.$set_once) cleaned.$set_once = cleanAddresses(event.$set_once);
  return cleaned;
};

/**
 * posthog.init options on a self-hosted install. Same instrumentation as
 * the hosted service, except:
 * - session replay masks every input and all text on the page, and never
 *   records elements marked ph-no-capture (API key and secret displays);
 * - autocapture sends clicks without element text or attribute values;
 * - addresses are sent without link codes or sign-in parameters;
 * - no futureagi.com cookie domain, Do Not Track is honoured, no debug output.
 */
export const selfHostedPostHogOptions = ({ host, urlBlocklist }) => ({
  api_host: host,
  autocapture: true,
  mask_all_text: true,
  mask_all_element_attributes: true,
  session_recording: {
    maskAllInputs: true,
    maskInputOptions: { password: true },
    maskTextSelector: "*",
    blockClass: "ph-no-capture",
    urlBlocklist,
  },
  disable_session_recording: false,
  capture_performance: true,
  capture_pageleave: true,
  capture_pageview: "history_change",
  advanced_disable_feature_flags: false,
  persistence: "localStorage+cookie",
  respect_dnt: true,
  before_send: cleanSelfHostedEvent,
  loaded: (ph) => {
    ph.register({ deploy: "oss" });
  },
});
