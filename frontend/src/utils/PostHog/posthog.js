import posthog from "posthog-js";
import logger from "../logger";
import {
  CURRENT_ENVIRONMENT,
  POSTHOG_KEY,
  POSTHOG_HOST,
} from "src/config-global";
import {
  SESSION_REPLAY_URL_BLOCKLIST,
  isSessionReplayBlockedPath,
} from "src/utils/sessionReplayPolicy";
import {
  replayPathGuard,
  resolveSelfHostedPostHog,
  selfHostedPostHogOptions,
} from "./selfHosted";

let initialized = false;
let selfHostedStart = null;
// A user identified while the self-hosted settings are still being read.
let pendingIdentify = null;
// Self-hosted only: pauses replay on blocked pages (./selfHosted.js).
let replayGuard = null;

/**
 * A page has rendered (ReplayResumeOnCommit). On a self-hosted install this
 * is when replay may resume after a blocked page; otherwise it does nothing.
 */
export const notifyRouteCommitted = () => {
  replayGuard?.committed();
};

const currentPath = () =>
  typeof window === "undefined" ? "/" : window.location.pathname;

// Do Not Track set in the browser: a self-hosted install starts nothing, so
// no event, replay, identification or feature-flag request is sent.
const doNotTrack = () => {
  if (typeof navigator === "undefined" && typeof window === "undefined") {
    return false;
  }
  const values = [
    typeof navigator !== "undefined" && navigator.doNotTrack,
    typeof navigator !== "undefined" && navigator.msDoNotTrack,
    typeof window !== "undefined" && window.doNotTrack,
  ];
  return values.some((value) => value === "1" || value === "yes" || value === 1);
};

// A self-hosted image is built without VITE_POSTHOG_KEY: the server decides
// (see ./selfHosted.js). Nothing is sent unless it answers that analytics are
// on; a failed request means off.
const initSelfHostedPostHog = async () => {
  if (doNotTrack()) {
    logger.debug("PostHog: off, the browser asks not to be tracked");
    return false;
  }
  let analytics;
  try {
    // Loaded here: src/utils/axios imports this module.
    const { default: axios, endpoints } = await import("src/utils/axios");
    const response = await axios.get(endpoints.settings.v2.deploymentInfo);
    analytics = response?.data?.result?.analytics;
  } catch (error) {
    logger.debug("PostHog: off, deployment settings unavailable", error);
    return false;
  }
  const { key, host } = resolveSelfHostedPostHog(analytics);
  if (!key) {
    logger.debug("PostHog: off on this install");
    return false;
  }
  try {
    posthog.init(key, {
      ...selfHostedPostHogOptions({
        host,
        isBlockedPath: isSessionReplayBlockedPath,
        currentPath,
      }),
      // Started below, once the first page is known not to be blocked.
      disable_session_recording: true,
    });
    initialized = true;
  } catch (error) {
    logger.error("Failed to initialize PostHog:", error);
    return false;
  }
  replayGuard = replayPathGuard(
    posthog,
    isSessionReplayBlockedPath,
    currentPath,
  );
  replayGuard.check();
  // Every captured event (page views, clicks, replay batches) re-applies the
  // rule for the page now showing; resuming waits for notifyRouteCommitted.
  posthog.on("eventCaptured", () => replayGuard.check());
  if (pendingIdentify) {
    const userData = pendingIdentify;
    pendingIdentify = null;
    identifyPostHogUser(userData);
  }
  return true;
};

export const initPostHog = () => {
  if (initialized) return Promise.resolve(true);
  if (!POSTHOG_KEY) {
    if (!selfHostedStart) {
      selfHostedStart = initSelfHostedPostHog().finally(() => {
        if (!initialized) pendingIdentify = null;
      });
    }
    return selfHostedStart;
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
    });
    initialized = true;
    logger.debug("PostHog initialized successfully");
  } catch (error) {
    logger.error("Failed to initialize PostHog:", error);
  }
  return Promise.resolve(initialized);
};

/**
 * Identify user + set org & workspace as groups
 */
export const identifyPostHogUser = (userData = {}) => {
  if (!initialized) {
    // Self-hosted settings still loading: identify once PostHog starts.
    if (selfHostedStart) pendingIdentify = userData;
    return;
  }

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
      posthog.group("organization", organization.id, {
        name: organization.display_name || organization.name,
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
  // A user who signs out while the settings are loading is not identified.
  pendingIdentify = null;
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
