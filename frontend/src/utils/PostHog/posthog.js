import posthog from "posthog-js";
import { buildNetworkRequestOptions } from "posthog-js/lib/src/extensions/replay/external/config";
import logger from "../logger";
import {
  CURRENT_ENVIRONMENT,
  POSTHOG_KEY,
  POSTHOG_HOST,
} from "src/config-global";
import { SESSION_REPLAY_URL_BLOCKLIST } from "src/utils/sessionReplayPolicy";
import {
  exitReloadKey,
  redactEventUrls,
  redactTokenUrl,
  registerTokenLanding,
  tokenLanding,
} from "./tokenUrls";
import {
  clearOrganizationFlagsPending,
  currentOrganizationGroup,
  markOrganizationFlagsPending,
} from "./organizationFlags";

const exitHistoryStateKey = `${exitReloadKey}.historyState`;
let initialized = false;

function beforeSend(event, blockSnapshots = false) {
  try {
    return blockSnapshots && event.event === "$snapshot" ? null : redactEventUrls(event);
  } catch {
    return null;
  }
}

// Merge after the session-replay blocklist change that blocks /auth and /shared.
// /flags/ builds its own body, without before_send. Resume only in a fresh document.
const tokenRouteConfig = {
  persistence: "memory",
  advanced_disable_flags: true,
  disable_session_recording: true,
  // stopSessionRecording can flush snapshots buffered by a late-starting recorder.
  before_send: (event) => beforeSend(event, true),
};

function guardTokenNavigations(ph, initialUrl) {
  let lastUrl = initialUrl;
  let replayCheck;
  function checkLocation() {
    const { href } = window.location;
    if (href === lastUrl) return;
    lastUrl = href;
    if (ph.config.persistence === "memory") {
      // document.referrer belongs to the old landing, not the SPA destination.
      if (redactTokenUrl(href) === href) {
        clearInterval(replayCheck);
        try {
          const storage = window.sessionStorage;
          if (storage.getItem(exitReloadKey) !== null) return;
          const destination = new URL(href);
          // An empty query field changes the document URL, not the parameters or fragment.
          if (href.includes("#")) destination.search += "&";
          let record;
          try {
            record = JSON.stringify({ url: destination.href, state: window.history.state });
          } catch {
            // History supports values such as cycles that JSON cannot represent.
            // Keep the URL so a different landing can still release the marker.
            record = JSON.stringify({ url: destination.href });
          }
          try {
            storage.setItem(exitReloadKey, "1");
            if (storage.getItem(exitReloadKey) !== "1") throw new Error("Exit marker not saved");
            storage.setItem(exitHistoryStateKey, record);
            if (storage.getItem(exitHistoryStateKey) !== record) throw new Error("Exit record not saved");
            window.location.replace(destination.href);
          } catch {
            // Keep this document in memory mode, but allow a fresh landing to exit.
            storage.removeItem(exitReloadKey);
            storage.removeItem(exitHistoryStateKey);
          }
        } catch {
          // Without a working reload guard, keep this document in memory mode.
        }
      }
      return;
    }
    const landing = tokenLanding();
    if (landing) {
      // The SDK migrates the active store and removes its old durable entry.
      ph.set_config(tokenRouteConfig);
      ph.stopSessionRecording();
      // A pending recorder import can start after stop. There is no public start event.
      let checks = 0;
      replayCheck = setInterval(() => {
        if (++checks === 20) clearInterval(replayCheck);
        if (ph.sessionRecordingStarted()) ph.stopSessionRecording();
      }, 500);
      registerTokenLanding(ph, landing);
    }
  }
  checkLocation();

  if (window.navigation) {
    window.navigation.addEventListener("currententrychange", checkLocation);
    return;
  }

  // Fallback for browsers without the synchronous currententrychange event.
  // A history wrapper may capture before pushState returns, and a capture can
  // run immediately after location.hash changes, before hashchange fires.
  const capture = ph.capture;
  ph.capture = function (...args) {
    checkLocation();
    return capture.apply(this, args);
  };
  for (const method of ["pushState", "replaceState"]) {
    const original = window.history[method];
    window.history[method] = function (...args) {
      const result = original.apply(this, args);
      checkLocation();
      return result;
    };
  }
  window.addEventListener("popstate", checkLocation, true);
  window.addEventListener("hashchange", checkLocation, true);
}

