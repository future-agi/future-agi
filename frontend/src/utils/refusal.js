// The refusal envelope (docs/reference/refusal-codes.md): FA declining on
// purpose answers with the route's usual status and legacy fields plus
// error: {type: "refusal", kind, code, cause, next, docs?, retryable?}.
// A refusal is read from that object only, never from message text, so a
// provider or tool error that says "refused" stays a failure. Pure.
//
// The envelope is trusted only on a 4xx response (400-499, 429 included):
// any other status is a failure, read through the normal error path. Its
// cause and next are server text that skips the safe-message filter, so each
// passes the same showable checks here (length cap, one line, no internal
// error or query text) or is replaced by the code's fixed sentence, else a
// generic one.

import { SAFE_MESSAGE_MAX_LENGTH, isShowableText } from "./safeMessage";

export const REFUSAL_KINDS = Object.freeze([
  "policy",
  "setup",
  "trust",
  "limit",
  "auth",
  "input",
]);

const CODE_PATTERN = /^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$/;
// docs: only a repo-relative page under the public docs tree, optional #anchor.
const DOCS_PATTERN =
  /^docs\/public-docs\/[A-Za-z0-9_.-]+(?:\/[A-Za-z0-9_.-]+)*(?:#[A-Za-z0-9_-]+)?$/;
const isPublicDocs = (value) =>
  DOCS_PATTERN.test(value) &&
  !value
    .split("#")[0]
    .split("/")
    .some((part) => part === "." || part === "..");

const text = (value) =>
  typeof value === "string" && value.trim() ? value.trim() : null;

// Fixed sentences per code (docs/reference/refusal-codes.md), shown in place
// of a cause or next that fails the showable checks.
export const REFUSAL_DEFAULTS = Object.freeze({
  EXPERIMENT_RUNS_NOT_COMPARABLE: Object.freeze({
    cause:
      "These runs cannot be compared because they differ in dataset version, trial plan or evaluator settings, or share no evaluator.",
    next: "Pick runs that share the same dataset version, trial plan and evaluators, then compare them again.",
  }),
  KEYS_NAME_TAKEN: Object.freeze({
    cause: "You already have an API key with this name.",
    next: "Choose a different name for the new key, then create it again.",
  }),
  KEYS_ORG_RETIRED: Object.freeze({
    cause:
      "Organization API keys were retired; every API key now belongs to a person.",
    next: "Create your own key on the Keys page (/dashboard/keys).",
  }),
  DATASET_IMPORT_UNSUPPORTED_FILE: Object.freeze({
    cause: "The file was not imported because its type is not supported.",
    next: "Save the data as CSV, XLSX, JSON or JSONL and upload it again.",
  }),
  DATASET_IMPORT_TOO_LARGE: Object.freeze({
    cause:
      "The file was not imported because it is larger than the import limit.",
    next: "Split the data into smaller files and import each one.",
  }),
  DATASET_IMPORT_MAPPING_INVALID: Object.freeze({
    cause:
      "The file was not imported because the column mapping does not match the columns in the file.",
    next: "Map only columns from the file's header row and keep at least one Input, Expected, Metadata or ID column, then upload again.",
  }),
  SANDBOX_NOT_READY: Object.freeze({
    cause:
      "Code evals can't run on this install because the code sandbox is not ready.",
    next: "Run deploy/setup.sh to check the install, then run the eval again.",
  }),
  SANDBOX_POLICY_BLOCKED: Object.freeze({
    cause:
      "This code tried something the code sandbox doesn't allow, such as writing a file, opening a file it may not, or calling the network.",
    next: "Change the code so it only reads its inputs and returns a result, without writing or opening files or calling the network.",
  }),
  GATEWAY_ADMIN_ONLY: Object.freeze({
    cause:
      "Only Owners and Admins of this organization can change gateway settings.",
    next: "Ask an Owner or Admin of this organization to make the change.",
  }),
});

export const GENERIC_REFUSAL_CAUSE = "This request was refused.";
export const GENERIC_REFUSAL_NEXT =
  "Check the request, then try again, or ask your administrator.";

const isClientErrorStatus = (status) =>
  Number.isInteger(status) && status >= 400 && status <= 499;

// A sandbox that is not ready answers 503 with Retry-After, a temporary
// server state; its refusal is read on that status too, as a retryable one.
const SANDBOX_NOT_READY_CODE = "SANDBOX_NOT_READY";
const isReadable = (envelope, status) =>
  isClientErrorStatus(status) ||
  (status === 503 && envelope.code === SANDBOX_NOT_READY_CODE);

const asStatus = (value) =>
  typeof value === "number" || (typeof value === "string" && value.trim())
    ? Number(value)
    : NaN;

const isEnvelope = (item) =>
  Boolean(item) && typeof item === "object" && item.type === "refusal";

function envelopeOf(error) {
  if (!error || typeof error !== "object") return null;
  // An axios error: the envelope in response.data, the status the response's.
  const response = error.response;
  if (response && typeof response === "object") {
    const fromResponse = response.data?.error;
    if (isEnvelope(fromResponse)) {
      const status = asStatus(response.status);
      return isReadable(fromResponse, status)
        ? { envelope: fromResponse, status }
        : null;
    }
  }
  // The app client's rejected body: the shared interceptor spreads
  // response.data into the error and sets statusCode from the response, so
  // statusCode wins over any status the body carries.
  if (isEnvelope(error.error)) {
    const status =
      error.statusCode !== undefined && error.statusCode !== null
        ? asStatus(error.statusCode)
        : asStatus(error.status);
    return isReadable(error.error, status)
      ? { envelope: error.error, status }
      : null;
  }
  return null;
}

// The cause or next to show: the server's text when it passes the showable
// checks, else the code's fixed sentence, else the generic one.
function vetted(value, code, field, maxLength) {
  const candidate = text(value);
  if (candidate && isShowableText(candidate, { maxLength })) return candidate;
  return (
    REFUSAL_DEFAULTS[code]?.[field] ??
    (field === "cause" ? GENERIC_REFUSAL_CAUSE : GENERIC_REFUSAL_NEXT)
  );
}

/**
 * One cause or next put through the showable checks: the text when it passes
 * them, the code's fixed sentence (or the generic one) when it fails, null
 * when there is no text. For a screen that reads the envelope itself.
 */
export function vetRefusalField(value, code, field) {
  if (!text(value)) return null;
  return vetted(value, code, field, SAFE_MESSAGE_MAX_LENGTH);
}

/**
 * The refusal with its cause and next put through the showable checks again:
 * a field that fails them reads as the code's fixed sentence (or the generic
 * one). For a refusal object that did not come from parseRefusal.
 */
export function vetRefusal(refusal, { maxLength } = {}) {
  if (!refusal || typeof refusal !== "object") return null;
  const limit = Math.max(
    SAFE_MESSAGE_MAX_LENGTH,
    Number.isInteger(maxLength) ? maxLength : 0,
  );
  return {
    ...refusal,
    cause: vetted(refusal.cause, refusal.code, "cause", limit),
    next: vetted(refusal.next, refusal.code, "next", limit),
  };
}

/**
 * The refusal in an API error, or null when the error is not a refusal (no
 * envelope, a malformed one, or a status outside 400-499).
 * Returns {kind, code, cause, next, docs?, retryable?}, with cause and next
 * each vetted: one line, at most 240 characters (`maxLength` may raise it for
 * a screen whose refusals the server words in full), no internal error or
 * query text, else the code's fixed sentence.
 */
export function parseRefusal(error, options) {
  const found = envelopeOf(error);
  if (!found) return null;
  const { envelope, status } = found;
  const kind = REFUSAL_KINDS.includes(envelope.kind) ? envelope.kind : null;
  const code =
    typeof envelope.code === "string" && CODE_PATTERN.test(envelope.code)
      ? envelope.code
      : null;
  if (!kind || !code || !text(envelope.cause) || !text(envelope.next)) {
    return null;
  }
  const { cause, next } = vetRefusal(
    { code, cause: envelope.cause, next: envelope.next },
    options,
  );
  const refusal = { kind, code, cause, next };
  const docs = text(envelope.docs);
  if (docs && isPublicDocs(docs)) refusal.docs = docs;
  if (typeof envelope.retryable === "boolean") {
    refusal.retryable = envelope.retryable;
  }
  // The 503 itself says to try again later, whatever the envelope's flag.
  if (code === SANDBOX_NOT_READY_CODE && status === 503) {
    refusal.retryable = true;
  }
  return refusal;
}

/** True when the API error is an FA refusal (never a failure). */
export const isRefusal = (error) => parseRefusal(error) !== null;

/** One line for a toast or an inline message: the cause, then the next step. */
export function refusalMessage(refusal) {
  if (!refusal) return "";
  return `${refusal.cause} ${refusal.next}`;
}
