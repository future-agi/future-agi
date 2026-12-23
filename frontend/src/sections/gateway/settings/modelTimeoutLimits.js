import { parseAlertDurationMs } from "../constants/alerting";

// A call ends at the shortest of three limits: the model's timeout, the
// timeout of the provider that answers, and the gateway's own maximum
// (resolveTimeout and appliedTimeoutMs in the gateway's handlers.go).

export const isModelTimeout = (value) => parseAlertDurationMs(value) > 0;

// "60 s", "90 s", "5 min"
const span = (ms) =>
  ms >= 120_000 && ms % 60_000 === 0 ? `${ms / 60_000} min` : `${ms / 1000} s`;

const serves = (name, provider, model) =>
  Array.isArray(provider?.models) &&
  provider.models.some((m) => m === model || `${name}/${m}` === model);

/**
 * What ends a call before the model's own timeout does, one sentence each.
 * `gatewayConfig` is the gateway's config read; a limit it does not report is
 * not guessed.
 */
export function lowerTimeoutLimits(model, timeout, gatewayConfig) {
  if (!isModelTimeout(timeout)) {
    return ["The gateway ignores this value. Use a time such as 60s or 2m."];
  }
  const wanted = parseAlertDurationMs(timeout);
  const max = Number(gatewayConfig?.gateway?.max_request_timeout_ms);
  const most = max > 0 ? Math.min(wanted, max) : wanted;
  const limits = Object.entries(gatewayConfig?.providers || {})
    .filter(([name, provider]) => serves(name, provider, model))
    .map(([name, provider]) => [name, Number(provider.default_timeout) * 1000])
    .filter(([, ms]) => ms > 0 && ms < most)
    .map(
      ([name, ms]) =>
        `${name} still stops after ${span(ms)}: its own timeout is shorter. Raise it in Providers.`,
    );
  if (most < wanted) {
    limits.push(`This gateway stops every request after ${span(most)}.`);
  }
  return limits;
}
