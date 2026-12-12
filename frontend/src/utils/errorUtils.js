import { DatasetLimitCheckFailedErrorApiCode } from "src/generated/api-contracts/api.schemas";
import { RESPONSE_CODES } from "./constants";

// This is the only gateway authentication text trusted for display. A backend
// proxy must never be allowed to surface arbitrary upstream credential details.
export const GATEWAY_AUTHENTICATION_REMEDY =
  "Gateway authentication failed. Ask your administrator to check the gateway credentials.";

// Null means the caller must keep its existing copy, including its precedence.
// Do not flatten or mutate the AxiosError: session handling belongs to axios.js.
export function getGatewayAuthenticationErrorMessage(error) {
  if (
    error?.response?.status !== 401 ||
    error?.response?.data?.code !== "gateway_request_rejected"
  )
    return null;

  const message = error.response.data.message;
  return message === GATEWAY_AUTHENTICATION_REMEDY
    ? message
    : GATEWAY_AUTHENTICATION_REMEDY;
}

const VIEWER_READ_ONLY_CODE = "viewer_read_only";

const DEFAULT_RATE_LIMIT_MESSAGE = "Rate limit reached.";
const DEFAULT_RETRY_GUIDANCE = "Please try again in a few minutes.";

const hasTerminalPunctuation = (message) => /[.!?]$/.test(message);

const pickMessage = (...messages) =>
  messages.find(
    (message) => typeof message === "string" && message.trim().length > 0,
  ) || "";

const SAFE_VALIDATION_STATUS_CODES = new Set([400, 404, 409, 422]);
// Typed API error codes whose message the backend writes for users
// (futureagi/tfc/utils/error_codes.py), shown whatever their status.
const USER_FACING_ERROR_CODES = new Set([
  ...Object.values(DatasetLimitCheckFailedErrorApiCode),
  VIEWER_READ_ONLY_CODE,
]);
const INTERNAL_ERROR_MARKERS =
  /DB::|ClickHouse|Stack\s*trace|Traceback|Code:\s*\d+|maximum:\s*\d+|elapsed\s+\d+/i;
// Query text as the ORM and query builders print it (upper-case SELECT), or a
// lower-case "select *". Case-sensitive on purpose: user-facing messages such
// as "Please select a supported model" say "select" in prose and must still
// be shown.
const SQL_QUERY_MARKER = /\bSELECT\s|\bselect\s+\*/;

/**
 * Return concise validation feedback, but never expose infrastructure/query
 * details from a failed mutation. Server-side failures without a user-facing
 * code, and suspiciously large or multiline payloads, intentionally collapse
 * to the caller's safe fallback.
 *
 * A 429 is a refusal the server words for users (`too_many_requests`,
 * throttles): its message says when to try again, so it is shown. Without a
 * usable message it reads the rate-limit default rather than the caller's
 * fallback, which usually invites an immediate retry.
 */
export function getSafeActionErrorMessage(error, fallback) {
  const responseData = error?.response?.data || {};
  const statusCode = Number(
    error?.response?.status ||
      responseData?.statusCode ||
      error?.status ||
      error?.statusCode,
  );
  const code = responseData?.code || error?.code;
  const message = pickMessage(
    responseData?.message,
    responseData?.detail,
    responseData?.error,
    responseData?.result,
    error?.result,
  ).trim();

  const showable =
    Boolean(message) &&
    message.length <= 240 &&
    !/[\r\n]/.test(message) &&
    !INTERNAL_ERROR_MARKERS.test(message) &&
    !SQL_QUERY_MARKER.test(message);

  if (statusCode === RESPONSE_CODES.LIMIT_REACHED) {
    return showable ? message : withRetryGuidance(DEFAULT_RATE_LIMIT_MESSAGE);
  }
  if (
    !showable ||
    !(
      SAFE_VALIDATION_STATUS_CODES.has(statusCode) ||
      USER_FACING_ERROR_CODES.has(code)
    )
  ) {
    return fallback;
  }
  return message;
}

function withRetryGuidance(message, retryAction) {
  const baseMessage = (message || DEFAULT_RATE_LIMIT_MESSAGE).trim();
  const guidance = retryAction
    ? `Please try ${retryAction} again in a few minutes.`
    : DEFAULT_RETRY_GUIDANCE;

  return `${baseMessage}${hasTerminalPunctuation(baseMessage) ? " " : ". "}${guidance}`;
}

// Keys are `UserSignupSerializer.Meta.fields`, values the inputs the signup form
// renders. Deliberately not a generic snake-to-camel transform: a backend field
// with no input on screen has nowhere to show, so it falls through to the
// form-level message instead.
const SIGNUP_FIELD_TO_FORM_FIELD = {
  email: "email",
  password: "password",
  full_name: "fullName",
};

export function getSignupFieldErrors(error) {
  const result = error?.result;
  if (!result || typeof result !== "object") return null;
  if (result.error_code !== "SIGNUP_VALIDATION_FAILED") return null;

  const fieldErrors = result.field_errors;
  if (!fieldErrors || typeof fieldErrors !== "object") return null;

  const fields = [];
  const messages = [];

  Object.entries(fieldErrors).forEach(([key, value]) => {
    const message = [].concat(value).join(" ");
    const name = SIGNUP_FIELD_TO_FORM_FIELD[key];
    if (name) {
      fields.push({ name, message });
    } else if (key === "non_field_errors") {
      // DRF's bucket for errors belonging to no single field: show it unlabelled.
      messages.push(message);
    } else {
      messages.push(`${key}: ${message}`);
    }
  });

  return { fields, message: messages.join(" ") };
}

export function getRequestErrorMessage(
  error,
  fallback = "Something went wrong",
  options = {},
) {
  const { retryAction } = options;
  const responseData = error?.response?.data || {};
  const statusCode =
    error?.response?.status ||
    responseData?.statusCode ||
    error?.status ||
    error?.statusCode;

  const extractedMessage = pickMessage(
    responseData?.result,
    responseData?.message,
    responseData?.error,
    responseData?.detail,
    error?.result,
    error?.message,
  );

  if (statusCode === RESPONSE_CODES.LIMIT_REACHED) {
    return withRetryGuidance(extractedMessage || fallback, retryAction);
  }

  return extractedMessage || fallback;
}

export function getThrottledMessage(error) {
  const responseData = error?.response?.data || {};
  const statusCode = Number(
    error?.response?.status ||
      responseData?.statusCode ||
      error?.status ||
      error?.statusCode,
  );
  const code = responseData?.code || error?.code;
  if (statusCode !== 429 || code !== "throttled") return null;
  const message = pickMessage(
    responseData?.message,
    responseData?.detail,
    responseData?.error,
    responseData?.result,
    error?.result,
  ).trim();
  const showable =
    Boolean(message) &&
    message.length <= 240 &&
    !/[\r\n]/.test(message) &&
    !INTERNAL_ERROR_MARKERS.test(message) &&
    !SQL_QUERY_MARKER.test(message);
  return showable ? message : withRetryGuidance(DEFAULT_RATE_LIMIT_MESSAGE);
}

export function getInlineLoadErrorMessage(error, fallback) {
  return getSafeActionErrorMessage(error, fallback);
}

export function getInlineActionErrorMessage(error, fallback) {
  return getSafeActionErrorMessage(error, fallback);
}
