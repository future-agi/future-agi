import posthog from "posthog-js";
import logger from "../logger";
import * as configGlobal from "src/config-global";
import * as sessionReplayPolicy from "src/utils/sessionReplayPolicy";
import { scrubEmbedSecrets } from "src/sections/omega/embed/telemetry/guard";

const isBlockedReplayPath = (pathname) => {
  try {
    return typeof sessionReplayPolicy.isSessionReplayBlockedPath === "function"
      ? sessionReplayPolicy.isSessionReplayBlockedPath(pathname)
      : false;
  } catch {
    return false;
  }
};
import {
  AUTH_CREDENTIAL_PARAMS,
  hasCredentialUrl,
} from "src/sections/omega/embed/telemetry/auth-url-rules";
import {
  cleanStoredPosthogPersistence,
  preparePosthogPersistence,
} from "src/sections/omega/embed/telemetry/posthog-persistence";
import {
  POSTHOG_AUTOCAPTURE_URL_IGNORELIST,
  POSTHOG_REPLAY_URL_BLOCKLIST,
  posthogBeforeSend,
  posthogMaskNetworkRequest,
} from "src/sections/omega/embed/telemetry/sdk-guards";
import {
  AUTH_REPLAY_MASK_CLASS,
  isSessionReplayBlockedPath,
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

// Read at call time: some test suites mock the config module without these values.
const getPosthogHost = () =>
  configGlobal.POSTHOG_HOST || "https://us.i.posthog.com";
const recordingEnabledByConfig = () =>
  configGlobal.CURRENT_ENVIRONMENT !== "local";
let initialized = false;
let replayBlocked = false;

export const syncPostHogReplay = (pathname) => {
  // Once a one-time link page was shown, stay off until the next page load.
  // The path is noted here too (repeat calls are harmless), before any early
  // return, so the check does not depend on the caller's order.
  noteSentryReplayPath(pathname);
  if (!initialized || !recordingEnabledByConfig()) return;
  const blocked =
    isBlockedReplayPath(pathname) ||
    isSessionReplayBlockedPath(pathname) ||
    hasVisitedTokenReplayPath();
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
  const posthogKey = configGlobal.POSTHOG_KEY;
  if (initialized || !posthogKey) {
    if (!posthogKey) {
      logger.debug(
        "PostHog: VITE_POSTHOG_KEY not set, skipping initialization",
      );
    }
    return;
  }

  // Old URL copies must be cleaned before the SDK loads and re-saves them.
  if (!cleanStoredPosthogPersistence()) return;

  try {
    replayBlocked =
      typeof window !== "undefined"
        ? isBlockedReplayPath(window.location.pathname)
        : false;
    posthog.init(posthogKey, {
      api_host: getPosthogHost(),
      // 1.360.2 logs/conversations send raw URLs outside before_send. Remote
      // logs config can override its local off switch; veto their script loads.
      prepare_external_dependency_script: (script) =>
        /\/static\/(logs|conversations)\.js/.test(script.src) ? null : script,
      disable_conversations: true,
      // Share cookie across *.futureagi.com so UTM/session survives marketing → app
      cross_subdomain_cookie: true,
      cookie_domain: ".futureagi.com",
      mask_personal_data_properties: true,
      custom_personal_data_properties: [...AUTH_CREDENTIAL_PARAMS],
      // before_send does not see /flags or persistence writes. Seed clean
      // initial attribution and guard every later persistence save in loaded().
      save_referrer: false,
      save_campaign_params: false,

      // Autocapture — clicks, form submissions, pageviews. Never on pages that
      // frame an Omega surface (Studio, the Console).
      autocapture: { url_ignorelist: [...POSTHOG_AUTOCAPTURE_URL_IGNORELIST] },
      // Session replay
      session_recording: {
        // Local false wins over remote opt-in; our custom mask bypasses the
        // SDK's default payload scrubber, so never capture bodies or headers.
        recordBody: false,
        recordHeaders: false,
        maskAllInputs: true,
        maskTextSelector: "*",
        maskTextClass: AUTH_REPLAY_MASK_CLASS,
        // Keep DOM/attribute payloads inspectable by before_send. Installed
        // 1.360.2 otherwise gzips them first; unexpected opaque snapshots are
        // dropped by that hook. Request-level compression can still run later.
        compress_events: false,
        maskInputOptions: {
          password: true,
        },
        // 1.360.2 reads replay blocklists from REMOTE configuration, not this
        // local option. Retain the patterns for configuration compatibility;
        // do not rely on them to suppress DOM capture. Initial credential URLs
        // and blocked auth routes are explicitly disabled below.
        urlBlocklist: [
          ...(SESSION_REPLAY_URL_BLOCKLIST || []),
          ...POSTHOG_REPLAY_URL_BLOCKLIST,
        ],
        // Recorded network timings never include a server on this computer.
        maskCapturedNetworkRequestFn: posthogMaskNetworkRequest,
      },
      // Drops autocaptured events from frame pages and scrubs any connect
      // fragment or local-server URL from every event.
      before_send: posthogBeforeSend,
      // replaceState cannot clear the original PerformanceNavigationTiming URL.
      // In 1.360.2, false overrides remote web-vitals/network-timing opt-ins.
      // Keep maskCapturedNetworkRequestFn above: remote body/header recording
      // can still install the replay network plugin and observe timing entries.
      capture_performance: false,
      capture_pageleave: true,
      // SPA: capture pageview on history change (pushState/replaceState)
      capture_pageview: "history_change",
      // Feature flags — load on init
      advanced_disable_feature_flags: false,
      // posthog-js 1.360.2 session-recording.js:63–66 checks this before loading.
      disable_session_recording:
        !recordingEnabledByConfig() ||
        replayBlocked ||
        (typeof window !== "undefined" &&
          hasCredentialUrl(window.location.href)),
      loaded: (ph) => {
        preparePosthogPersistence(ph);
        // Debug mode in non-production
        if (configGlobal.CURRENT_ENVIRONMENT !== "production") {
          ph.debug();
        }
      },
      persistence: "localStorage+cookie",
      // Respect DNI opt-out in production, ignore in dev
      respect_dnt: configGlobal.CURRENT_ENVIRONMENT === "production",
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
  if (!initialized || !configGlobal.POSTHOG_KEY) return;

  const {
    id,
    email,
    name,
    organization,
    default_workspace_id,
    default_workspace_role,
    organization_role,
  } = scrubEmbedSecrets(userData);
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
      Object.keys(setOnce).length ? scrubEmbedSecrets(setOnce) : undefined,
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
    posthog.capture(
      scrubEmbedSecrets(eventName),
      scrubEmbedSecrets(properties),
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
