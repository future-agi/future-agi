import { OWN_KEY_LABEL } from "src/sections/gateway/utils/providerLabel";

const micros = (value) => Math.round(Number(value || 0) * 1e6);

/**
 * Credits come from the ledger; own-key cost comes only from the analytics
 * billing_mode group. Statement lines intentionally contain no upstream cost.
 * A missing statement or breakdown is unknown, not zero and not the total
 * of all requests. A successfully empty statement still represents zero spend.
 */
export function splitGatewayUsage(statement, requestCosts) {
  const lines = statement?.spend_by_model;
  const spend = Array.isArray(lines)
    ? lines.reduce((sum, line) => sum + micros(line.spend_usd), 0)
    : null;
  const requests = Array.isArray(lines)
    ? lines.reduce((sum, line) => sum + (line.count || 0), 0)
    : null;
  const ownKey =
    requestCosts?.group_by === "billing_mode" &&
    Array.isArray(requestCosts.breakdown)
      ? requestCosts.breakdown
          .filter((group) => group.name === OWN_KEY_LABEL)
          .reduce((sum, group) => sum + micros(group.total_cost), 0)
      : null;
  // A request without a stored log is counted without who paid for it, so its
  // cost is in no billing mode. Then the own-key amount is that of the stored
  // logs, and with none of them it is unknown.
  const withoutLog =
    ownKey === null ? 0 : Number(requestCosts.unstored_requests) || 0;
  const ownKeyKnown =
    withoutLog <= 0 ||
    requestCosts?.breakdown?.some((group) => group.name === OWN_KEY_LABEL);
  return {
    managedSpend: spend === null ? null : spend / 1e6,
    managedRequests: requests,
    ownKeyCost: ownKey === null || !ownKeyKnown ? null : ownKey / 1e6,
    requestsWithoutLog: Math.max(withoutLog, 0),
  };
}
