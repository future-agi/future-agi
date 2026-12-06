import { LOGIN_ERROR_CODES } from "./constants";
import { apiRouteTemplate, currentApiErrorPageTemplate } from "./apiErrorTemplates";

// Only these declared backend codes are distinguished in analytics. New codes
// remain "other" until added here; a response value is not a declaration.
const BACKEND_ERROR_CODES = new Set([
  ...Object.values(LOGIN_ERROR_CODES),
  "LOGIN_PASSWORD_RESET_RATE_LIMITED",
  "SIGNUP_VALIDATION_FAILED",
  // BILLING_ERROR_CODES in futureagi/tfc/utils/error_codes.py.
  "FREE_TIER_LIMIT",
  "RATE_LIMITED",
  "ENTITLEMENT_LIMIT",
  "ENTITLEMENT_DENIED",
  "BUDGET_PAUSED",
  "PAYMENT_REQUIRED",
  "ACCOUNT_SUSPENDED",
  "LICENSE_EXPIRED",
  "LICENSE_FEATURE_DENIED",
  // Managed service denial in futureagi/tfc/licensing/types.py.
  "SERVICE_UNAVAILABLE",
]);

export const declaredApiErrorCode = (value) =>
  BACKEND_ERROR_CODES.has(value) ? value : "other";

const METHODS = new Set(["get", "post", "put", "patch", "delete"]);
const TRANSPORT_CODES = new Set(["ERR_NETWORK", "ECONNABORTED", "ETIMEDOUT", "none"]);
const TEMPLATE = /^(?:\/|(?:\/(?:[\w.~-]+|\{id\}))+\/?)$/;

// Even a literal used elsewhere in the catalogue cannot stand in for {id}.
const templateValue = (value, templateFor) =>
  typeof value === "string" && TEMPLATE.test(value) && templateFor(value) === value
    ? value
    : "unmatched";

const inRange = (value, max) =>
  Number.isSafeInteger(value) && value >= 0 && value <= max;

// Called before capture and again after SDK enrichment. Invalid measurements
// are omitted so that they do not affect duration or sampling statistics.
export function apiErrorEventProperties(properties) {
  const {
    route,
    method,
    status_code,
    transport_code,
    error_code,
    duration_ms,
    page,
    sample_rate,
  } = properties ?? {};
  return {
    route: templateValue(route, apiRouteTemplate),
    method: METHODS.has(method) ? method : "other",
    ...(inRange(status_code, 599) && { status_code }),
    transport_code: TRANSPORT_CODES.has(transport_code) ? transport_code : "other",
    error_code: error_code === "none" ? "none" : declaredApiErrorCode(error_code),
    ...(inRange(duration_ms, Number.MAX_SAFE_INTEGER) && { duration_ms }),
    page: templateValue(page, currentApiErrorPageTemplate),
    ...((sample_rate === 0.25 || sample_rate === 1) && { sample_rate }),
  };
}
