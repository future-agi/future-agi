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
  ONE_TIME_SECRET_PARAMS,
  TOKEN_PAGE_PATTERNS,
} from "src/utils/analytics-url";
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

// The pages in TOKEN_PAGE_PATTERNS (invitation, set-password, verification and
// shared links) name a one-time code in their path, and the query parameters
// in ONE_TIME_SECRET_PARAMS hold a one-time secret (see analytics-url.js).
// Events keep such links but never the code or secret: every text value an
// event carries (page and referrer URLs, person properties, the text and
// attributes of a clicked or copied element, the autocapture element chain)
// has each one replaced before it is sent. A link counts wherever it sits in
// the text: a full URL, a host followed by a path, or a path on its own. The
// rest of the text, other links and other query parameters (including the
// other ONE_TIME_PARAMS, which are not secrets) are sent as they are.
//
// A link can also sit percent-encoded, once or more, inside another URL's
// query value (a sign-in return path), so an encoded slash counts as a slash,
// and an encoded /, ?, # or & ends a path segment just as the plain character
// does. The router matches decoded paths, so "/%73hared/:token" opens the same
// page (see analytics-url.js): each character of a page's path, and of a
// parameter's name, may be percent-encoded too.
const ENCODED_SLASH = "(?:\\/|%(?:25)*2F)";

// One character, plain or percent-encoded at any depth, in either case.
const literalCharacter = (character) => {
  const codes = new Set(
    [character.toLowerCase(), character.toUpperCase()].map((form) =>
      form.charCodeAt(0).toString(16),
    ),
  );
  const plain = character.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  return `(?:${plain}|%(?:25)*(?:${[...codes].join("|")}))`;
};
const literalText = (text) => [...text].map(literalCharacter).join("");

// A path segment ends at /, ?, #, &, a quote, a backslash or whitespace. The
// element chain writes a double quote inside a value as \", so a segment
// there ends at the backslash.
const PATH_SEGMENT = `(?:(?!%(?:25)*(?:2F|3F|23|26))[^/?#\\s"'&\\\\])+`;

// The user id segment is kept; every other parameter segment of these pages
// holds the one-time code.
const KEPT_PATH_PARAMS = new Set([":uuid"]);
const ONE_TIME_CODE_PLACEHOLDER = "[one-time-code]";
// A shared link's code reads [shared-link]; the other pages' codes read
// [one-time-code].
const codePlaceholder = (pattern) =>
  pattern.startsWith("/shared/") ? "[shared-link]" : ONE_TIME_CODE_PLACEHOLDER;

// One expression per page. Each separator and segment is captured, so the
// replacement writes the link back with only its code segments replaced.
const TOKEN_PAGE_LINKS = TOKEN_PAGE_PATTERNS.map((pattern) => {
  const segments = pattern.split("/").filter(Boolean);
  const isCode = segments.map(
    (segment) => segment.startsWith(":") && !KEPT_PATH_PARAMS.has(segment),
  );
  const source = segments
    .map((segment) => {
      const value = segment.startsWith(":")
        ? PATH_SEGMENT
        : literalText(segment);
      return `(${ENCODED_SLASH})(${value})`;
    })
    .join("");
  const placeholder = codePlaceholder(pattern);
  return {
    link: new RegExp(source, "gi"),
    replace: (_match, ...captures) =>
      segments
        .map(
          (_segment, index) =>
            captures[2 * index] +
            (isCode[index] ? placeholder : captures[2 * index + 1]),
        )
        .join(""),
  };
});

// A one-time secret parameter after ?, & or # (plain or encoded), and its
// value. The value ends at & or # (plain or encoded), a quote, a backslash or
// whitespace; it can hold /, = and ?, which do not end it.
const ONE_TIME_PARAM_VALUE = new RegExp(
  `((?:[?&#]|%(?:25)*(?:3F|26|23))` +
    `(?:${[...ONE_TIME_SECRET_PARAMS].map(literalText).join("|")})` +
    `(?:=|%(?:25)*3D))` +
    `(?:(?!%(?:25)*(?:26|23))[^&#\\s"'\\\\])+`,
  "gi",
);
const ONE_TIME_PARAM_PLACEHOLDER = `$1${ONE_TIME_CODE_PLACEHOLDER}`;

// Stands in for a value that contains itself, which no event sent as JSON has.
const CIRCULAR_PLACEHOLDER = "[circular]";

// A replaced code reads as a placeholder that matches again and is replaced
// by itself, so text that was already replaced comes back unchanged.
const redactText = (text) =>
  TOKEN_PAGE_LINKS.reduce(
    (current, { link, replace }) => current.replace(link, replace),
    text,
  ).replace(ONE_TIME_PARAM_VALUE, ONE_TIME_PARAM_PLACEHOLDER);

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
      // The in-app conversations widget stays off on every page: its requests
      // carry the page URL and do not pass through before_send.
      disable_conversations: true,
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
      // Every event leaves with any one-time link code in its values replaced.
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
