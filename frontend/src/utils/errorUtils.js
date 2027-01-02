import { DatasetLimitCheckFailedErrorApiCode } from "src/generated/api-contracts/api.schemas";
import { isWorkspaceRecoveryHandled } from "src/contexts/workspaceRefusalHold";
import { RESPONSE_CODES } from "./constants";
import { parseRefusal, refusalMessage } from "./refusal";
import {
  SAFE_MESSAGE_MAX_LENGTH,
  hasNoInternalDetail,
  isShowableShape,
} from "./safeMessage";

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

export const VIEWER_READ_ONLY_CODE = "viewer_read_only";
// A plan limit (for example the dataset row limit) is a 403 whose message tells
// the user to upgrade; retrying later will not help.
const PLAN_LIMIT_CODE = "plan_limit";
// Assistant sync could not reach the voice provider (502/504). The backend
// writes these messages itself (futureagi/simulate/views/agent_definition.py
// PROVIDER_FETCH_ERROR_CODE); provider text never reaches them.
const ASSISTANT_SYNC_PROVIDER_FAILED_CODE = "assistant_sync_provider_failed";

const DEFAULT_RATE_LIMIT_MESSAGE = "Rate limit reached.";
const DEFAULT_RETRY_GUIDANCE = "Please try again in a few minutes.";

// A refusal (FA declining on purpose, read from error.type === "refusal",
// never from text, on a 4xx response only) reads as its cause then its next
// step. parseRefusal has already put both through the same showable checks
// as the filter below (length, one line, no internal or query text), each
// falling back to a fixed sentence. Null for anything else, so callers keep
// their existing copy.
export function getRefusalMessage(error) {
  const refusal = parseRefusal(error);
  return refusal ? refusalMessage(refusal) : null;
}

// A paid feature this organization can't turn on (402 with `upgrade_required`):
// the server's sentence, plus what unlocks it when that sentence doesn't say.
// Null for anything else, so callers keep their existing copy.
export function getUpgradeRequiredMessage(error) {
  const data = error?.response?.data || error;
  const status = error?.response?.status ?? error?.statusCode;
  if (status !== RESPONSE_CODES.PAYMENT_REQUIRED || !data?.upgrade_required)
    return null;
  const message = pickMessage(data.message, data.error?.message, data.error);
  if (!isShowableShape(message) || !hasNoInternalDetail(message)) return null;
  if (data.code === "PLAN_FEATURE_MISSING") {
    return data.upgrade_cta?.text
      ? `${message} ${data.upgrade_cta.text} to use it.`
      : `${message} Talk to us about a plan that includes it.`;
  }
  if (data.code === "EE_CODE_UNAVAILABLE") {
    return `${message} It needs the Enterprise Edition and an Enterprise license.`;
  }
  return message;
}

const hasTerminalPunctuation = (message) => /[.!?]$/.test(message);

const pickMessage = (...messages) =>
  messages.find(
    (message) => typeof message === "string" && message.trim().length > 0,
  ) || "";

const SAFE_VALIDATION_STATUS_CODES = new Set([400, 404, 409, 422]);
// Typed API error codes whose message the backend writes for users
// (futureagi/tfc/utils/error_codes.py, or a named view constant), shown
// whatever their status.
// `permission_denied` is DRF's PermissionDenied code: its message says what
// the user may not do (a dataset access denial also names who can grant it).
const USER_FACING_ERROR_CODES = new Set([
  ...Object.values(DatasetLimitCheckFailedErrorApiCode),
  VIEWER_READ_ONLY_CODE,
  PLAN_LIMIT_CODE,
  ASSISTANT_SYNC_PROVIDER_FAILED_CODE,
]);
// The internal-error and query-text markers live in safeMessage.js, shared
// with the refusal reader (refusal.js).
// Fixed sentences the backend writes for users that must be shown even if a
// marker above ever matches them. Only a message that is exactly one of them
// skips the markers; the status, length and line checks still apply.
const FIXED_USER_REFUSALS = new Set([
  // A prompt simulation's re-run while no prompt version is selected.
  "Select a prompt version, then re-run this simulation.",
]);

