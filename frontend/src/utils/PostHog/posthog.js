import posthog from "posthog-js";
import logger from "../logger";
import {
  CURRENT_ENVIRONMENT,
  POSTHOG_KEY,
  POSTHOG_HOST,
} from "src/config-global";
import { SESSION_REPLAY_URL_BLOCKLIST } from "src/utils/sessionReplayPolicy";
import { setStartupAnalyticsRoutes } from "src/utils/analyticsRouteRegistry";
import {
  projectEventPageAddresses,
  projectFlagPersonAddresses,
} from "src/utils/posthog-page-address";

const posthogHost = POSTHOG_HOST || "https://us.i.posthog.com";

let initialized = false;

const projectFlagAddresses = (ph) => {
  try {
    projectFlagPersonAddresses(ph);
  } catch (error) {
    logger.debug("PostHog: could not update flag person addresses", error);
  }
};

// The library's logs extension turns console capture on when the project's
// remote config asks for it (logs.captureConsoleLogs); there is no local
// setting that keeps it off. It then wraps console.* and sends each call
// with the raw page address (window.location.href) to /i/v1/logs, outside
// before_send. The app does not use it, so its two entry points are replaced
// with no-ops as soon as the instance is ready: `loaded` runs after the
// extensions are set up and before the remote config is requested. The
// replaced methods are the ones posthog-js 1.360.2 declares on
// PostHog.logs; posthog-logs-off.test.ts fails when that shape changes.
export const turnOffConsoleLogCapture = (ph) => {
  const { logs } = ph;
  if (!logs) return;
  if (
    typeof logs.onRemoteConfig !== "function" ||
    typeof logs.loadIfEnabled !== "function"
  ) {
    logger.error(
      "PostHog: the logs extension has changed; console log capture is not turned off",
    );
    return;
  }
  logs.onRemoteConfig = () => {};
  logs.loadIfEnabled = () => {};
};

/**
 * Starts PostHog. `routes` is the route tree page addresses are reported by
 * until the Router commits its own (see analyticsStartupRoutes): the library
 * sends its first page view, and can send feature flag requests and other
 * events, before the Router knows the deployment mode.
 */
export const initPostHog = ({ routes } = {}) => {
  if (initialized || !POSTHOG_KEY) {
    if (!POSTHOG_KEY) {
      logger.debug(
        "PostHog: VITE_POSTHOG_KEY not set, skipping initialization",
      );
    }
    return;
  }

  try {
    setStartupAnalyticsRoutes(routes);
    posthog.init(POSTHOG_KEY, {
      api_host: posthogHost,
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
      // Unused Conversations widget: sends raw page URLs outside before_send.
      disable_conversations: true,
      // Disable in local dev
      disable_session_recording: CURRENT_ENVIRONMENT === "local",
      loaded: (ph) => {
        turnOffConsoleLogCapture(ph);
        // Debug mode in non-production
        if (CURRENT_ENVIRONMENT !== "production") {
          ph.debug();
        }
        // The first feature flag request can go out before any event (a tab
        // opened in the background, a Do Not Track opt-out), so the stored
        // first page address is projected here too.
        projectFlagAddresses(ph);
      },
      persistence: "localStorage+cookie",
      // Respect DNI opt-out in production, ignore in dev
      respect_dnt: CURRENT_ENVIRONMENT === "production",
      // Page addresses are sent as origin + route template: screens keep
      // filters and selections in the query string, and IDs in the path. The
      // stored first page address is also sent with feature flag requests,
      // so it is projected here too.
      before_send: (event) => {
        projectFlagAddresses(posthog);
        return projectEventPageAddresses(event);
      },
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

    // Group: Organization (type 0)
    if (organization?.id) {
      posthog.group("organization", organization.id, {
        name: organization.name || organization.display_name,
      });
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
