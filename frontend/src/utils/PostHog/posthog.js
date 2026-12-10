import posthog from "posthog-js";
import logger from "../logger";
import {
  CURRENT_ENVIRONMENT,
  POSTHOG_KEY,
  POSTHOG_HOST,
} from "src/config-global";
import { SESSION_REPLAY_URL_BLOCKLIST } from "src/utils/sessionReplayPolicy";
import {
  clearOrganizationFlagsPending,
  currentOrganizationGroup,
  markOrganizationFlagsPending,
} from "./organizationFlags";

let initialized = false;

// The Skills library keeps text typed into its search box out of its page
// URL, but an old link can still open the page with ?search=. PostHog sends
// the page URL with every event, so `search` is removed from URL properties
// that point at the library page. Opened while signed out, such a link first
// reaches the sign-in page with the library URL in its returnTo parameter, so
// on any page a parameter whose value is a library URL with `search` is
// removed too. Every other page, parameter, property and event is sent
// unchanged.
const LIBRARY_PAGE = /^\/dashboard\/skills\/?$/;
const LIBRARY_SEARCH_KEY = "search";
const URL_PROPERTIES = [
  "$current_url",
  "$pathname",
  "$referrer",
  "$initial_current_url",
  "$initial_pathname",
  "$initial_referrer",
  "$session_entry_url",
  "$session_entry_pathname",
  "$session_entry_referrer",
  "$prev_pageview_url",
  "$prev_pageview_pathname",
];
const URL_BASE = "https://posthog-url.invalid/";

// Whether a URL or path is the library page with `search` in its query.
const isLibrarySearchUrl = (value) => {
  if (!value.includes("?")) return false;
  try {
    const parsed = new URL(value, URL_BASE);
    return (
      LIBRARY_PAGE.test(decodeURIComponent(parsed.pathname)) &&
      [...parsed.searchParams.keys()].some(
        (key) => key.toLowerCase() === LIBRARY_SEARCH_KEY,
      )
    );
  } catch {
    return false;
  }
};

export const scrubLibrarySearchUrl = (value) => {
  if (typeof value !== "string" || !value.includes("?")) return value;
  let parsed;
  let library;
  try {
    parsed = new URL(value, URL_BASE);
    library = LIBRARY_PAGE.test(decodeURIComponent(parsed.pathname));
  } catch {
    return value;
  }
  // `search` goes on the library page; on any page, so does a parameter such
  // as returnTo whose value is a library URL with `search`.
  const drop = ([key, inner]) =>
    (library && key.toLowerCase() === LIBRARY_SEARCH_KEY) ||
    isLibrarySearchUrl(inner);
  const keys = [...parsed.searchParams].filter(drop).map(([key]) => key);
  if (!keys.length) return value;
  keys.forEach((key) => parsed.searchParams.delete(key));
  // An empty query leaves no "?" behind.
  parsed.search = parsed.searchParams.toString();
  return /^[a-z][a-z\d+.-]*:/i.test(value) || value.startsWith("//")
    ? parsed.href
    : `${parsed.pathname}${parsed.search}${parsed.hash}`;
};

const scrubUrlProperties = (properties) => {
  if (!properties || typeof properties !== "object") return properties;
  let result = properties;
  URL_PROPERTIES.forEach((key) => {
    if (!(key in properties)) return;
    const value = scrubLibrarySearchUrl(properties[key]);
    if (value !== properties[key]) result = { ...result, [key]: value };
  });
  return result;
};

// PostHog's before_send hook: returns the same event when nothing changed.
export const scrubLibrarySearch = (event) => {
  if (!event || typeof event !== "object") return event;
  let result = event;
  ["properties", "$set", "$set_once"].forEach((key) => {
    const value = scrubUrlProperties(event[key]);
    if (value !== event[key]) result = { ...result, [key]: value };
  });
  return result;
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
        maskInputOptions: {
          password: true,
        },
        // PostHog is the retained replay provider. Pause replay on grids and
        // dashboards where a large mutation stream can otherwise dominate the
        // renderer heap. The SDK automatically resumes after leaving the route.
        urlBlocklist: SESSION_REPLAY_URL_BLOCKLIST,
      },
      // Capture performance / web vitals
      capture_performance: true,
      capture_pageleave: true,
      // SPA: capture pageview on history change (pushState/replaceState)
      capture_pageview: "history_change",
      // Feature flags — load on init
      advanced_disable_feature_flags: false,
      // Disable in local dev
      disable_session_recording: CURRENT_ENVIRONMENT === "local",
      loaded: (ph) => {
        // Debug mode in non-production
        if (CURRENT_ENVIRONMENT !== "production") {
          ph.debug();
        }
      },
      persistence: "localStorage+cookie",
      // Respect DNI opt-out in production, ignore in dev
      respect_dnt: CURRENT_ENVIRONMENT === "production",
      // Drop the Skills library's search text from page URLs.
      before_send: scrubLibrarySearch,
    });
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
