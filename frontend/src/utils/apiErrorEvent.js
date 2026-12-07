import { HOST_API, POSTHOG_HOST } from "src/config-global";
import { Events } from "./Mixpanel/EventNames";
import { trackEvent } from "./Mixpanel/mixpanel";
import { declaredApiErrorCode } from "./apiErrorProperties";
import {
  apiRouteTemplate,
  currentApiErrorPageTemplate,
} from "./apiErrorTemplates";

export {
  apiRouteTemplate,
  apiErrorPageTemplate,
  setApiErrorPageRoutes,
} from "./apiErrorTemplates";

// At most one api_error event for an API request that finally fails, after any token
// refresh or retry. The event describes the request by templates only:
// - route: the path template of the matching entry in the generated API
//   catalogue, each parameter as {id}. Every segment must match a literal at
//   that position of a declared route or a parameter there; other origins,
//   paths and unsupported templates are reported as "unmatched".
// - page: the template of the router entry the app is showing.
// Request bodies, headers and parameters are never read. Of the response body
// only the backend's error_code is read, and only when the response came
// from the API itself.
//
// Configuration values and the catalogue are read on first use, never at
// import time.

const UNMATCHED = "unmatched";
const DEFAULT_COLLECTOR = "https://us.i.posthog.com";
const METHODS = new Set(["get", "post", "put", "patch", "delete"]);
const TRANSPORT_CODES = new Set(["ERR_NETWORK", "ECONNABORTED", "ETIMEDOUT"]);
// api_error uses a persistent analytics ID. Do not link pre-authentication
// attempts to a later session; match exact templates so refresh stays in scope.
const PRE_AUTH_ROUTES = new Set([
  "/accounts/token/",
  "/accounts/signup/",
  "/accounts/aws-marketplace/signup/",
  "/accounts/gcp-marketplace/signup/",
  "/accounts/password-reset-initiate/",
  "/accounts/password-reset-confirm/{id}/{id}/",
  "/accounts/activate/{id}/{id}/",
  "/accounts/accept-invitation/{id}/{id}/",
  "/saml2_auth/login/",
  "/saml2_auth/idp-login/",
  "/accounts/2fa/verify/totp/",
  "/accounts/2fa/verify/recovery/",
  "/accounts/2fa/verify/passkey/options/",
  "/accounts/2fa/verify/passkey/",
  "/accounts/passkey/authenticate/options/",
  "/accounts/passkey/authenticate/verify/",
  // Region config loads on the sign-in and sign-up pages before credentials.
  "/accounts/config/",
  "/accounts/aws-marketplace/verify-token/",
  "/accounts/gcp-marketplace/verify-token/",
  "/accounts/aws-marketplace/launch-software/",
  "/saml2_auth/acs/",
  "/saml2_auth/auth/callback/",
  "/saml2_auth/complete/",
  "/saml2_auth/github/callback/",
  "/saml2_auth/microsoft/callback/",
]);
const CLIENT_ERROR_SAMPLE_RATE = 0.25;
const WINDOW_MS = 60_000;
const PER_KEY_LIMIT = 5;
const GLOBAL_LIMIT = 30;
const MAX_KEYS = 200;

const sentByKey = new Map();
let currentWindow;
let sentInWindow = 0;
let droppedCount = 0;

function canSendApiError(key, now) {
  const windowNumber = Math.floor(now / WINDOW_MS);
  if (windowNumber !== currentWindow) {
    // All keys expire together; unreported drops survive the window.
    sentByKey.clear();
    currentWindow = windowNumber;
    sentInWindow = 0;
  }
  return (
    sentInWindow < GLOBAL_LIMIT && (sentByKey.get(key) ?? 0) < PER_KEY_LIMIT
  );
}

function recordApiErrorSent(key) {
  const sent = sentByKey.get(key) ?? 0;
  if (!sent && sentByKey.size >= MAX_KEYS) {
    sentByKey.delete(sentByKey.keys().next().value);
  }
  sentByKey.set(key, sent + 1);
  sentInWindow += 1;
  droppedCount = 0;
}

// Set on the request config by the request interceptor (a plain key, so axios
// copies it onto the config of a retried request).
export const API_ERROR_STARTED_AT = "_apiErrorStartedAt";

// Paths below this prefix relay another service's response, so an error_code
// in their body was not issued by this backend. Checked on the request path
// itself, so a path that matches no template is covered too.
const PASS_THROUGH_PATH_PREFIX = "/simulate/api/harness/ingress/";

const isPlainObject = (value) =>
  Object.prototype.toString.call(value) === "[object Object]";

// ----------------------------------------------------------------------
// Request and response origin

