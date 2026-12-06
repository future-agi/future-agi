import posthog from "posthog-js";
import logger from "../logger";
import {
  CURRENT_ENVIRONMENT,
  POSTHOG_KEY,
  POSTHOG_HOST,
} from "src/config-global";
import { SESSION_REPLAY_URL_BLOCKLIST } from "src/utils/sessionReplayPolicy";
import { Events } from "src/utils/Mixpanel/EventNames";
import { apiErrorEventProperties } from "src/utils/apiErrorProperties";
import { currentApiErrorPageTemplate } from "src/utils/apiErrorTemplates";
import { AUTH_OUTCOME_PROPERTIES } from "src/utils/authOutcomeEvents";
import {
  clearOrganizationFlagsPending,
  currentOrganizationGroup,
  markOrganizationFlagsPending,
} from "./organizationFlags";

let initialized = false;

const API_ERROR_SDK_PROPERTIES = [
  // PostHog project routing and actor/group attribution.
  "token",
  "distinct_id",
  "$groups",
  // Correlate the event with its device, session and browser tab.
  "$device_id",
  "$session_id",
  "$window_id",
  // Identify the emitting SDK/build, the insertion and its capture time.
  "$lib",
  "$lib_version",
  "$insert_id",
  "$time",
];

export const filterApiErrorPayload = (event) => {
  if (event?.event !== Events.apiError) return event;
  const source = event.properties ?? {};
  const properties = apiErrorEventProperties(source);
  for (const key of API_ERROR_SDK_PROPERTIES) {
    if (Object.hasOwn(source, key)) properties[key] = source[key];
  }
  const processPersonProfile = source.$process_person_profile;
  if (typeof processPersonProfile === "boolean") {
    properties.$process_person_profile = processPersonProfile;
  }
  // Keep person updates off api_error. The SDK marks initial properties as sent
  // before this hook, so dropping $set_once on the first event can lose attribution.
  return {
    event: event.event,
    uuid: event.uuid,
    timestamp: event.timestamp,
    properties,
  };
};

// This id belongs to this page load, not to PostHog persistence. In
// particular, identify() must never see it as the browser's anonymous id.
// That removes identifier linkage only: events sent on the persistent id at
// the same moment (the legacy sign-in click and sign-up events) can still be
// lined up by timestamp until those events are retired.
let authOutcomePageId;
function authOutcomeProperties(schema, source) {
  const fields = schema(source);
  if (!fields) return null;
  authOutcomePageId ??= globalThis.crypto?.randomUUID?.() ??
    `${Math.random().toString(36).slice(2)}-${Math.random().toString(36).slice(2)}`;
  return {
    ...fields,
    page: currentApiErrorPageTemplate(globalThis.location?.pathname),
    distinct_id: `preauth-${authOutcomePageId}`,
    $process_person_profile: false,
  };
}

function filterAnalyticsPayload(event) {
  const schema = AUTH_OUTCOME_PROPERTIES.get(event?.event);
  if (!schema) return filterApiErrorPayload(event);
  const fields = authOutcomeProperties(schema, event.properties);
  if (!fields) return null;
  // Rebuild both levels after SDK enrichment. Only project routing and the
  // per-event envelope survive; person updates also occur outside properties.
  return {
    event: event.event,
    uuid: event.uuid,
    timestamp: event.timestamp,
    properties: { ...fields, token: POSTHOG_KEY },
  };
}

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
      before_send: filterAnalyticsPayload,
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
  if (!initialized || !POSTHOG_KEY) return false;
  try {
    // The SDK consumes person and identity properties before before_send.
    const schema = AUTH_OUTCOME_PROPERTIES.get(eventName);
    if (schema) {
      const fields = authOutcomeProperties(schema, properties);
      if (!fields) return false;
      // The SDK batches by endpoint, not distinct_id. Keep this request separate.
      posthog.capture(eventName, fields, { send_instantly: true });
      return true;
    }
    posthog.capture(
      eventName,
      eventName === Events.apiError
        ? apiErrorEventProperties(properties)
        : properties,
    );
    return true;
  } catch (error) {
    logger.error("PostHog track error:", error);
    return false;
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