/**
 * Return concise validation feedback, but never expose infrastructure/query
 * details from a failed mutation. Server-side failures without a user-facing
 * code, and suspiciously large or multiline payloads, intentionally collapse
 * to the caller's safe fallback. `maxLength` (240 characters) is "large"; an
 * action whose refusal the server words in full may raise it.
 *
 * A 429 is a refusal the server words for users (`too_many_requests`,
 * throttles): its message says when to try again, so it is shown. Without a
 * usable message it reads the rate-limit default rather than the caller's
 * fallback, which usually invites an immediate retry.
 */
export function getSafeActionErrorMessage(
  error,
  fallback,
  { maxLength = SAFE_MESSAGE_MAX_LENGTH, allowPermissionDenied = false } = {},
) {
  const gatewayRemedy = getGatewayAuthenticationErrorMessage(error);
  if (gatewayRemedy) return gatewayRemedy;
  // A refusal the workspace recovery explains keeps its exact server text,
  // which the snackbar gate drops; a fallback would show as a red line.
  const recoveryHandled = isWorkspaceRecoveryHandled(error);
  // The workspace recovery's own copy wins: the snackbar gate matches it.
  const refusal = recoveryHandled ? null : getRefusalMessage(error);
  if (refusal) return refusal;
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
    ...(recoveryHandled ? [error.message, error.detail, error.error] : []),
  ).trim();

  // A refusal the workspace recovery explains keeps its fixed copy ("Select
  // an accessible workspace..."), so a handled refusal skips only the marker
  // heuristics.
  if (
    recoveryHandled &&
    message &&
    message.length <= maxLength &&
    !/[\r\n]/.test(message)
  ) {
    return message;
  }

  const showable =
    isShowableShape(message, { maxLength }) &&
    (FIXED_USER_REFUSALS.has(message) || hasNoInternalDetail(message));

  if (statusCode === RESPONSE_CODES.LIMIT_REACHED) {
    return showable ? message : withRetryGuidance(DEFAULT_RATE_LIMIT_MESSAGE);
  }
  if (
    !showable ||
    !(
      SAFE_VALIDATION_STATUS_CODES.has(statusCode) ||
      USER_FACING_ERROR_CODES.has(code) ||
      (allowPermissionDenied && code === "permission_denied")
    )
  ) {
    return fallback;
  }
  return message;
}

// A platform feature's limit (the smart filter, the AI eval writer, Optimize
// runs) answers 429 with code "throttled" and one sentence written for users:
// which budget ran out and how many seconds to wait. Null for anything else,
// so callers keep their own copy.
export function getThrottledMessage(error) {
  const responseData = error?.response?.data || {};
  const statusCode = Number(
    error?.response?.status ||
      responseData?.statusCode ||
      error?.status ||
      error?.statusCode,
  );
  const code = responseData?.code || error?.code;
  if (statusCode === 429) {
    const refusal = getRefusalMessage(error);
    if (refusal) return refusal;
  }
  if (statusCode !== 429 || code !== "throttled") return null;
  const message = pickMessage(
    responseData?.message,
    responseData?.detail,
    error?.message,
    error?.detail,
  ).trim();
  if (!message || message.length > 240 || /[\r\n]/.test(message)) return null;
  if (!hasNoInternalDetail(message)) {
    return withRetryGuidance(DEFAULT_RATE_LIMIT_MESSAGE);
  }
  return message;
}

const WORKSPACE_CHANGED_ACTION_LINE = "Your workspace changed. Try again.";

