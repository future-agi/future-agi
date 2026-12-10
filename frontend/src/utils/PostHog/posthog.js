import posthog from "posthog-js";
import logger from "../logger";
import {
  CURRENT_ENVIRONMENT,
  POSTHOG_KEY,
  POSTHOG_HOST,
} from "src/config-global";
import {
  AUTH_REPLAY_MASK_CLASS,
  isSessionReplayBlockedPath,
  maskReplayInput,
  REPLAY_MASK_INPUT_TYPES,
  SESSION_REPLAY_URL_BLOCKLIST,
} from "src/utils/sessionReplayPolicy";
import {
  hasVisitedTokenReplayPath,
  noteSentryReplayPath,
} from "src/utils/saml-telemetry-urls";
import {
  clearOrganizationFlagsPending,
  currentOrganizationGroup,
  markOrganizationFlagsPending,
} from "./organizationFlags";

// Read at call time: some test suites mock the config module without this value.
const recordingEnabledByConfig = () => CURRENT_ENVIRONMENT !== "local";
let initialized = false;
let replayBlocked = false;

// A shared-link page's path names its share token (/shared/:token). Events
// keep the path but never the token: every text value an event carries (page
// and referrer URLs, person properties, the autocapture element chain) has the
// segment after /shared/ replaced before it is sent. The path can also sit
// percent-encoded, once or more, inside another URL's query value (a sign-in
// return path), so an encoded slash counts as a slash, and an encoded /, ?, #
// or & ends the segment just as the plain character does. The router matches
// decoded paths, so "/%73hared/:token" opens the same page (see
// analytics-url.js): each letter of "shared" may be percent-encoded too.
const ENCODED_SLASH = "(?:\\/|%(?:25)*2F)";
const SHARED_WORD = [..."shared"]
  .map((letter) => {
    const lower = letter.charCodeAt(0).toString(16);
    const upper = letter.toUpperCase().charCodeAt(0).toString(16);
    return `(?:${letter}|%(?:25)*(?:${lower}|${upper}))`;
  })
  .join("");
const SHARED_TOKEN_SEGMENT = new RegExp(
  `(${ENCODED_SLASH}${SHARED_WORD}${ENCODED_SLASH})` +
    `(?:(?!%(?:25)*(?:2F|3F|23|26))[^/?#\\s"'&\\\\])+`,
  "gi",
);
const SHARED_TOKEN_PLACEHOLDER = "$1[shared-link]";
// Stands in for a value that contains itself, which no event sent as JSON has.
const CIRCULAR_PLACEHOLDER = "[circular]";

const redactText = (text) =>
  text.replace(SHARED_TOKEN_SEGMENT, SHARED_TOKEN_PLACEHOLDER);

// Walks arrays and plain objects at any depth. `ancestors` holds the
// containers on the current path, so only a value inside itself is cut.
const redactSharedTokens = (value, ancestors = new WeakSet()) => {
  if (typeof value === "string") return redactText(value);
  if (value === null || typeof value !== "object") return value;
  const isArray = Array.isArray(value);
  if (!isArray) {
    const prototype = Object.getPrototypeOf(value);
    if (prototype !== Object.prototype && prototype !== null) {
      // A Date (the event's timestamp) or another class instance holds no
      // page path and is passed on as it is.
      return value;
    }
  }
  if (ancestors.has(value)) return CIRCULAR_PLACEHOLDER;
  ancestors.add(value);
  const redacted = isArray
    ? value.map((item) => redactSharedTokens(item, ancestors))
    : Object.fromEntries(
        Object.entries(value).map(([key, item]) => [
          redactText(key),
          redactSharedTokens(item, ancestors),
        ]),
      );
  ancestors.delete(value);
  return redacted;
};

export const withoutSharedTokens = (event) => {
  if (!event || typeof event !== "object") return event;
  return redactSharedTokens(event);
};

// posthog-js 1.360.2 also stores the visitor's first page and referrer
// ($initial_person_info, written during capture before before_send runs) and
// the person and group properties it evaluates flags with, and sends them with
// each feature flag request (posthog-featureflags.js _callFlagsEndpoint),
// which is not an event and does not pass through before_send. Those stored
// values get the same replacement, after init and before each event is sent.
const STORED_PAGE_VALUE_KEYS = [
  "$initial_person_info",
  "$initial_referrer_info",
  "$initial_campaign_params",
  "$stored_person_properties",
  "$stored_group_properties",
];

