import { HOST_API, POSTHOG_HOST } from "src/config-global";
import { Events } from "./Mixpanel/EventNames";
import { trackEvent } from "./Mixpanel/mixpanel";
import {
  apiRouteTemplate,
  currentApiErrorPageTemplate,
} from "./apiErrorTemplates";

export {
  apiRouteTemplate,
  apiErrorPageTemplate,
  setApiErrorPageRoutes,
} from "./apiErrorTemplates";

// One api_error event for an API request that finally fails, after any token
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
const ERROR_CODE = /^[A-Z0-9_]{1,64}$/;
const CLIENT_ERROR_SAMPLE_RATE = 0.25;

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
  return typeof code === "string" && ERROR_CODE.test(code) ? code : "other";
}

// ----------------------------------------------------------------------
// Event

/**
 * Sends api_error for an axios error that is the request's final outcome.
 * Every 5xx, network and timeout failure is sent; a 4xx is sent with
 * probability 0.25. Cancelled requests, requests to the analytics collector
 * and failures without a status or transport code send nothing.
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
  const errorCode =
    apiPath !== null &&
    !apiPath.startsWith(PASS_THROUGH_PATH_PREFIX) &&
    responseFromApi(error, api)
      ? backendErrorCode(response)
      : "none";
  const method =
    typeof config?.method === "string" ? config.method.toLowerCase() : "";
  const startedAt = config?.[API_ERROR_STARTED_AT];

  trackEvent(Events.apiError, {
    route,
    method: METHODS.has(method) ? method : "other",
    status_code: status,
    transport_code: transport,
    error_code: errorCode,
    duration_ms: Number.isFinite(startedAt)
      ? Math.max(0, Math.round(performance.now() - startedAt))
      : 0,
    page: currentApiErrorPageTemplate(window.location.pathname),
    sample_rate: sampleRate,
  });
}
