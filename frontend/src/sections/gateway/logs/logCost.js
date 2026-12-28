// How a request's cost reads in the Logs row, the drawer and a session's
// request list, by one rule. The CSV and JSON export leave the cost empty for
// a request whose cost is not known, and keep 0 when no charge was computed;
// their cost_source column tells that from a charge of zero.
//
// - A request the gateway found no price for reads "—", titled "No price
//   found" (isUnpriced). One whose cost the log does not have yet reads "—"
//   too, titled "Cost not known yet" (isCostPending).
// - "$0.00" only when a charge was computed and came to zero: the gateway
//   priced the request (a cache hit, a free model) and says how with a cost
//   source.
// - "—" when no charge was computed: a request refused, or failed before
//   anything was served, is never priced, so it carries a cost of 0 and no
//   cost source (plugins/cost/finalize.go). Its billing mode does not tell
//   the two apart: the route sets it before such a refusal.
//
// An amount other than zero always reads as it is.

import {
  formatCost,
  formatCostCell,
  isCostPending,
  isEstimatedCost,
  isUnpriced,
} from "../utils/formatters";
import { latestSentAttempt } from "./callEnd";

// The shared formatters drop a cost's float noise digits themselves
// ($0.12000000000000001); these names stay for the Logs callers.
export const formatLogCost = formatCost;
export const formatLogCostCell = formatCostCell;

/** What "—" means on a request no charge was computed for. */
export const NO_CHARGE = "No charge computed";

/** The request's cost source, from the row, the detail's billing block or v1 metadata. */
export function costSourceOf(log) {
  const sources = [
    log?.cost_source,
    log?.billing?.cost_source,
    log?.metadata?.cost_source,
  ];
  for (const source of sources) {
    if (typeof source === "string" && source.trim()) return source;
  }
  return null;
}

/** Whether no charge was computed for the request: a cost of 0 with no cost source. */
export function noChargeComputed(log) {
  if (!log || isUnpriced(log)) return false;
  const cost = Number(log.cost ?? 0);
  if (Number.isFinite(cost) && cost !== 0) return false;
  return costSourceOf(log) == null;
}

const STOPPED_OUTCOMES = new Set(["cancelled", "timeout", "error"]);

function hasPositiveMicros(attempt) {
  const billed = Number(attempt?.billed_cost_micros);
  const upstream = Number(attempt?.upstream_cost_micros);
  return (
    (Number.isFinite(billed) && billed > 0) ||
    (Number.isFinite(upstream) && upstream > 0)
  );
}

const hasOwnCost = (attempt) =>
  Boolean(attempt?.cost_source) || hasPositiveMicros(attempt);

/**
 * Whether only the request has the cost of this attempt. The gateway logs a
 * stopped stream before its cost is known, with no cost on its attempts, and
 * the cost that comes later changes the request alone. It is the cost of the
 * attempt that the call ended on.
 */
export function isAttemptCostOnRequest(attempt, log) {
  if (!attempt?.billable || hasOwnCost(attempt)) return false;
  if (attempt !== latestSentAttempt(log?.attempts)) return false;
  if (isCostPending(log)) return true;
  return (
    Number(log.cost) > 0 &&
    !isEstimatedCost(log) &&
    !log.attempts.some(hasOwnCost)
  );
}

/** Whether the log does not have the cost of this attempt yet. */
export function isAttemptCostPending(attempt, log) {
  return isCostPending(log) && isAttemptCostOnRequest(attempt, log);
}

/**
 * Whether an attempt was actually billed, as distinct from merely being a
 * billable attempt slot (`attempt.billable`).
 *
 * A stopped or cancelled attempt whose cost is unknown (`unpriced`, or no
 * charge computed) or zero is not billed unless it was charged (for example
 * at its hold on Future AGI credits, with a recorded positive charge, or with a
 * cost that only the request has). While the log waits for the cost, only an
 * attempt with a recorded positive charge is billed.
 */
export function isAttemptBilled(attempt, log = null, callEnd = null) {
  if (!attempt || !attempt.billable) return false;
  if (attempt.outcome === "skipped" || attempt.outcome === "circuit_open") {
    return false;
  }

  const attemptSource =
    typeof attempt.cost_source === "string" ? attempt.cost_source.trim() : "";
  const paid = hasPositiveMicros(attempt);

  if (attemptSource === "unpriced" && !paid) return false;
  if (isCostPending(log)) return paid;
  if (isAttemptCostOnRequest(attempt, log)) return true;

  const ended = Boolean(callEnd && callEnd.attempt === attempt);
  const stopped = ended || STOPPED_OUTCOMES.has(attempt.outcome);

  if (log) {
    if (isUnpriced(log) && !callEnd?.chargedAtHold) return false;
    if (
      log.cost !== undefined &&
      noChargeComputed(log) &&
      !callEnd?.chargedAtHold
    ) {
      return false;
    }
  }

  if (stopped) {
    if (ended && callEnd.chargedAtHold) return true;
    return paid && attemptSource !== "unpriced";
  }

  return true;
}
