/** A fresh Idempotency-Key for one user intent (reused if that intent is retried). */
export function newIdempotencyKey(kind = "deploy") {
  const random =
    globalThis.crypto?.randomUUID?.() ??
    `${Date.now()}-${Math.random().toString(36).slice(2)}`;
  return `fa-dep-${kind}-${random}`;
}

/** No answer, or none that says so: the change may be made or not. */
export const isUncertain = (error) =>
  !(error?.status >= 400 && error.status < 500) &&
  error?.code !== "deployments_unavailable";

/** Require a non-empty Idempotency-Key header on a write request. */
export function idempotencyHeader(idempotencyKey) {
  if (typeof idempotencyKey !== "string" || !idempotencyKey.trim())
    throw new TypeError("This call needs an Idempotency-Key.");
  return { "Idempotency-Key": idempotencyKey };
}