// Inline error UI (an Alert, or an action-error line a screen renders) does
// not pass through the snackbar gate. For a refusal the workspace recovery
// handles it shows one calm line, never the server's refusal text: the
// recovery may add its own line naming where the person landed, or end
// without one (a workspace was chosen during its read), and a screen that
// reports errors only inline must not go silent either way.
export function getInlineActionErrorMessage(error, fallback, options) {
  if (isWorkspaceRecoveryHandled(error)) return WORKSPACE_CHANGED_ACTION_LINE;
  return getSafeActionErrorMessage(error, fallback, options);
}

const WORKSPACE_CHANGED_LOAD_LINE =
  "Your workspace changed before this loaded.";

// A failed read whose error panel is the only content (often with Retry):
// for a handled refusal it says calmly what happened instead of going blank.
export function getInlineLoadErrorMessage(error, fallback, options) {
  if (isWorkspaceRecoveryHandled(error)) return WORKSPACE_CHANGED_LOAD_LINE;
  return getSafeActionErrorMessage(error, fallback, options);
}

// CBSEC S2/S3/S4: fixed copy approved for the run-test execution action only.
// Do not add 5xx statuses or generic server error codes to the safe action filter.
export const TEST_EXECUTION_ERROR_MESSAGES = Object.freeze([
  "Failed to start test execution. Check the test runs before trying again.",
  "Test execution service is unavailable. Please try again later.",
  "Failed to execute test. Check the test runs before trying again.",
]);

export function getTestExecutionErrorMessage(error) {
  const fallback = "Something went wrong";
  const responseData = error?.response?.data || {};
  const statusCode = Number(
    error?.response?.status ||
      responseData?.statusCode ||
      error?.status ||
      error?.statusCode,
  );
  if (statusCode >= 500 && statusCode < 600) {
    // Compare raw strings: trimming, joining or prefix matching would widen
    // the approved bytes. Error codes must not bypass this exact allowlist.
    const message = pickMessage(
      responseData?.message,
      responseData?.detail,
      responseData?.error,
      responseData?.result,
      error?.message,
      error?.detail,
      error?.error,
      error?.result,
    );
    return TEST_EXECUTION_ERROR_MESSAGES.includes(message) ? message : fallback;
  }
  if (statusCode >= 400 && statusCode < 500) {
    return getSafeActionErrorMessage(error, fallback);
  }
  return fallback;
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
  let fieldErrors = null;
  if (
    result &&
    typeof result === "object" &&
    result.error_code === "SIGNUP_VALIDATION_FAILED" &&
    result.field_errors &&
    typeof result.field_errors === "object"
  ) {
    fieldErrors = result.field_errors;
  } else if (
    error?.statusCode === RESPONSE_CODES.BAD_REQUEST &&
    error?.details &&
    typeof error.details === "object" &&
    !Array.isArray(error.details)
  ) {
    // Request-serializer validation errors arrive in the standard error
    // envelope's `details` map (`build_error_envelope`).
    const detailKeys = Object.keys(error.details);
    if (
      detailKeys.some(
        (key) =>
          key in SIGNUP_FIELD_TO_FORM_FIELD || key === "non_field_errors",
      )
    ) {
      fieldErrors = error.details;
    }
  }
  if (!fieldErrors) return null;

  const fields = [];
  const messages = [];

  Object.entries(fieldErrors).forEach(([key, value]) => {
    const message = [].concat(value).join(" ").trim();
    if (!message) return;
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

  if (!fields.length && !messages.length) return null;
  return { fields, message: messages.join(" ") };
}

export function getRequestErrorMessage(
  error,
  fallback = "Something went wrong",
  options = {},
) {
  const gatewayRemedy = getGatewayAuthenticationErrorMessage(error);
  if (gatewayRemedy) return gatewayRemedy;
  // A refusal's next step already says what to do, so no retry guidance.
  const refusal = getRefusalMessage(error);
  if (refusal) return refusal;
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
    const message = extractedMessage || fallback;
    if (/\b(upgrade|plan|tier|quota|limit reached)\b/i.test(message)) {
      return message;
    }
    return withRetryGuidance(message, retryAction);
  }

  return extractedMessage || fallback;
}
