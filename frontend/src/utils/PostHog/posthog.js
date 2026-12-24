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
  REPLAY_BLOCK_CLASS,
  REPLAY_MASK_INPUT_TYPES,
  SESSION_REPLAY_URL_BLOCKLIST,
} from "src/utils/sessionReplayPolicy";
import {
  hasVisitedTokenReplayPath,
  noteSentryReplayPath,
} from "src/utils/saml-telemetry-urls";
import { withoutDocumentAddresses } from "src/utils/replay-link-events";
import {
  isEmbedFramePath,
  LOCAL_SERVER_ORIGIN,
  REDACTED_LOCAL_SERVER,
  SHARE_TOKEN_RULE,
} from "src/sections/omega/embed/telemetry/guard";
import {
  POSTHOG_AUTH_FAST_CHECK,
  POSTHOG_AUTH_URL_RULES,
} from "src/sections/omega/embed/telemetry/auth-url-rules";
import { POSTHOG_AUTOCAPTURED_EVENTS } from "src/sections/omega/embed/telemetry/sdk-guards";
import {
  analyticsUrl,
  MAX_DEPTH,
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
import { Events } from "src/utils/Mixpanel/EventNames";
import { apiErrorEventProperties } from "src/utils/apiErrorProperties";
import { currentApiErrorPageTemplate } from "src/utils/apiErrorTemplates";
import { AUTH_OUTCOME_PROPERTIES } from "src/utils/authOutcomeEvents";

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

// Every parameter segment of these pages (encoded user id and one-time code)
// is replaced so multi-segment verification and invitation paths are
// normalized consistently with analytics-url.js.
const ONE_TIME_CODE_PLACEHOLDER = "[one-time-code]";
// A shared link's code reads [shared-link]; the other pages' codes read
// [one-time-code].
const codePlaceholder = (pattern) =>
  pattern.startsWith("/shared/") ? "[shared-link]" : ONE_TIME_CODE_PLACEHOLDER;

// One expression per page. Each separator and segment is captured, so the
// replacement writes the link back with every parameter segment replaced.
const TOKEN_PAGE_LINKS = TOKEN_PAGE_PATTERNS.map((pattern) => {
  const segments = pattern.split("/").filter(Boolean);
  const isCode = segments.map((segment) => segment.startsWith(":"));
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
  ...ONE_TIME_PARAM_PREFIXES.map(
    (prefix) => `${literalText(prefix)}(?:${PARAM_NAME_CHARACTER})*`,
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
const BARE_HOST_URL = /^[a-z0-9-]+(?:\.[a-z0-9-]+)+(?::\d+)?\//i;

const pageEntriesOf = (href) => {
  try {
    const candidate =
      !href.startsWith("/") &&
      !/^[a-z][a-z0-9+.-]*:\/\//i.test(href) &&
      BARE_HOST_URL.test(href)
        ? `https://${href}`
        : href;
    return pageParamEntries(new URL(candidate, URL_BASE).pathname);
  } catch {
    return [];
  }
};

// A parameter's value as URLSearchParams reads it.
const formValue = (raw) => new URLSearchParams(`v=${raw}`).get("v");

// The value of a hex digit, from its character code; -1 for another one.
const hexDigit = (code) => {
  if (code >= 48 && code <= 57) return code - 48;
  const lower = code | 32;
  return lower >= 97 && lower <= 102 ? lower - 87 : -1;
};

// A view is a text read from the original text: `at[i]` is where its
// character i starts in the original, and `at[text.length]` where it ends,
// so a part of the view can be replaced in the original. A view whose `at`
// is null is the original text itself.
const positionIn = (view, index) => (view.at ? view.at[index] : index);

const viewPart = (view, start, end) => ({
  text: view.text.slice(start, end),
  at: view.at
    ? view.at.slice(start, end + 1)
    : Array.from({ length: end - start + 1 }, (_, index) => start + index),
});

// `view` with each %XX of an ASCII character decoded once, as URLSearchParams
// decodes a value. Other characters stay as they are, which keeps every
// separator where it was.
const decodeOnce = (view) => {
  const { text } = view;
  const characters = [];
  const at = [];
  let index = 0;
  while (index < text.length) {
    at.push(positionIn(view, index));
    const escape = text.charCodeAt(index) === 37;
    const high = escape ? hexDigit(text.charCodeAt(index + 1)) : -1;
    const ascii = high >= 0 && high < 8;
    const low = ascii ? hexDigit(text.charCodeAt(index + 2)) : -1;
    if (low >= 0) {
      characters.push(String.fromCharCode(high * 16 + low));
      index += 3;
    } else {
      characters.push(text[index]);
      index += 1;
    }
  }
  at.push(positionIn(view, text.length));
  return { text: characters.join(""), at };
};

// Calls visit(valueStart, valueEnd) for each value of the query and the
// fragment of `text` (one URL), split on & and = as URLSearchParams splits
// them.
const forEachValue = (text, visit) => {
  const hashAt = text.indexOf("#");
  const addressEnd = hashAt < 0 ? text.length : hashAt;
  const queryAt = text.indexOf("?");
  const parts = [];
  if (queryAt >= 0 && queryAt < addressEnd) {
    parts.push([queryAt + 1, addressEnd]);
  }
  if (hashAt >= 0) parts.push([hashAt + 1, text.length]);
  parts.forEach(([start, end]) => {
    const pairs = text.slice(start, end).split("&");
    let pairStart = start;
    pairs.forEach((pair) => {
      const equals = pair.indexOf("=");
      if (equals >= 0) visit(pairStart + equals + 1, pairStart + pair.length);
      pairStart += pair.length + 1;
    });
  });
};

// Adds to `masks`, as [start, end) ranges of `original`, the values to mask
// in `view`, a URL found `depth` levels down in `original` (0 is `original`
// itself): the values of its page's own params (PAGE_PARAMS), found in the
// part of `original` it was read from. In each value that holds a URL (read
// as nestedUrl in analytics-url.js reads it, so after up to two decodes),
// that URL's are found the same way, down to MAX_DEPTH levels; a URL value
// found deeper is masked whole, as analytics-url.js removes it.
const collectMasks = (original, view, depth, masks) => {
  const start = positionIn(view, 0);
  const part = original.slice(start, positionIn(view, view.text.length));
  pageEntriesOf(view.text).forEach((entry) => {
    for (const match of part.matchAll(PAGE_PARAM_VALUES.get(entry))) {
      const valueStart = start + match.index + match[1].length;
      masks.push([valueStart, start + match.index + match[0].length]);
    }
  });
  forEachValue(view.text, (valueStart, valueEnd) => {
    const value = view.text.slice(valueStart, valueEnd);
    const nested = nestedUrl(formValue(value));
    if (!nested) return;
    if (depth >= MAX_DEPTH) {
      masks.push([positionIn(view, valueStart), positionIn(view, valueEnd)]);
      return;
    }
    let inner = decodeOnce(viewPart(view, valueStart, valueEnd));
    if (nested.encodedAgain) inner = decodeOnce(inner);
    collectMasks(original, inner, depth + 1, masks);
  });
  const hashAt = view.text.indexOf("#");
  if (hashAt >= 0) {
    const route = view.text.slice(hashAt).match(/^#(!?)(\/.*)$/s);
    if (route) {
      const routeStart = hashAt + 1 + route[1].length;
      if (depth >= MAX_DEPTH) {
        masks.push([
          positionIn(view, routeStart),
          positionIn(view, view.text.length),
        ]);
      } else {
        collectMasks(
          original,
          viewPart(view, routeStart, view.text.length),
          depth + 1,
          masks,
        );
      }
    }
  }
};

// `text` with each range of `masks` replaced. Ranges that overlap (a value
// masked for its own page and again inside a URL found in it) are joined.
const applyMasks = (text, masks) => {
  const parts = [];
  let from = 0;
  masks.sort((first, second) => first[0] - second[0]);
  masks.forEach(([start, end]) => {
    if (start < from) {
      from = Math.max(from, end);
      return;
    }
    parts.push(text.slice(from, start), ONE_TIME_CODE_PLACEHOLDER);
    from = end;
  });
  parts.push(text.slice(from));
  return parts.join("");
};

// One URL with the values of its page's own params masked, and those of the
// URLs its values hold (collectMasks). Only the masked values change; the
// rest keeps its encoding.
const maskUrl = (url) => {
  if (!url.includes("?") && !url.includes("#")) return url;
  const masks = [];
  collectMasks(url, { text: url, at: null }, 0, masks);
  return applyMasks(url, masks);
};

// A URL inside a longer text: an element's href value in the autocapture
// element chain (href="..." or attr__href="..."), or a path or an address
// with a scheme at the start of the text or after whitespace, a quote, =, a
// bracket, a comma or a semicolon, up to the next whitespace, quote,
// backslash or angle bracket. One pass over the text finds them all.
const URL_IN_TEXT =
  /(href=")([^"\\]*)|(^|[\s"'`=(<>[,;])((?:\/|[a-z][a-z0-9+.-]*:\/\/|[a-z0-9-]+(?:\.[a-z0-9-]+)+(?::\d+)?\/)[^\s"'`\\<>]*)/gi;

// Some parameters hold a one-time value only on the page that receives them
// (every entry of PAGE_PARAMS in analytics-url.js), e.g. request_id, code and
// state on the MCP authorization routes, also under a path prefix; code,
// state, c and token on the sign-in callbacks; code and state on the GitHub
// install return. In a URL of such a page their values are replaced, and so
// are those of such a page's URL held in one of its query or fragment values
// (a sign-in returnTo, at any depth up to MAX_DEPTH). A text is read as one
// URL when it is one as a whole (a page or referrer URL property), and
// otherwise each URL inside it is (an href in the element chain, a link in
// an element's text); the same names on any other page are sent as they are.
const redactPageParams = (text) => {
  if (!text.includes("?") && !text.includes("#")) return text;
  if (WHOLE_URL.test(text)) return maskUrl(text);
  return text.replace(URL_IN_TEXT, (_match, key, href, before, url) =>
    key === undefined ? before + maskUrl(url) : key + maskUrl(href),
  );
};

// Stands in for a value that contains itself, which no event sent as JSON has.
const CIRCULAR_PLACEHOLDER = "[circular]";

// The Omega values the replacements above do not know, from the Omega
// telemetry guard (sections/omega/embed/telemetry/guard.js): a public
// receipt's share token (a Console remix link,
// /dashboard/console/remix/<token>, and a sign-in returnTo= holding it) and
// the address of a server on this computer (a local Studio or Console). The
// Studio connect link's connect= and t= values are already one-time secret
// parameters (analytics-url.js).
const redactOmegaLinks = (text) => {
  const base = text
    .replace(SHARE_TOKEN_RULE.regex, SHARE_TOKEN_RULE.replacement)
    .replace(LOCAL_SERVER_ORIGIN, (origin) =>
      typeof window !== "undefined" &&
      origin.toLowerCase() === window.location.origin.toLowerCase()
        ? origin
        : REDACTED_LOCAL_SERVER,
    );
  if (!POSTHOG_AUTH_FAST_CHECK.test(base)) return base;
  return POSTHOG_AUTH_URL_RULES.reduce(
    (current, { regex, replacement }) => current.replace(regex, replacement),
    base,
  );
};

// A replaced code reads as a placeholder that matches again and is replaced
// by itself, so text that was already replaced comes back unchanged.
const redactText = (text) =>
  redactOmegaLinks(
    redactPageParams(
      TOKEN_PAGE_LINKS.reduce(
        (current, { link, replace }) => current.replace(link, replace),
        text,
      ).replace(ONE_TIME_PARAM_VALUE, ONE_TIME_PARAM_PLACEHOLDER),
    ),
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

// The page an event was captured on, from its own properties.
const eventPathname = (event) => {
  const properties = event?.properties || {};
  if (typeof properties.$pathname === "string") return properties.$pathname;
  if (typeof properties.$current_url === "string") {
    try {
      return new URL(properties.$current_url).pathname;
    } catch {
      return "";
    }
  }
  return typeof window === "undefined" ? "" : window.location.pathname;
};

// Pages that frame an Omega surface (Studio, the Console) are never
// autocaptured: clicks, rage and dead clicks and copies there are dropped.
const isFramePageAutocapture = (event) =>
  POSTHOG_AUTOCAPTURED_EVENTS.includes(event?.event) &&
  isEmbedFramePath(eventPathname(event));

// Pages whose browser tab title includes a record name or identifier.
// PostHog receives a fixed page name while the browser tab title stays as-is.
const DYNAMIC_TITLE_ROUTES = [
  { pattern: /^\/dashboard\/users\/[^/]+(?:\/|$)/, title: "User Details" },
  {
    pattern: /^\/dashboard\/observe\/[^/]+\/trace\/[^/]+(?:\/|$)/,
    title: "Trace",
  },
  {
    pattern: /^\/dashboard\/observe\/[^/]+\/voice\/[^/]+(?:\/|$)/,
    title: "Voice call",
  },
  {
    pattern: /^\/dashboard\/develop\/[^/]+(?:\/|$)/,
    title: "Dataset",
  },
  {
    pattern: /^\/dashboard\/models\/[^/]+\/datasets\/[^/]+(?:\/|$)/,
    title: "Dataset Detail",
  },
  {
    pattern: /^\/dashboard\/models\/[^/]+\/optimize\/[^/]+(?:\/|$)/,
    title: "Optimize Detail",
  },
  {
    pattern: /^\/dashboard\/agents\/connected\/[^/]+(?:\/|$)/,
    title: "Agents",
  },
  { pattern: /^\/dashboard\/falcon-ai\/[^/]+(?:\/|$)/, title: "Falcon AI" },
  { pattern: /^\/shared(?:\/|$)/, title: "Shared View" },
];

const DYNAMIC_TITLE_PATTERNS = [
  { pattern: /^.+ - User Details$/, title: "User Details" },
  { pattern: /^Trace — .+$/, title: "Trace" },
  { pattern: /^Voice call — .+$/, title: "Voice call" },
  {
    pattern: /^(?:Row \d+|New row) · .+ · Future AGI$/,
    title: "Dataset Row",
  },
  {
    pattern: /^.+ · (?:Data|Experiments|Summary|Optimization) · Future AGI$/,
    title: "Dataset",
  },
  { pattern: /^Compare · .+ · Future AGI$/, title: "Dataset" },
  { pattern: /^.+ \| Chat$/, title: "Chat" },
  {
    pattern:
      /^Shared (?:dataset|Trace|Dashboard|Project|Issue|Session|Chat|Voice Call) — .*$/,
    title: "Shared View",
  },
  { pattern: /^.+ · Deployments$/, title: "Deployments" },
  { pattern: /^.+ · Sandboxes$/, title: "Sandboxes" },
  { pattern: /^Agent · .+$/, title: "Agent" },
  { pattern: /^.+ · Models$/, title: "Model" },
  { pattern: /^.+ \| Webhooks$/, title: "Webhooks" },
  { pattern: /^.+ · Agents$/, title: "Agents" },
];

const MAX_SANITIZED_TITLE_CACHE = 100;
// Remember raw record titles that were sanitized so multi-hop SPA redirects
// (A -> B -> <Navigate replace> -> C) still strip A's stale document.title
// even after $prev_pageview_pathname advances to B.
const sanitizedTitleCache = new Map();

const rememberSanitizedTitle = (rawTitle, fixedTitle) => {
  if (!rawTitle || rawTitle === fixedTitle) return;
  if (sanitizedTitleCache.has(rawTitle)) {
    sanitizedTitleCache.delete(rawTitle);
  } else if (sanitizedTitleCache.size >= MAX_SANITIZED_TITLE_CACHE) {
    const oldestKey = sanitizedTitleCache.keys().next().value;
    sanitizedTitleCache.delete(oldestKey);
  }
  sanitizedTitleCache.set(rawTitle, fixedTitle);
};

export const sanitizePageTitle = (title, pathname = "", prevPathname = "") => {
  if (typeof title !== "string" || !title) return title;
  const titleMatch = DYNAMIC_TITLE_PATTERNS.find(({ pattern }) =>
    pattern.test(title),
  );
  if (titleMatch) {
    rememberSanitizedTitle(title, titleMatch.title);
    return titleMatch.title;
  }
  for (const candidate of [pathname, prevPathname]) {
    if (typeof candidate === "string" && candidate) {
      const routeMatch = DYNAMIC_TITLE_ROUTES.find(({ pattern }) =>
        pattern.test(candidate),
      );
      if (routeMatch) {
        rememberSanitizedTitle(title, routeMatch.title);
        return routeMatch.title;
      }
    }
  }
  const cached = sanitizedTitleCache.get(title);
  return cached ?? title;
};

export const withoutRecordTitles = (event) => {
  if (!event || typeof event !== "object") return event;
  const props = event.properties;
  if (!props || typeof props !== "object") return event;
  const hasTitle = typeof props.title === "string";
  const hasDollarTitle = typeof props.$title === "string";
  if (!hasTitle && !hasDollarTitle) return event;
  const pathname = eventPathname(event);
  const prevPathname =
    typeof props.$prev_pageview_pathname === "string"
      ? props.$prev_pageview_pathname
      : "";
  const nextTitle = hasTitle
    ? sanitizePageTitle(props.title, pathname, prevPathname)
    : props.title;
  const nextDollarTitle = hasDollarTitle
    ? sanitizePageTitle(props.$title, pathname, prevPathname)
    : props.$title;
  if (nextTitle === props.title && nextDollarTitle === props.$title) {
    return event;
  }
  return {
    ...event,
    properties: {
      ...props,
      ...(hasTitle ? { title: nextTitle } : {}),
      ...(hasDollarTitle ? { $title: nextDollarTitle } : {}),
    },
  };
};

const API_ERROR_SDK_PROPERTIES = [
  // Actor and group attribution.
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
  // Copy PostHog project routing token via property access rather than a quoted
  // key literal so posthog.js keeps no quoted one-time URL parameter names.
  if (source.token !== undefined) properties.token = source.token;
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
  authOutcomePageId ??=
    globalThis.crypto?.randomUUID?.() ??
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
const LIBRARY_URL_PROPERTIES = [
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

const scrubLibraryUrlProperties = (properties) => {
  if (!properties || typeof properties !== "object") return properties;
  let result = properties;
  LIBRARY_URL_PROPERTIES.forEach((key) => {
    if (!(key in properties)) return;
    const value = scrubLibrarySearchUrl(properties[key]);
    if (value !== properties[key]) result = { ...result, [key]: value };
  });
  return result;
};

// Drops the Skills library's search text from URL properties: returns the same
// event when nothing changed.
export const scrubLibrarySearch = (event) => {
  if (!event || typeof event !== "object") return event;
  let result = event;
  ["properties", "$set", "$set_once"].forEach((key) => {
    const value = scrubLibraryUrlProperties(event[key]);
    if (value !== event[key]) result = { ...result, [key]: value };
  });
  return result;
};

// The before_send hook: stored values first, then the event itself.
const beforeSend = (event) => {
  keepSharedTokensOutOfStoredValues();
  if (isFramePageAutocapture(event)) return null;
  const filtered = filterAnalyticsPayload(event);
  if (!filtered) return null;
  if (
    filtered.event === Events.apiError ||
    AUTH_OUTCOME_PROPERTIES.has(filtered.event)
  ) {
    return filtered;
  }
  return scrubLibrarySearch(
    withoutRecordTitles(
      withoutDocumentAddresses(withoutSharedTokens(filtered)),
    ),
  );
};

const isReplayBlockedLocation = (href, pathname) => {
  if (isSessionReplayBlockedPath(pathname)) return true;
  // Pages that frame an Omega surface are never replayed.
  if (isEmbedFramePath(pathname)) return true;
  if (typeof href === "string" && href.length > 0) {
    if (
      typeof window !== "undefined" &&
      typeof window.__analyticsUrlAllowed === "function" &&
      !window.__analyticsUrlAllowed(href)
    ) {
      return true;
    }
    if (analyticsUrl(href) !== href) return true;
  }
  return false;
};

export const syncPostHogReplay = (pathname) => {
  // Once a one-time link page was shown, stay off until the next page load.
  // The path is noted here too (repeat calls are harmless), before any early
  // return, so the check does not depend on the caller's order.
  noteSentryReplayPath(pathname);
  if (!initialized || !recordingEnabledByConfig()) return;
  const blocked =
    isReplayBlockedLocation(window.location.href, pathname) ||
    hasVisitedTokenReplayPath();
  if (blocked === replayBlocked) return;

  // Start and stop need not line up with the recorder script loading or with
  // pushState, so the masking in session_recording below is what keeps
  // replay-blocked pages and credential fields out of replay. A URL blocklist
  // only takes effect when it is set in the PostHog project's replay settings.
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
    replayBlocked = isReplayBlockedLocation(
      window.location.href,
      window.location.pathname,
    );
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
        // Never record network requests, headers, or bodies in session replay.
        recordHeaders: false,
        recordBody: false,
        maskNetworkRequestFn: () => null,
        // maskReplayInput decides per input value as it is recorded: passwords
        // everywhere, credential inputs carrying AUTH_REPLAY_MASK_CLASS, and
        // all values on replay-blocked pages (authentication, shared, and other
        // mandatory blocked routes) are masked; other values are recorded as
        // before.
        maskInputOptions: REPLAY_MASK_INPUT_TYPES,
        maskInputFn: maskReplayInput,
        // Text inside replay-masked roots (authentication pages, credential
        // inputs, and toasts raised on pages replay must not show) is masked.
        // This is the SDK default class, so a project-level text mask selector
        // still applies.
        maskTextClass: AUTH_REPLAY_MASK_CLASS,
        blockClass: REPLAY_BLOCK_CLASS,
        // Takes effect only when the PostHog project's replay settings set a
        // URL blocklist; kept for that setting.
        urlBlocklist: SESSION_REPLAY_URL_BLOCKLIST,
      },
      // Capture web vitals without recording network requests in session replay
      capture_performance: {
        network_timing: false,
        web_vitals: true,
      },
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