// The URL axios requests: baseURL + url unless url is absolute (axios
// buildFullPath). Only these config fields are read.
function requestUrl(config) {
  const url = config?.url;
  if (typeof url !== "string") return null;
  const { baseURL } = config;
  const absolute = /^([a-z][a-z\d+\-.]*:)?\/\//i.test(url);
  const full =
    typeof baseURL === "string" &&
    baseURL &&
    (!absolute || config.allowAbsoluteUrls === false)
      ? url
        ? `${baseURL.replace(/\/?\/$/, "")}/${url.replace(/^\/+/, "")}`
        : baseURL
      : url;
  try {
    return new URL(full, window.location.origin);
  } catch {
    return null;
  }
}

const mountOf = (base) => ({
  origin: base.origin,
  path: base.pathname.replace(/\/+$/, ""),
});

// The path of `url` below `mount`, or null when `url` is on another origin or
// outside the mount. Compared on the raw (encoded) path, segment by segment.
function pathBelow(url, mount) {
  if (url.origin !== mount.origin) return null;
  const { pathname } = url;
  if (!mount.path) return pathname;
  if (pathname === mount.path) return "/";
  return pathname.startsWith(`${mount.path}/`)
    ? pathname.slice(mount.path.length)
    : null;
}

const apiMount = () => mountOf(new URL(HOST_API, window.location.origin));

// The analytics collector. On the API origin with no path of its own it
// cannot be told apart from the API, so nothing is excluded then.
function isCollector(url, api) {
  const collector = mountOf(
    new URL(POSTHOG_HOST || DEFAULT_COLLECTOR, window.location.origin),
  );
  if (!collector.path && collector.origin === api.origin) return false;
  return pathBelow(url, collector) !== null;
}

// After a redirect XHR reports the final address; the response must still be
// the API's own.
function responseFromApi(error, api) {
  if (!error?.response) return false;
  const finalUrl = error.request?.responseURL;
  if (typeof finalUrl !== "string" || !finalUrl) return true;
  try {
    return pathBelow(new URL(finalUrl), api) !== null;
  } catch {
    return false;
  }
}

// The backend puts error_code at the top level, or inside `result` for
// errors raised with an explicit code. Nothing else in the body is read.
function backendErrorCode(response) {
  const data = response?.data;
  if (!isPlainObject(data)) return "none";
  let code = data.error_code;
  if (code === undefined && isPlainObject(data.result)) {
    code = data.result.error_code;
  }
  if (code === undefined || code === null) return "none";
  return declaredApiErrorCode(code);
}

// ----------------------------------------------------------------------
// Event

/**
 * Sends api_error for an axios error that is the request's final outcome.
 * Samples 5xx and transport failures at 1 and 4xx at 0.25. Cancelled requests,
 * collector requests and failures without a status or transport code send nothing.
 * In each fixed minute, captures up to 5 events per route/method/status/transport
 * and 30 overall. The next successful capture reports drops since the last send;
 * there is no timer, so drops are not reported if no later event is sent.
 */
export function trackApiError(error) {
  const code = error?.code;
  if (code === "ERR_CANCELED") return;
  const response = error?.response;
  const status = Number.isInteger(response?.status) ? response.status : 0;
  const transportCode =
    code || (!response && error?.request ? "ERR_NETWORK" : undefined);
  const transport = TRANSPORT_CODES.has(transportCode) ? transportCode : "none";

  let sampleRate;
  if (transport !== "none" || (status >= 500 && status <= 599)) sampleRate = 1;
  else if (status >= 400 && status <= 499) {
    sampleRate = CLIENT_ERROR_SAMPLE_RATE;
  } else return;

  const config = error?.config;
  const url = requestUrl(config);
  const api = apiMount();
  if (url && isCollector(url, api)) return;
  if (sampleRate < 1 && !(Math.random() < sampleRate)) return;

  const apiPath = url ? pathBelow(url, api) : null;
  const route = apiPath === null ? UNMATCHED : apiRouteTemplate(apiPath);
  if (PRE_AUTH_ROUTES.has(route)) return;
  const requestMethod =
    typeof config?.method === "string" ? config.method.toLowerCase() : "";
  const method = METHODS.has(requestMethod) ? requestMethod : "other";
  const now = performance.now();
  const key = `${route}|${method}|${status}|${transport}`;
  if (!canSendApiError(key, now)) {
    droppedCount = Math.min(droppedCount + 1, Number.MAX_SAFE_INTEGER);
    return;
  }

  const errorCode =
    apiPath !== null &&
    !apiPath.startsWith(PASS_THROUGH_PATH_PREFIX) &&
    responseFromApi(error, api)
      ? backendErrorCode(response)
      : "none";
  const startedAt = config?.[API_ERROR_STARTED_AT];

  const captured = trackEvent(Events.apiError, {
    route,
    method,
    status_code: status,
    transport_code: transport,
    error_code: errorCode,
    duration_ms: Number.isFinite(startedAt)
      ? Math.max(0, Math.round(now - startedAt))
      : 0,
    page: currentApiErrorPageTemplate(window.location.pathname),
    sample_rate: sampleRate,
    dropped_count: droppedCount,
  });
  if (captured) recordApiErrorSent(key);
}
