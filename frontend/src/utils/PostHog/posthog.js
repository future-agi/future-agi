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
  nestedUrl,
  ONE_TIME_PARAM_PREFIXES,
  ONE_TIME_SECRET_PARAMS,
  PAGE_PARAMS,
  pageParamEntries,
  TOKEN_PAGE_PATTERNS,
} from "src/utils/analytics-url";
import {
  clearOrganizationFlagsPending,
  currentOrganizationGroup,
  markOrganizationFlagsPending,
} from "./organizationFlags";

// Read at call time: some test suites mock the config module without this value.
const recordingEnabledByConfig = () => CURRENT_ENVIRONMENT !== "local";
let initialized = false;
let replayBlocked = false;

// The pages in TOKEN_PAGE_PATTERNS (invitation, set-password, verification and
// shared links) name a one-time code in their path, and the query parameters
// in ONE_TIME_SECRET_PARAMS, or whose name starts with one of
// ONE_TIME_PARAM_PREFIXES, hold a one-time secret (see analytics-url.js).
// Events keep such links but never the code or secret: every text value an
// event carries (page and referrer URLs, person properties, the text and
// attributes of a clicked or copied element, the autocapture element chain)
// has each one replaced before it is sent. A link counts wherever it sits in
// the text: a full URL, a host followed by a path, or a path on its own. The
// rest of the text, other links and other query parameters (including the
// other ONE_TIME_PARAMS, which are not secrets) are sent as they are, apart
// from the values a page's own parameters hold in that page's URLs (see
// redactPageParams below).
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

// A parameter after ?, & or # (plain or encoded) whose name matches one of
// `names` (expressions), and its value. The value ends at & or # (plain or
// encoded), a quote, a backslash or whitespace; it can hold /, = and ?, which
// do not end it.
const paramValues = (names) =>
  new RegExp(
    `((?:[?&#]|%(?:25)*(?:3F|26|23))` +
      `(?:${names.join("|")})` +
      `(?:=|%(?:25)*3D))` +
      `(?:(?!%(?:25)*(?:26|23))[^&#\\s"'\\\\])+`,
    "gi",
  );

// One character of a parameter name after a one-time prefix: a plain one
// other than =, ?, &, #, %, a quote, a backslash or whitespace, or an encoded
// one (% and two hex digits) other than an encoded =, ?, & or #. An encoded
// character is read as one unit, so each character of a long name is read
// only once.
const PARAM_NAME_CHARACTER = [
  `[^=?&#%\\s"'\\\\]`,
  `(?!%(?:25)*(?:3D|3F|26|23))%[0-9A-F]{2}`,
].join("|");

// A one-time secret parameter and its value: a name in ONE_TIME_SECRET_PARAMS,
// or one that starts with one of ONE_TIME_PARAM_PREFIXES right after the ?, &
// or # (so "my_onboarding_token" does not count).
const ONE_TIME_PARAM_VALUE = paramValues([
  ...[...ONE_TIME_SECRET_PARAMS].map(literalText),
  ...ONE_TIME_PARAM_PREFIXES.map((prefix) =>
    `${literalText(prefix)}(?:${PARAM_NAME_CHARACTER})*`,
  ),
]);
const ONE_TIME_PARAM_PLACEHOLDER = `$1${ONE_TIME_CODE_PLACEHOLDER}`;

// A text that is one URL as a whole, such as a page or referrer URL property:
// a path, or an address with a scheme and a host, without whitespace.
const WHOLE_URL = /^(?:\/|[a-z][a-z0-9+.-]*:\/\/)\S*$/i;
const URL_BASE = "https://posthog-url.invalid";

// One expression per PAGE_PARAMS entry, for the values of its params, built
// from analytics-url.js when this module loads.
const PAGE_PARAM_VALUES = new Map(
  PAGE_PARAMS.map((entry) => [
    entry,
    paramValues(entry.params.map(literalText)),
  ]),
);

// The PAGE_PARAMS entries of the page `href` opens; none when it does not
// parse.
const pageEntriesOf = (href) => {
  try {
    return pageParamEntries(new URL(href, URL_BASE).pathname);
  } catch {
    return [];
  }
};

// `text` with the values of the params of `entries` replaced.
const maskPageParams = (text, entries) =>
  entries.reduce(
    (current, entry) =>
      current.replace(PAGE_PARAM_VALUES.get(entry), ONE_TIME_PARAM_PLACEHOLDER),
    text,
  );

// A parameter's value as written in a URL. When it holds a URL (read as
// URLSearchParams and nestedUrl in analytics-url.js read it, so up to two
// decodes), that URL's page params are masked by its own path. The value
// keeps its encoding: only the masked values change.
const maskNestedValue = (raw) => {
  const nested = nestedUrl(new URLSearchParams(`v=${raw}`).get("v"));
  return nested ? maskPageParams(raw, pageEntriesOf(nested.url)) : raw;
};

// A query or fragment's "a=1&b=2", each value through maskNestedValue.
const maskNestedParams = (params) =>
  params
    .split("&")
    .map((pair) => {
      const valueAt = pair.indexOf("=") + 1;
      if (!valueAt) return pair;
      return pair.slice(0, valueAt) + maskNestedValue(pair.slice(valueAt));
    })
    .join("&");

// `text` from index `start` on through maskNestedParams.
const maskNestedParamsFrom = (text, start) =>
  text.slice(0, start) + maskNestedParams(text.slice(start));

// URLs in the query and fragment values of `text` (one URL), as above. A
// fragment with its own query ("#tab?returnTo=...") has that query read.
const maskNestedUrls = (text) => {
  const hashAt = text.indexOf("#");
  const address = hashAt < 0 ? text : text.slice(0, hashAt);
  const queryAt = address.indexOf("?");
  const query =
    queryAt < 0 ? address : maskNestedParamsFrom(address, queryAt + 1);
  if (hashAt < 0) return query;
  const fragment = text.slice(hashAt + 1);
  const fragmentQueryAt = fragment.indexOf("?");
  const fragmentStart =
    fragmentQueryAt >= 0 && !/[=&]/.test(fragment.slice(0, fragmentQueryAt))
      ? fragmentQueryAt + 1
      : 0;
  return `${query}#${maskNestedParamsFrom(fragment, fragmentStart)}`;
};

// Some parameters hold a one-time value only on the page that receives them
// (every entry of PAGE_PARAMS in analytics-url.js), e.g. request_id, code and
// state on the MCP authorization routes, also under a path prefix; code,
// state, c and token on the sign-in callbacks; code and state on the GitHub
// install return. In a text that is one URL of such a page their values are
// replaced, and so are those of such a page's URL held in one of its query or
// fragment values (a sign-in returnTo); the same names on any other page are
// sent as they are.
const redactPageParams = (text) => {
  if (!WHOLE_URL.test(text)) return text;
  return maskPageParams(maskNestedUrls(text), pageEntriesOf(text));
};

// Stands in for a value that contains itself, which no event sent as JSON has.
const CIRCULAR_PLACEHOLDER = "[circular]";

// A replaced code reads as a placeholder that matches again and is replaced
// by itself, so text that was already replaced comes back unchanged.
const redactText = (text) =>
  redactPageParams(
    TOKEN_PAGE_LINKS.reduce(
      (current, { link, replace }) => current.replace(link, replace),
      text,
    ).replace(ONE_TIME_PARAM_VALUE, ONE_TIME_PARAM_PLACEHOLDER),
  );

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