export const keepSharedTokensOutOfStoredValues = () => {
  try {
    const persistence = posthog.persistence;
    const stored = persistence?.props;
    if (!stored || typeof persistence.register !== "function") return;
    const replaced = {};
    STORED_PAGE_VALUE_KEYS.forEach((key) => {
      if (stored[key] === undefined) return;
      const redacted = redactSharedTokens(stored[key]);
      // Stored values are JSON, so equal text means nothing was replaced.
      if (JSON.stringify(redacted) !== JSON.stringify(stored[key])) {
        replaced[key] = redacted;
      }
    });
    // Written only when a value changed, so most events save nothing.
    if (Object.keys(replaced).length) persistence.register(replaced);
  } catch (error) {
    logger.error("Failed to update PostHog stored values:", error);
  }
};

// The before_send hook: stored values first, then the event itself.
const beforeSend = (event) => {
  keepSharedTokensOutOfStoredValues();
  return withoutSharedTokens(event);
};

export const syncPostHogReplay = (pathname) => {
  // Once a one-time link page was shown, stay off until the next page load.
  // The path is noted here too (repeat calls are harmless), before any early
  // return, so the check does not depend on the caller's order.
  noteSentryReplayPath(pathname);
  if (!initialized || !recordingEnabledByConfig()) return;
  const blocked =
    isSessionReplayBlockedPath(pathname) || hasVisitedTokenReplayPath();
  if (blocked === replayBlocked) return;

  // Start and stop need not line up with the recorder script loading or with
  // pushState, so the masking in session_recording below is what keeps
  // authentication pages out of replay. A URL blocklist only takes effect
  // when it is set in the PostHog project's replay settings.
  try {
    if (blocked) posthog.stopSessionRecording();
    else posthog.startSessionRecording();
    replayBlocked = blocked;
  } catch (error) {
    logger.error("Failed to update PostHog recording:", error);
  }
};

export const initPostHog = () => {
  if (initialized || !POSTHOG_KEY) {
    if (!POSTHOG_KEY) {
      logger.debug(
        "PostHog: VITE_POSTHOG_KEY not set, skipping initialization",
      );
    }
    return;
  }

  try {
    replayBlocked = isSessionReplayBlockedPath(window.location.pathname);
    posthog.init(POSTHOG_KEY, {
      api_host: POSTHOG_HOST || "https://us.i.posthog.com",
      // Share cookie across *.futureagi.com so UTM/session survives marketing → app
      cross_subdomain_cookie: true,
      cookie_domain: ".futureagi.com",

      // Autocapture — clicks, form submissions, pageviews
      autocapture: true,
      // Session replay
      session_recording: {
        maskAllInputs: false,
        // maskReplayInput decides per input value as it is recorded: passwords
        // everywhere and all values on pages replay must not show
        // (authentication and shared pages) are masked; other values are
        // recorded as before.
        maskInputOptions: REPLAY_MASK_INPUT_TYPES,
        maskInputFn: maskReplayInput,
        // Text inside authentication page roots, and inside toasts raised on
        // pages replay must not show, is masked. This is the SDK default
        // class, so a project-level text mask selector still applies.
        maskTextClass: AUTH_REPLAY_MASK_CLASS,
        // Takes effect only when the PostHog project's replay settings set a
        // URL blocklist; kept for that setting.
        urlBlocklist: SESSION_REPLAY_URL_BLOCKLIST,
      },
      // Capture performance / web vitals
      capture_performance: true,
      capture_pageleave: true,
      // SPA: capture pageview on history change (pushState/replaceState)
      capture_pageview: "history_change",
      // Feature flags — load on init
      advanced_disable_feature_flags: false,
      // The in-app conversations widget stays off on every page: its requests
      // carry the page URL and do not pass through before_send.
      disable_conversations: true,
      // posthog-js 1.360.2 session-recording.js:63–66 checks this before loading.
      disable_session_recording: !recordingEnabledByConfig() || replayBlocked,
      loaded: (ph) => {
        // Debug mode in non-production
        if (CURRENT_ENVIRONMENT !== "production") {
          ph.debug();
        }
      },
      persistence: "localStorage+cookie",
      // Respect DNI opt-out in production, ignore in dev
      respect_dnt: CURRENT_ENVIRONMENT === "production",
      // Every event leaves with any share token in its values replaced.
      before_send: beforeSend,
    });
    // Values stored on an earlier visit, before the first flag request,
    // which is built at least 5 ms after init returns.
    keepSharedTokensOutOfStoredValues();
    initialized = true;
    logger.debug("PostHog initialized successfully");
  } catch (error) {
    logger.error("Failed to initialize PostHog:", error);
  }
};

