import { Events } from "./Mixpanel/EventNames";
import { LOGIN_ERROR_CODES } from "./constants";

const LOGIN_CODES = new Map([
  [LOGIN_ERROR_CODES.ACCOUNT_BLOCKED, "account_blocked"],
  [LOGIN_ERROR_CODES.RECAPTCHA_FAILED, "recaptcha_failed"],
  [LOGIN_ERROR_CODES.TOO_MANY_ATTEMPTS, "too_many_attempts"],
  [LOGIN_ERROR_CODES.INVALID_CREDENTIALS, "invalid_credentials"],
  [LOGIN_ERROR_CODES.ACCOUNT_DEACTIVATED, "account_deactivated"],
  [LOGIN_ERROR_CODES.UNEXPECTED_ERROR, "unexpected_error"],
  [LOGIN_ERROR_CODES.IP_BLOCKED, "ip_blocked"],
  [LOGIN_ERROR_CODES.IP_RATE_LIMITED, "ip_rate_limited"],
  [LOGIN_ERROR_CODES.SERVICE_UNAVAILABLE, "service_unavailable"],
]);
const SIGNUP_CODES = new Map([
  ["SIGNUP_VALIDATION_FAILED", "validation_failed"],
  ["SIGNUP_DOMAIN_RATE_LIMITED", "domain_rate_limited"],
  ["SIGNUP_IP_RATE_LIMITED", "ip_rate_limited"],
]);
const NETWORK_CODES = new Set(["ERR_NETWORK", "ECONNABORTED", "ETIMEDOUT"]);
const SIGNUP_METHODS = new Set(["email", "aws_marketplace", "gcp_marketplace"]);

const httpStatus = (value) =>
  Number.isInteger(value) && value >= 100 && value <= 599 ? value : 0;

function failureFromError(error, codes) {
  // axios.js normally rejects with the response body plus statusCode and
  // transportCode; also accept a raw Axios error. Never forward the body.
  const body = error?.response?.data ?? error;
  const code = body?.result?.error_code ?? body?.error_code ?? body?.code;
  const status_code = httpStatus(error?.response?.status ?? error?.statusCode);
  let reason_code = codes.get(code) ?? "unknown";
  if (
    !error?.response &&
    !status_code &&
    (error?.request || NETWORK_CODES.has(error?.transportCode ?? error?.code))
  ) {
    reason_code = "network_error";
  }
  return { reason_code, status_code };
}

export const loginFailure = (error) => failureFromError(error, LOGIN_CODES);
export const signupFailure = (error) => failureFromError(error, SIGNUP_CODES);

// Recheck the application fields at both capture boundaries. A malformed
// submission has no known method; drop it rather than count it as email.
function failureSchema(codes, recaptchaReason) {
  const reasons = new Set([...codes.values(), recaptchaReason, "network_error"]);
  return (properties) => ({
    reason_code: reasons.has(properties?.reason_code)
      ? properties.reason_code
      : "unknown",
    status_code: httpStatus(properties?.status_code),
  });
}

export const AUTH_OUTCOME_PROPERTIES = new Map([
  [Events.loginFailed, failureSchema(LOGIN_CODES, "recaptcha_not_ready")],
  [Events.signupFailed, failureSchema(SIGNUP_CODES, "recaptcha_failed")],
  [
    Events.signupSubmitted,
    (properties) =>
      SIGNUP_METHODS.has(properties?.method) ? { method: properties.method } : null,
  ],
]);
