// How run metrics read on the Deployments list and the Runs tab (one place,
// so both say the same thing). Summaries come from api/runSummaryApi.js.

import { isCustomerSafe } from "src/sections/omega/shared/customerSafe";

export const NO_VALUE = "—";

const WINDOW_LABELS = { "24h": "24 h", "7d": "7 d", "30d": "30 d" };
const WINDOW_PHRASES = {
  "24h": "the last 24 hours",
  "7d": "the last 7 days",
  "30d": "the last 30 days",
};

/** "24 h", "7 d", "30 d" (switches, column headings). */
export const windowLabel = (window) => WINDOW_LABELS[window] || window;

/** "the last 24 hours" (sentences). */
export const windowPhrase = (window) => WINDOW_PHRASES[window] || window;

const isNumber = (value) => typeof value === "number" && Number.isFinite(value);

const counts = new Intl.NumberFormat("en-US");

export const formatRuns = (runs) =>
  isNumber(runs) ? counts.format(runs) : NO_VALUE;

/** 0.03125 -> "3.1%"; null (no runs) -> "—". */
export function formatErrorRate(rate) {
  if (!isNumber(rate)) return NO_VALUE;
  const percent = rate * 100;
  const rounded = Math.round(percent * 10) / 10;
  return `${Number.isInteger(rounded) ? rounded : rounded.toFixed(1)}%`;
}

/** "4 (3.1%)"; the rate is left out when there is none. */
export function formatErrors(errors, rate) {
  if (!isNumber(errors)) return NO_VALUE;
  return isNumber(rate)
    ? `${counts.format(errors)} (${formatErrorRate(rate)})`
    : counts.format(errors);
}

const dollars = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

/** The trace-based estimate, always labelled "est."; null -> "—". */
export function formatEstimatedSpend(cost) {
  const usd = cost?.estimated_usd;
  if (!isNumber(usd)) return NO_VALUE;
  if (usd > 0 && usd < 0.01) return "<$0.01 est.";
  return `${dollars.format(usd)} est.`;
}

/** 840 -> "840 ms"; 2310 -> "2.31 s". */
export function formatLatency(ms) {
  if (!isNumber(ms)) return NO_VALUE;
  if (ms < 1000) return `${Math.round(ms)} ms`;
  return `${(ms / 1000).toFixed(2)} s`;
}

/** The Observe project EE linked this deployment to, or null. */
export function linkedProjectId(deployment) {
  const observe = deployment?.observe;
  if (!observe || observe.link !== "linked" || !observe.projectId) return null;
  return observe.projectId;
}

export const OBSERVE_PENDING = "Linking to Observe…";
export const OBSERVE_FAILING = "Traces aren't reaching Observe";
export const OBSERVE_NOT_LINKED = "Not linked";

const linkErrorText = (linkError) =>
  typeof linkError === "string" ? linkError : linkError?.message;

/**
 * How this deployment's Observe link reads (EE `observe` = {projectId,
 * link: off|linked|failing|pending, linkError, alertsDeferred}; null when there
 * is no relay): {kind: "linked", projectId}, {kind: "pending"},
 * {kind: "failing", projectId, reason} with the server's reason only when it is
 * safe to show (else null), or {kind: "unlinked"} for off, no relay, a link
 * without a project and any link state this page does not know.
 */
export function observeLinkState(deployment) {
  const observe = deployment?.observe;
  if (!observe) return { kind: "unlinked" };
  if (observe.link === "linked") {
    return observe.projectId
      ? { kind: "linked", projectId: observe.projectId }
      : { kind: "unlinked" };
  }
  if (observe.link === "pending") return { kind: "pending" };
  if (observe.link === "failing") {
    const text = linkErrorText(observe.linkError);
    return {
      kind: "failing",
      projectId: observe.projectId || null,
      reason: isCustomerSafe(text) ? text.trim() : null,
    };
  }
  return { kind: "unlinked" };
}
