// One reader for the protocol's refusal envelope {kind, code, cause, next,
// retryable} and the ids that travel with it, over every wire shape:
//   Core  {error: {details: {refusal, approvalId}}}      (plural "details")
//   EE    {error: {detail: {refusal, agentId}}}          (singular "detail")
//   legacy{error: {refusal}}                              (top level)
// It accepts the body's `error` or a thrown OmegaError (whose `detail` holds
// the normalised copy). Import-light so the Observe header can use it
// without loading the Omega transport.
import { isCustomerSafe } from "./customerSafe";

export const plainObject = (value) =>
  value !== null && typeof value === "object" && !Array.isArray(value)
    ? value
    : null;

const REFUSAL_FIELDS = ["kind", "code", "cause", "next", "retryable"];

const safeText = (value) =>
  typeof value === "string" && isCustomerSafe(value) ? value : null;

/** The places a refusal and its ids may sit, most specific first. */
const sources = (error) => [
  plainObject(error?.details),
  plainObject(error?.detail),
  plainObject(error),
];

/** The raw refusal object (first plain object wins), or null. */
export function rawRefusalOf(error) {
  for (const source of sources(error)) {
    const refusal = plainObject(source?.refusal);
    if (refusal) return refusal;
  }
  return null;
}

function idOf(error, field) {
  for (const source of sources(error)) {
    const value = source?.[field];
    if (typeof value === "string" && value) return value;
  }
  return null;
}

/** The id of the other agent a refusal names (environment_taken), or null. */
export const refusalAgentId = (error) => idOf(error, "agentId");

/** The approval a refusal waits on, or null. */
export const refusalApprovalId = (error) => idOf(error, "approvalId");

/**
 * The refusal envelope {kind, code, cause, next, retryable} an error carries,
 * or null. `cause` and `next` are null when they fail the COPY1 check, so a
 * page never shows operator words.
 */
export function refusalOf(error) {
  const refusal = rawRefusalOf(error);
  if (!refusal) return null;
  const out = {};
  for (const field of REFUSAL_FIELDS) out[field] = refusal[field] ?? null;
  out.cause = safeText(out.cause);
  out.next = safeText(out.next);
  out.retryable = refusal.retryable === true;
  return out;
}
