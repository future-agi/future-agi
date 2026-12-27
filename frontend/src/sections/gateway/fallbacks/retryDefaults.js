// What the gateway takes where the organization stores no number (NewRetryer in
// the gateway's routing/retry.go). Both pages with retry settings show these.
export const RETRY_DEFAULTS = Object.freeze({
  maxRetries: 2,
  initialDelay: "500ms",
  maxDelay: "10s",
  multiplier: 2,
});