export const initPostHog = () => {
  // Restore the destination entry before the router reads its navigation state.
  try {
    const record = window.sessionStorage.getItem(exitHistoryStateKey);
    if (record !== null) {
      window.sessionStorage.removeItem(exitHistoryStateKey);
      const saved = JSON.parse(record);
      if (saved?.url === window.location.href) {
        if (Object.hasOwn(saved, "state")) window.history.replaceState(saved.state, "", saved.url);
      } else {
        // That exit never landed here, so it must not block a later exit in this tab.
        window.sessionStorage.removeItem(exitReloadKey);
      }
    }
  } catch {
    // Unavailable storage or an unreadable entry must not block initialization.
  }
  if (initialized || !POSTHOG_KEY) {
    if (!POSTHOG_KEY) {
      logger.debug(
        "PostHog: VITE_POSTHOG_KEY not set, skipping initialization",
      );
    }
    return;
  }

  try {
    const initialUrl = window.location.href;
    const landing = tokenLanding();
    if (!landing) {
      try {
        window.sessionStorage.removeItem(exitReloadKey);
      } catch {
        // Storage can be unavailable; no exit reload is possible in that case.
      }
    }
    const apiHost = POSTHOG_HOST || "https://us.i.posthog.com";
    // A custom replay mask replaces the SDK's default body scrubber. Keep
    // that scrubber for requests with bodies without changing what is collected.
    const { maskRequestFn: scrubNetworkPayload } = buildNetworkRequestOptions(
      { api_host: apiHost, session_recording: {} },
      {},
    );
    // Two cases still need a PostHog-side transform: the 1000-character session-entry
    // URL can end mid-escape after a nested token, preventing decoding; a session ID
    // lookup just after a hash change can start a session before persistence switches.
    // Accepted residuals: twice-encoded campaign values may not be recognised, and
    // values cached by earlier builds in the analytics record are not rewritten.
    posthog.init(POSTHOG_KEY, {
      api_host: apiHost,
      // Pause the SDK's first-touch writers until the safe values are in place.
      ...(landing && { save_campaign_params: false, save_referrer: false }),
      before_send: beforeSend,
      // Share cookie across *.futureagi.com so UTM/session survives marketing → app
      cross_subdomain_cookie: true,
      cookie_domain: ".futureagi.com",

      // Autocapture — clicks, form submissions, pageviews
      autocapture: true,
      // Session replay
      session_recording: {
        maskCapturedNetworkRequestFn: (request) => {
          const clean =
            request.requestBody != null || request.responseBody != null
              ? scrubNetworkPayload(request)
              : request;
          if (!clean) return undefined;
          return {
            ...clean,
            name: redactTokenUrl(clean.name),
            ...(clean.url !== undefined && { url: redactTokenUrl(clean.url) }),
          };
        },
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
      // Feature flags load on init except on protected landings.
      advanced_disable_feature_flags: false,
      // The app has no PostHog support widget. Its requests send the page URL
      // directly, without before_send, so never load it from remote config.
      disable_conversations: true,
      // Local dev and tokenRouteConfig both use the SDK's disable_session_recording.
      disable_session_recording: CURRENT_ENVIRONMENT === "local",
      loaded: (ph) => {
        if (landing && ph.is_capturing()) {
          registerTokenLanding(ph, landing);
          ph.set_config({ save_campaign_params: true, save_referrer: true });
        }
        guardTokenNavigations(ph, initialUrl);
        // Debug mode in non-production
        if (CURRENT_ENVIRONMENT !== "production") {
          ph.debug();
        }
      },
      ...(landing ? tokenRouteConfig : { persistence: "localStorage+cookie" }),
      // Respect DNI opt-out in production, ignore in dev
      respect_dnt: CURRENT_ENVIRONMENT === "production",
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

    // The flags cache receives both sets of identify properties without running before_send.
    posthog.identify(
      id,
      redactEventUrls(
        {
          email,
          name,
          workspace_id: default_workspace_id,
          workspace_role: default_workspace_role,
          organization_role,
        },
        true,
      ),
      Object.keys(setOnce).length ? redactEventUrls(setOnce, true) : undefined,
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
    registerTokenLanding(posthog, tokenLanding());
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
    // capture caches $set for feature flags before invoking before_send.
    const set = properties?.$set;
    posthog.capture(
      eventName,
      set ? { ...properties, $set: redactEventUrls(set) } : properties,
    );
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