/**
 * Identify user + set org & workspace as groups
 */
export const identifyPostHogUser = (userData = {}) => {
  if (!initialized || !POSTHOG_KEY) return;

  const {
    id,
    email,
    name,
    organization,
    default_workspace_id,
    default_workspace_role,
    organization_role,
  } = userData;
  if (!id) return;

  try {
    const setOnce = {};
    try {
      const utmString =
        typeof window !== "undefined" &&
        window.localStorage?.getItem("utm_params");
      if (utmString) {
        const stored = new URLSearchParams(utmString);
        const utmSource = stored.get("utm_source");
        const utmMedium = stored.get("utm_medium");
        const utmCampaign = stored.get("utm_campaign");
        if (utmSource) setOnce.$initial_utm_source = utmSource;
        if (utmMedium) setOnce.$initial_utm_medium = utmMedium;
        if (utmCampaign) setOnce.$initial_utm_campaign = utmCampaign;
      }
    } catch (storageError) {
      logger.debug(
        "PostHog: could not read utm_params from storage",
        storageError,
      );
    }

    // Identify user
    posthog.identify(
      id,
      {
        email,
        name,
        workspace_id: default_workspace_id,
        workspace_role: default_workspace_role,
        organization_role,
      },
      Object.keys(setOnce).length ? setOnce : undefined,
    );

    // Group: Organization (type 0). A rename sets only display_name, so it
    // wins over name, as on the backend (analytics/product_events.py).
    if (organization?.id) {
      const previousOrganization = currentOrganizationGroup();
      posthog.group("organization", organization.id, {
        name: organization.display_name || organization.name,
      });
      // The flags PostHog holds were computed without this organization
      // until the reload group() schedules comes back.
      if (previousOrganization !== organization.id) {
        markOrganizationFlagsPending();
      }
    }

    // Group: Workspace (type 1)
    if (default_workspace_id) {
      posthog.group("workspace", default_workspace_id, {
        organization_id: organization?.id,
      });
    }
  } catch (error) {
    logger.error("PostHog identify error:", error);
  }
};

/**
 * Reset on logout
 */
export const resetPostHogUser = () => {
  if (!initialized) return;
  clearOrganizationFlagsPending();
  try {
    posthog.reset();
  } catch (error) {
    logger.error("PostHog reset error:", error);
  }
};

/**
 * Track custom event (for the few events you do want to track explicitly)
 */
export const trackPostHogEvent = (eventName, properties = {}) => {
  if (!initialized) return;
  try {
    posthog.capture(eventName, properties);
  } catch (error) {
    logger.error("PostHog track error:", error);
  }
};

/**
 * Feature flag check
 */
export const isFeatureEnabled = (flagName) => {
  if (!initialized) return false;
  try {
    return posthog.isFeatureEnabled(flagName);
  } catch (error) {
    logger.error("PostHog feature flag error:", error);
    return false;
  }
};

/**
 * Get feature flag payload (for multivariate flags)
 */
export const getFeatureFlagPayload = (flagName) => {
  if (!initialized) return null;
  try {
    return posthog.getFeatureFlagPayload(flagName);
  } catch (error) {
    logger.error("PostHog feature flag payload error:", error);
    return null;
  }
};

/**
 * Callback when feature flags are loaded
 */
export const onFeatureFlags = (callback) => {
  if (!initialized) return;
  posthog.onFeatureFlags(callback);
};

export { posthog };
